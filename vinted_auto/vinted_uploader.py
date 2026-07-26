"""Vinted uploader using Playwright with a persistent, logged-in browser profile.

Semi-auto flow (chosen for safety against bot-detection and mistakes):
  1. Open the "list an item" page in a VISIBLE browser using your saved login.
  2. Upload the photos and fill in title / description / price automatically.
  3. Leave the rest (category pickers, etc.) for you to verify, then YOU press
     "Publish" in the browser.
  4. We detect the publish (URL changes to the new item page) and report the link.

Vinted's DOM changes over time and varies by locale. Selectors are centralised
below with multiple fallbacks; if a field can't be filled automatically the
function logs it and continues, because you finish the listing by hand anyway.

This module uses Playwright's SYNC api and is meant to be called via
asyncio.to_thread from the bot (i.e. from a worker thread with no event loop).
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PWTimeout, sync_playwright

from .catalog_store import (
    CATALOG_VERSION,
    load_catalog,
    normalize_testid,
    write_catalog,
)
from .images import dedupe_paths
from .models import Product

log = logging.getLogger("uploader")

# Vinted's brand search shows a synthetic "use «X» as a custom brand" row when no
# catalogued brand matches. Its label varies by locale ("Utilizza … come brand",
# "Use … as brand", "… come marca"); match the trailing phrase, not the name.
_CUSTOM_BRAND_RE = re.compile(r"come (brand|marca)\b|as (a )?brand\b", re.IGNORECASE)


def _is_custom_brand_option(title: str) -> bool:
    return bool(_CUSTOM_BRAND_RE.search(title or ""))


def _try(fn, what: str) -> bool:
    """Run a best-effort UI action; log and swallow failures."""
    try:
        fn()
        return True
    except Exception as exc:  # noqa: BLE001 - UI best-effort
        log.warning("Could not %s: %s", what, exc)
        return False


class VintedUploader:
    def __init__(
        self,
        domain: str,
        session_dir: Path,
        headless: bool,
        publish_wait: int,
        autofill_category: bool = False,
        ai=None,
        catalog_path: Path | None = None,
    ):
        self.domain = domain
        self.session_dir = session_dir
        self.headless = headless
        self.publish_wait = publish_wait
        self.autofill_category = autofill_category
        self.ai = ai  # AIEngine, used to choose category from live options
        self.new_item_url = f"https://{domain}/items/new"
        # Generated attribute catalog (from `python run.py crawl-categories`).
        # Enriches dynamic field detection; {} if not yet crawled — purely additive.
        self.catalog_path = catalog_path
        self._catalog = load_catalog(catalog_path) if catalog_path else {}
        # Per-attempt decision trace for self-improvement mode (reset each
        # create_listing). Records what the AI saw and chose at every step.
        self._trace: list[dict] = []
        # Per-attempt operator notes (reset each create_listing): things worth
        # flagging to the human that aren't a plain filled/manual field — e.g. a
        # real brand name that returned zero catalogue matches.
        self._notes: list[str] = []

    def _trace_add(self, record: dict) -> None:
        """Append one decision record to the per-attempt trace. Best-effort:
        a broken trace must never break the (best-effort) form fill."""
        try:
            self._trace.append(record)
        except Exception:  # noqa: BLE001
            pass

    # Make the automated Chrome look like a normal browser: hide the
    # "controlled by automation" signals that sites (and Google SSO) reject.
    _STEALTH_ARGS = ["--disable-blink-features=AutomationControlled"]
    _IGNORE_DEFAULT_ARGS = ["--enable-automation"]

    def _launch(self, pw, headless: bool, height: int):
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(self.session_dir),
            headless=headless,
            channel="chrome",
            viewport={"width": 1280, "height": height},
            args=self._STEALTH_ARGS,
            ignore_default_args=self._IGNORE_DEFAULT_ARGS,
            accept_downloads=False,
        )
        # Belt-and-suspenders: blank out navigator.webdriver for every page.
        ctx.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        return ctx

    # ------------------------------------------------------------------
    def _dismiss_cookies(self, page: Page) -> None:
        for sel in (
            "#onetrust-accept-btn-handler",
            "button:has-text('Accetta tutti')",
            "button:has-text('Accept all')",
        ):
            try:
                btn = page.locator(sel)
                if btn.count() and btn.first.is_visible():
                    btn.first.click(timeout=2000)
                    return
            except Exception:  # noqa: BLE001
                continue

    def is_logged_in(self, page: Page) -> bool:
        """Heuristic: the new-item form requires login; a login wall means not logged in."""
        url = page.url
        return "/member/general/login" not in url and "/items/new" in url

    # ------------------------------------------------------------------
    def open_login(self) -> None:
        """Interactive helper: open Vinted so the user can log in once.

        The login is persisted in session_dir for all future runs.
        """
        with sync_playwright() as pw:
            ctx = self._launch(pw, headless=False, height=900)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(f"https://{self.domain}/")
            self._dismiss_cookies(page)
            print(
                "\n>>> A browser window is open. Log in to Vinted, then come back here\n"
                ">>> and press ENTER to save the session and close."
            )
            input()
            ctx.close()

    # ------------------------------------------------------------------
    # Diagnostic capture: dump the live new-item form structure to disk so the
    # dynamic-attribute fill logic can be written from ground truth instead of
    # by trial-and-error. Not part of the normal flow; run via
    #   python run.py inspect-form
    # ------------------------------------------------------------------

    # Tag every interesting element with data-diag-idx and return a record per
    # element so Python can reference any of them by [data-diag-idx='N'].
    _DUMP_FIELDS_JS = r"""() => {
      const wanted = new Set(['INPUT','TEXTAREA','SELECT','BUTTON']);
      const roleSet = new Set(['button','combobox','textbox','listbox','option','menuitem','radio','checkbox']);
      const text = el => (el.innerText || el.value || '').trim().replace(/\s+/g,' ').slice(0,120);
      const labelFor = el => {
        if (el.getAttribute('aria-label')) return el.getAttribute('aria-label');
        if (el.id) {
          const l = document.querySelector(`label[for='${el.id}']`);
          if (l) return (l.innerText||'').trim().replace(/\s+/g,' ');
        }
        const row = el.closest('[data-testid], .input, .c-input, div');
        return row ? (row.innerText||'').trim().replace(/\s+/g,' ').slice(0,80) : '';
      };
      const out = [];
      let idx = 0;
      document.querySelectorAll('*').forEach(el => {
        const role = el.getAttribute('role') || '';
        const tid = el.getAttribute('data-testid') || '';
        const keep = wanted.has(el.tagName) || roleSet.has(role) ||
                     tid || el.getAttribute('aria-haspopup');
        if (!keep) return;
        const r = el.getBoundingClientRect();
        const visible = !!(r.width && r.height);
        if (!visible) return;
        el.setAttribute('data-diag-idx', String(idx));
        out.push({
          idx, tag: el.tagName.toLowerCase(), id: el.id || '',
          testid: tid, role, ariaLabel: el.getAttribute('aria-label') || '',
          ariaHaspopup: el.getAttribute('aria-haspopup') || '',
          placeholder: el.getAttribute('placeholder') || '',
          value: el.value || '', label: labelFor(el), text: text(el),
          outerHTML: el.outerHTML.slice(0, 400),
        });
        idx++;
      });
      return out;
    }"""

    # Dump every visible overlay/option-list currently on screen (after we open
    # a field) plus the option-like items inside each.
    _DUMP_OVERLAYS_JS = r"""() => {
      const sel = "[role=listbox],[role=dialog],[role=menu]," +
        "[data-testid*='dropdown'],[data-testid*='select'],[data-testid*='modal']," +
        "ul[class*='dropdown'],div[class*='dropdown'],[class*='menu']";
      const optSel = "[role=option],[role=menuitem],li,[id$='-result']," +
        "[data-testid*='option'],button";
      const vis = el => { const r = el.getBoundingClientRect(); return !!(r.width && r.height); };
      const txt = el => (el.innerText||'').trim().replace(/\s+/g,' ');
      const out = [];
      document.querySelectorAll(sel).forEach(c => {
        if (!vis(c)) return;
        const opts = [...c.querySelectorAll(optSel)]
          .filter(vis)
          .map(o => ({id:o.id||'', testid:o.getAttribute('data-testid')||'',
                      role:o.getAttribute('role')||'', text: txt(o).slice(0,80)}))
          .filter(o => o.text)
          .slice(0, 60);
        if (!opts.length) return;
        out.push({
          containerId: c.id || '', containerTestid: c.getAttribute('data-testid') || '',
          containerRole: c.getAttribute('role') || '',
          containerClass: (c.getAttribute('class') || '').slice(0, 120),
          optionCount: opts.length, options: opts,
        });
      });
      return out;
    }"""

    def capture_form_diagnostics(self) -> None:
        """Open the logged-in form, let the user pick a category by hand, then
        dump the full DOM structure (HTML, screenshot, a11y tree, every field,
        and each dropdown's option list) to data/diagnostics/<timestamp>/.

        Captures multiple categories per session for maximum coverage.
        """
        out_root = self.session_dir.parent.parent / "data" / "diagnostics"
        with sync_playwright() as pw:
            ctx = self._launch(pw, headless=False, height=1000)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(self.new_item_url, wait_until="domcontentloaded")
                self._dismiss_cookies(page)
                if "/member/general/login" in page.url or "login" in page.url:
                    print("Not logged in to Vinted. Run: python run.py vinted-login")
                    return

                n = 0
                while True:
                    print(
                        "\n>>> In the browser, SELECT A CATEGORY by hand so the extra "
                        "fields\n>>> (Brand, Piattaforma, Condizioni, …) appear. Then press "
                        "ENTER here\n>>> to capture this state."
                    )
                    input()
                    n += 1
                    stamp = time.strftime("%Y%m%d_%H%M%S")
                    out_dir = out_root / f"{stamp}_cat{n}"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    self._capture_one(page, out_dir)
                    print(f"[ok] Captured to {out_dir}")

                    print(
                        "\n>>> Capture another category? Change the category in the "
                        "browser\n>>> and press ENTER, or type 'q' then ENTER to finish."
                    )
                    if input().strip().lower() == "q":
                        break
            finally:
                _try(ctx.close, "close browser context")
        print(f"\nDiagnostics saved under {out_root}")

    def _capture_one(self, page: Page, out_dir: Path) -> None:
        # 1. Raw artifacts.
        _try(lambda: (out_dir / "page.html").write_text(page.content(), encoding="utf-8"),
             "save page.html")
        _try(lambda: page.screenshot(path=str(out_dir / "page.png"), full_page=True),
             "save screenshot")
        _try(
            lambda: (out_dir / "a11y.json").write_text(
                json.dumps(page.accessibility.snapshot(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            ),
            "save a11y snapshot",
        )

        # 2. Broad field dump (also tags elements with data-diag-idx).
        fields: list[dict] = []
        try:
            fields = page.evaluate(self._DUMP_FIELDS_JS)
        except Exception as exc:  # noqa: BLE001
            log.warning("Field dump failed: %s", exc)

        # 3. For each PRODUCT-FORM attribute field (never the header search /
        #    language / nav), open it and capture the open-state DOM + options.
        for f in fields:
            if not self._is_attr_field(f.get("testid", "")):
                continue
            f["overlays"] = self._open_and_dump(page, f, out_dir)

        _try(
            lambda: (out_dir / "fields.json").write_text(
                json.dumps(fields, ensure_ascii=False, indent=2), encoding="utf-8"
            ),
            "save fields.json",
        )
        log.info("Diagnostics: %d fields captured", len(fields))

    @staticmethod
    def _is_attr_field(testid: str) -> bool:
        """True only for the listing form's category/attribute dropdowns.

        Whitelisted by Vinted's testid families (seen in diagnostics):
          catalog/brand/color -> '<x>-select-dropdown-input'
          condition           -> 'category-condition-single-list-input'
          material            -> 'category-material-multi-list-input'
          size                -> 'category-size-single-grid-input'
        Excludes header search, title, description, price, measurements,
        package-size, language selector, nav — so we never click the wrong field.
        """
        tid = (testid or "").lower()
        if not tid.endswith("-input"):
            return False
        if tid in ("title--input", "description--input", "price-input--input",
                   "search-text--input"):
            return False
        if tid.startswith(("measurement", "package", "header", "search")):
            return False
        return (
            "select-dropdown" in tid
            or "-single-list" in tid
            or "-multi-list" in tid
            or "-single-grid" in tid
        )

    # ------------------------------------------------------------------
    # Dynamic attribute-field detection. The 5 hardcoded families in _ATTR_FIELDS
    # only cover the categories we'd manually inspected; every other category left
    # its extra fields manual. Instead we DETECT whatever attribute dropdowns the
    # chosen category rendered (using the same stable testid whitelist as the
    # diagnostics tool) and fill each generically — so any category works with no
    # per-category code. The optional generated catalog (self._catalog) only
    # enriches this (labels, single/multi, exotic flags); it is never required.
    # ------------------------------------------------------------------

    # Map a field's input testid to a coarse 'source' used for query/context and
    # to keep brand's special handling working when detected dynamically.
    @staticmethod
    def _normalize_source(testid: str) -> str:
        tid = (testid or "").lower()
        if tid.startswith("brand-"):
            return "brand"
        if tid.startswith("color-"):
            return "color"
        if tid.startswith("category-size-"):
            return "size"
        if tid.startswith("category-condition-"):
            return "condition"
        if tid.startswith("category-material-"):
            return "material"
        return normalize_testid(testid)  # novel field: its own pattern is the source

    @staticmethod
    def _pretty_label(testid: str) -> str:
        """Human-ish fallback label from a testid when the DOM gave us none."""
        tid = normalize_testid(testid)
        for suffix in ("-select-dropdown", "-single-list", "-multi-list",
                       "-single-grid", "-single", "-multi"):
            if tid.endswith(suffix):
                tid = tid[: -len(suffix)]
                break
        tid = tid[len("category-"):] if tid.startswith("category-") else tid
        return tid.replace("-", " ").replace("_", " ").strip().title() or "Campo"

    def _detect_attr_fields(self, page: Page) -> list[dict]:
        """Find every attribute dropdown the current category rendered.

        Returns family dicts shaped for _fill_one_attribute (label/input/container/
        search/selection_type/source). The category selector itself matches
        _is_attr_field, so it is excluded explicitly. Best-effort: [] on error.
        """
        try:
            records = page.evaluate(self._DUMP_FIELDS_JS)
        except Exception as exc:  # noqa: BLE001
            log.warning("Field detection dump failed: %s", exc)
            return []
        fields: list[dict] = []
        seen: set[str] = set()
        for r in records:
            tid = r.get("testid", "")
            if not self._is_attr_field(tid):
                continue
            if tid == "catalog-select-dropdown-input":
                continue  # the category selector is owned by _fill_category
            if tid in seen:
                continue
            seen.add(tid)
            label = (r.get("label") or r.get("ariaLabel") or "").strip()
            fields.append({
                "label": label or self._pretty_label(tid),
                "input": tid,
                "container": tid[: -len("-input")] + "-content" if tid.endswith("-input") else tid,
                "search": None,  # discovered in the open panel (brand's isn't derivable)
                "selection_type": "multi" if "-multi-list" in tid.lower() else "single",
                "source": self._normalize_source(tid),
            })
        return fields

    def _enrich_family(self, fam: dict, catalog: dict) -> dict:
        """Overlay catalog knowledge onto a detected family (labels, selection_type,
        has_search, exotic). Lookup order: exact testid -> normalized pattern. Missing
        -> return fam unchanged so pure dynamic detection still works."""
        if not catalog:
            return fam
        families = catalog.get("families", {}) or {}
        key = normalize_testid(fam["input"])
        entry = families.get(fam["input"]) or families.get(key)
        # Exotic widgets (flagged by the crawl as needing custom code) -> skip click.
        exotic = catalog.get("exotic", []) or []
        if any((e.get("testid") == fam["input"]) for e in exotic):
            fam = dict(fam)
            fam["exotic"] = True
            return fam
        if not entry:
            return fam
        fam = dict(fam)
        sel = entry.get("selection_type")
        if sel in ("single", "multi"):
            fam["selection_type"] = sel
        if entry.get("has_search"):
            fam["search"] = fam.get("search")  # resolved live; flag only informational
        labels = entry.get("labels") or []
        if labels and (not fam.get("label") or fam["label"] == self._pretty_label(fam["input"])):
            fam["label"] = labels[0]
        return fam

    def _open_and_dump(self, page: Page, field: dict, out_dir: Path) -> list[dict]:
        """Open one attribute field, capture its open-state DOM (full HTML +
        screenshot + structured option dump), then close it cleanly so the next
        field opens unobstructed. Best-effort; never raises."""
        tid = field.get("testid", "") or f"idx{field.get('idx')}"
        safe = re.sub(r"[^a-z0-9_-]", "_", tid.lower())
        sel = f"[data-testid='{tid}']" if field.get("testid") else f"[data-diag-idx='{field['idx']}']"

        self._close_any_popup(page)
        if not _try(lambda: page.click(sel, timeout=2500), f"open {tid}"):
            # Fallback: click the field's chevron.
            chevron = sel.replace("-input'", "-chevron-down'")
            _try(lambda: page.click(chevron, timeout=2000), f"open {tid} via chevron")
        page.wait_for_timeout(1200)

        # Capture the open state in full so the real option DOM is on disk
        # regardless of how the panel is structured.
        _try(lambda: page.screenshot(path=str(out_dir / f"open_{safe}.png")),
             f"screenshot open {tid}")
        _try(
            lambda: (out_dir / f"open_{safe}.html").write_text(
                page.evaluate("() => document.body.innerHTML"), encoding="utf-8"
            ),
            f"save open HTML {tid}",
        )
        overlays: list[dict] = []
        try:
            overlays = page.evaluate(self._DUMP_OVERLAYS_JS)
        except Exception as exc:  # noqa: BLE001
            log.warning("Overlay dump for %s failed: %s", tid, exc)

        self._close_any_popup(page)
        return overlays

    def _close_any_popup(self, page: Page) -> None:
        """Best-effort: dismiss any open dropdown/menu so the next click is clean.

        Vinted's dropdowns don't reliably close on Escape, and clicking a heading
        gets intercepted by the open panel's overlay. Clicking the empty left
        gutter (x=20) — outside the form card and any dropdown — dismisses them
        without hitting another control or the photo dropzone (file dialog)."""
        _try(lambda: page.keyboard.press("Escape"), "press Escape")
        _try(lambda: page.mouse.click(20, 300), "click empty gutter to close popup")
        page.wait_for_timeout(300)

    # ==================================================================
    # Category crawler (dev tool): explore the category tree once and write a
    # generated attribute catalog (data/catalog_attributes.json) that the uploader
    # loads to enrich its dynamic field detection. Run via
    #   python run.py crawl-categories
    # Strategy: try Vinted's internal catalog JSON first (saved as a sidecar for
    # reference), then DRILL the in-form catalog dropdown tree breadth-first,
    # stopping once it stops revealing new attribute-field families (saturation).
    # ==================================================================

    def crawl_categories(
        self,
        out_path: Path,
        *,
        saturation_k: int = 5,
        max_categories: int = 200,
        max_minutes: float = 20.0,
        pace_seconds: float = 1.5,
        fresh: bool = False,
    ) -> dict:
        """Crawl categories and write the attribute catalog. Returns the catalog dict.

        Resumable: results are MERGED into any existing catalog, and the unexplored
        frontier (the BFS queue) + visited leaves + tree state are persisted to a
        `<out>.progress.json` sidecar. So several short sessions accumulate into one
        complete catalog without re-crawling. `fresh=True` ignores prior progress and
        starts over. Saturation's early-stop only applies to a FRESH run (quick
        'map the universe' pass); a resumed run drills until time/cap/empty so the
        tree eventually exhausts across sessions."""
        progress_path = out_path.with_name(out_path.stem + ".progress.json")

        # Merge into any existing catalog (families/exotic carried forward).
        existing = {} if fresh else load_catalog(out_path)
        seen: dict[str, dict] = dict(existing.get("families", {}) or {})
        exotic: dict[str, dict] = {
            e["testid"]: e for e in (existing.get("exotic", []) or []) if e.get("testid")
        }
        # Resume the frontier + tree state from the progress sidecar.
        progress = {} if fresh else load_catalog(progress_path)
        frontier = progress.get("frontier") or None
        visited: set[str] = set(progress.get("visited_leaves", []) or [])
        top_levels: set[str] = set(progress.get("top_levels", []) or [])
        top_seen: set[str] = set(progress.get("top_seen", []) or [])
        resuming = bool(frontier)
        queue: list[list[str]] = [list(p) for p in frontier] if frontier else [[]]
        apply_saturation = not resuming  # resumed runs drill until time/cap/empty

        stats = {"catalogs_visited": 0, "leaves_sampled": 0, "families": 0,
                 "visited_total": len(visited), "resumed": resuming,
                 "stopped_reason": "exhausted", "source": existing.get("source", "browser_drill")}
        log.info("Crawl %s: %d families carried, %d leaves already done, %d frontier paths",
                 "RESUME" if resuming else "FRESH", len(seen), len(visited), len(queue))

        def snapshot() -> dict:
            stats["families"] = len(seen)
            stats["visited_total"] = len(visited)
            return {
                "version": CATALOG_VERSION,
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "domain": self.domain,
                "source": stats["source"],
                "families": seen,
                "exotic": list(exotic.values()),
                "stats": dict(stats),
            }

        def save_progress(complete: bool) -> None:
            _try(lambda: write_catalog(progress_path, {
                "frontier": [] if complete else queue,
                "visited_leaves": sorted(visited),
                "top_levels": sorted(top_levels),
                "top_seen": sorted(top_seen),
                "complete": complete,
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }), "write crawl progress")

        with sync_playwright() as pw:
            ctx = self._launch(pw, headless=self.headless, height=1000)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                if not self._goto_fresh_form(page):
                    print("Could not open the new-item form (login or network). "
                          "Run: python run.py vinted-login")
                    return snapshot()

                # Best-effort: try the internal catalog JSON, save it as a sidecar
                # for reference (the families table below is built from the drill).
                raw = self._try_internal_catalog(page)
                if raw is not None:
                    side = out_path.with_name(out_path.stem + "_raw.json")
                    _try(lambda: write_catalog(side, raw), "write raw catalog sidecar")
                    stats["source"] = "mixed"
                    log.info("Saved internal catalog JSON sidecar: %s", side)

                # Browser-drill the catalog tree. We prioritise UNSAMPLED top-level
                # branches so coverage spreads fast; saturation (fresh runs only)
                # won't fire while a reachable top-level branch is still unsampled.
                deadline = time.time() + max_minutes * 60.0
                no_new = 0
                while queue:
                    if stats["leaves_sampled"] >= max_categories:
                        stats["stopped_reason"] = "max_categories"
                        break
                    if time.time() >= deadline:
                        stats["stopped_reason"] = "max_minutes"
                        break

                    # Diversity-first: prefer a queued path in a branch we haven't
                    # sampled yet; otherwise take the oldest (plain BFS).
                    idx = 0
                    unsampled = top_levels - top_seen
                    if unsampled:
                        for i, p in enumerate(queue):
                            if p and p[0] in unsampled:
                                idx = i
                                break
                    path = queue.pop(idx)

                    try:
                        is_leaf, children, breadcrumb = self._drill_category(page, path)
                    except Exception as exc:  # noqa: BLE001 - per-node best-effort
                        log.warning("Drill failed at %s: %s", " > ".join(path), exc)
                        continue
                    stats["catalogs_visited"] += 1
                    if self._is_datadome(page):
                        stats["stopped_reason"] = "datadome"
                        log.warning("DataDome challenge detected; stopping crawl")
                        break
                    if not is_leaf:
                        if not path:
                            top_levels = set(children)  # the root's children
                        for child in children:
                            queue.append(path + [child])
                        continue

                    # Leaf. Skip if a prior session already recorded it (resume).
                    if breadcrumb in visited:
                        continue
                    visited.add(breadcrumb)
                    stats["leaves_sampled"] += 1
                    if path:
                        top_seen.add(path[0])
                    new_here = self._record_leaf(page, breadcrumb, seen, exotic)
                    write_catalog(out_path, snapshot())   # checkpoint catalog
                    save_progress(complete=False)         # checkpoint frontier
                    log.info("Leaf %s -> %d new (families=%d)", breadcrumb, new_here, len(seen))
                    no_new = no_new + 1 if new_here == 0 else 0
                    # Saturation (fresh runs only): don't stop while any reachable
                    # top-level branch is still unsampled (guarantees full coverage).
                    pending_tops = {p[0] for p in queue if p}
                    unsampled_reachable = (top_levels - top_seen) & pending_tops
                    if apply_saturation and no_new >= saturation_k and not unsampled_reachable:
                        stats["stopped_reason"] = "saturated"
                        break
                    time.sleep(pace_seconds)
            finally:
                _try(ctx.close, "close browser context")

        complete = not queue  # queue empty -> whole tree crawled
        if complete:
            stats["stopped_reason"] = "complete"
        result = snapshot()
        _try(lambda: write_catalog(out_path, result), "write final catalog")
        save_progress(complete=complete)
        stats["pending_frontier"] = len(queue)
        log.info("Crawl done: %d families, %d leaves this run (%d total), stopped=%s, %d frontier left",
                 len(seen), stats["leaves_sampled"], len(visited),
                 stats["stopped_reason"], len(queue))
        return result

    def _try_internal_catalog(self, page: Page):
        """Best-effort probe of Vinted's internal catalog JSON via the logged-in
        session. Returns parsed JSON if a usable tree is found, else None. The exact
        endpoint is unconfirmed, so we try a few and accept any that parse."""
        candidates = ["/api/v2/catalogs", "/api/v2/catalog"]
        for path in candidates:
            try:
                resp = page.request.get(
                    f"https://{self.domain}{path}",
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                if not resp.ok:
                    continue
                data = resp.json()
            except Exception:  # noqa: BLE001
                continue
            text = json.dumps(data)[:5000].lower()
            if "catalog" in text and ("item_attribute" in text or "size_group" in text or "catalogs" in text):
                log.info("Internal catalog JSON reachable at %s", path)
                return data
        return None

    @staticmethod
    def _is_datadome(page: Page) -> bool:
        try:
            url = page.url.lower()
            if "datadome" in url or "captcha" in url:
                return True
            return page.locator("iframe[src*='datadome'], #datadome-captcha").count() > 0
        except Exception:  # noqa: BLE001
            return False

    def _goto_fresh_form(self, page: Page) -> bool:
        """Load a clean /items/new. Re-navigating to the URL we're already on makes
        Chromium abort the SPA navigation (net::ERR_ABORTED), so we hop through
        about:blank first and tolerate the abort — the page usually still lands on
        the form. Returns True only if we end up on the form and not a login wall."""
        for _ in range(2):
            _try(lambda: page.goto("about:blank"), "goto about:blank")
            try:
                page.goto(self.new_item_url, wait_until="domcontentloaded")
            except Exception as exc:  # noqa: BLE001 - ERR_ABORTED; verify url below
                log.info("Form navigation hiccup (%s); verifying", exc)
            self._dismiss_cookies(page)
            url = page.url
            if "/items/new" in url and "/member/general/login" not in url:
                return True
            page.wait_for_timeout(1000)
        url = page.url
        return "/items/new" in url and "/member/general/login" not in url

    def _open_catalog(self, page: Page) -> None:
        self._close_any_popup(page)
        _try(
            lambda: page.click("[data-testid='catalog-select-dropdown-input']", timeout=3000),
            "open catalog dropdown",
        )
        page.wait_for_timeout(700)

    def _catalog_cells(self, page: Page) -> list[dict]:
        """Visible rows in the open catalog dropdown as [{sel,title}] (browse mode
        shows node names; reuse the generic option reader on the catalog panel)."""
        return self._read_field_options(page, "catalog-select-dropdown-content")

    def _drill_category(self, page: Page, path: list[str]) -> tuple[bool, list[str], str]:
        """From a fresh form, open the catalog dropdown and click down `path` (a list
        of node names). Returns (is_leaf, children, breadcrumb). A leaf is when the
        last click closes the panel (category set); a parent still shows child cells."""
        if not self._goto_fresh_form(page):
            return False, [], " > ".join(path)
        self._open_catalog(page)
        if not path:
            cells = self._catalog_cells(page)
            return False, [c["title"] for c in cells], ""
        for name in path:
            cells = self._catalog_cells(page)
            sel = next((c["sel"] for c in cells if c["title"].strip() == name), None)
            if sel is None:
                return False, [], " > ".join(path)  # path no longer navigable
            self._robust_click(page.locator(sel).first)
            page.wait_for_timeout(800)
        # Classify the node we just landed on.
        cells = self._catalog_cells(page)
        breadcrumb = " > ".join(path)
        if cells:
            return False, [c["title"] for c in cells], breadcrumb
        return True, [], breadcrumb  # panel closed -> category set -> leaf

    def _record_leaf(self, page: Page, breadcrumb: str,
                     seen: dict, exotic: dict) -> int:
        """Inspect every attribute field this leaf category rendered, merging each
        into `seen`. Returns how many families/quirks were newly discovered here."""
        new_here = 0
        for fam in self._detect_attr_fields(page):
            key = normalize_testid(fam["input"])
            existed = key in seen
            rec = self._inspect_field(page, fam)
            added = self._merge_family(seen, fam, rec, breadcrumb)
            if not existed or added:
                new_here += 1
        # Note any attribute-looking fields our whitelist didn't match (exotic).
        for cand in self._scan_exotic(page):
            tid = cand["testid"]
            if tid not in exotic:
                exotic[tid] = {"testid": tid, "label": cand.get("label", ""),
                               "reason": "unmatched -input field",
                               "seen_in_categories": [breadcrumb]}
                new_here += 1
            elif breadcrumb not in exotic[tid]["seen_in_categories"]:
                exotic[tid]["seen_in_categories"].append(breadcrumb)
        return new_here

    def _inspect_field(self, page: Page, fam: dict) -> dict:
        """Open one attribute field, read a sample of options + whether it has a
        search box + whether it looks required. Best-effort; closes the panel after."""
        self._close_any_popup(page)
        opened = _try(
            lambda: page.click(f"[data-testid='{fam['input']}']", timeout=2500),
            f"inspect open {fam['label']}",
        )
        page.wait_for_timeout(600)
        has_search = bool(self._discover_search_input(page)) if opened else False
        opts = self._read_field_options(page, fam.get("container", "")) if opened else []
        titles = [o["title"] for o in opts][:12]
        required = self._field_required(page, fam["input"])
        self._close_any_popup(page)
        return {"has_search": has_search, "options": titles, "required": required}

    @staticmethod
    def _merge_family(seen: dict, fam: dict, rec: dict, breadcrumb: str) -> bool:
        """Union a leaf's field record into the families table. Returns True if it
        added a NEW label/quirk (used to drive saturation)."""
        key = normalize_testid(fam["input"])
        entry = seen.setdefault(key, {
            "source": fam["source"], "labels": [],
            "selection_type": fam["selection_type"], "has_search": False,
            "example_options": [], "seen_in_categories": [], "is_required_any": False,
        })
        added = False
        if fam["label"] and fam["label"] not in entry["labels"]:
            entry["labels"].append(fam["label"]); added = True
        if rec["has_search"] and not entry["has_search"]:
            entry["has_search"] = True; added = True
        for t in rec["options"]:
            if t not in entry["example_options"] and len(entry["example_options"]) < 12:
                entry["example_options"].append(t)
        if not any(c.get("breadcrumb") == breadcrumb for c in entry["seen_in_categories"]):
            entry["seen_in_categories"].append(
                {"breadcrumb": breadcrumb, "is_required": rec["required"]})
        if rec["required"] is True:
            entry["is_required_any"] = True
        return added

    def _field_required(self, page: Page, testid: str):
        """True/False/'unknown' — infer required-ness from an asterisk / aria-required
        / a 'facoltativo' marker on the field's row. Best-effort."""
        js = r"""(testid) => {
          const el = document.querySelector(`[data-testid='${testid}']`);
          if (!el) return 'unknown';
          if (el.getAttribute('aria-required') === 'true') return true;
          const row = el.closest('[data-testid], .input, div');
          const txt = (row && row.innerText) || '';
          if (/facoltativ|optional/i.test(txt)) return false;
          if (/\*/.test(txt)) return true;
          return 'unknown';
        }"""
        try:
            return page.evaluate(js, testid)
        except Exception:  # noqa: BLE001
            return "unknown"

    def _scan_exotic(self, page: Page) -> list[dict]:
        """Attribute-looking `-input` fields our whitelist did NOT match — candidates
        that may need custom handling code. Excludes the known structural fields."""
        js = r"""() => {
          const ignore = new Set(['title--input','description--input','price-input--input',
            'price-input','search-text--input','catalog-select-dropdown-input','isbn--input']);
          const out = [];
          document.querySelectorAll("[data-testid$='-input']").forEach(el => {
            const tid = el.getAttribute('data-testid') || '';
            const low = tid.toLowerCase();
            if (ignore.has(tid)) return;
            if (low.startsWith('measurement') || low.startsWith('package') ||
                low.startsWith('header') || low.startsWith('search')) return;
            // already-handled widget kinds are matched in Python by _is_attr_field
            if (low.includes('select-dropdown') || low.includes('-single-list') ||
                low.includes('-multi-list') || low.includes('-single-grid')) return;
            const r = el.getBoundingClientRect();
            if (!(r.width && r.height)) return;
            const lbl = el.getAttribute('aria-label') || el.getAttribute('placeholder') || '';
            out.push({testid: tid, label: lbl});
          });
          return out;
        }"""
        try:
            return page.evaluate(js)
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------------
    def create_listing(self, product: Product, on_filled=None) -> dict[str, object]:
        """Fill a new listing and wait for the user to publish.

        `on_filled`, if given, is called with a summary dict
        {"category_set": bool, "filled": [labels], "manual": [labels]} right after
        the form is filled and BEFORE we block waiting for Publish — so the
        operator is told what's done / what to finish by hand while the browser is
        still on the form. Runs from a worker thread, so the callback must be
        thread-safe (it schedules onto the bot loop).

        Returns {"published": bool, "url": str, "manual_fields": list, "message": str,
        "trace": list, "summary": dict}. `trace`/`summary` feed self-improvement
        mode (what the AI saw and chose at each step); see _trace_add.
        """
        # Reset the per-attempt decision trace + operator notes (one product at a
        # time, so no concurrency — see BUSY_STAGES gating in the pipeline).
        self._trace = []
        self._notes = []
        with sync_playwright() as pw:
            ctx = self._launch(pw, headless=self.headless, height=1000)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(self.new_item_url, wait_until="domcontentloaded")
                self._dismiss_cookies(page)

                if "/member/general/login" in page.url or "login" in page.url:
                    return {
                        "published": False,
                        "url": "",
                        "manual_fields": [],
                        "message": "Not logged in to Vinted. Run: python run.py vinted-login",
                        "trace": self._trace,
                        "summary": {"category_set": False, "filled": [], "manual": []},
                    }

                self._upload_photos(page, product.images)
                self._fill_text(page, product)
                self._fill_price(page, product.suggested_price)
                category_set = self._fill_category(page, product)
                # ISBN field only renders once a book category is chosen, so fill
                # it after the category step (no-ops for non-book categories).
                self._fill_isbn(page, product)
                filled, manual_fields = self._fill_dynamic_attributes(page, product)
                summary = {
                    "category_set": category_set,
                    "filled": filled,
                    "manual": manual_fields,
                    "notes": list(self._notes),
                }
                if on_filled is not None:
                    _try(lambda: on_filled(summary), "notify form filled")

                log.info("Form filled; waiting up to %ds for user to publish", self.publish_wait)
                published, url = self._wait_for_publish(page)
                if published:
                    return {"published": True, "url": url,
                            "manual_fields": manual_fields, "message": "Published.",
                            "trace": self._trace, "summary": summary}
                return {
                    "published": False,
                    "url": "",
                    "manual_fields": manual_fields,
                    "message": "Timed out waiting for Publish. The browser stayed open for you.",
                    "trace": self._trace,
                    "summary": summary,
                }
            finally:
                # Keep context closing graceful; session persists on disk.
                _try(ctx.close, "close browser context")

    # ------------------------------------------------------------------
    def _upload_photos(self, page: Page, images: list[str]) -> None:
        # Catch-all dedupe: never upload the same photo twice even if a duplicate
        # slipped through intake (e.g. the seller sent the album twice).
        unique, removed = dedupe_paths(images)
        if removed:
            log.info("Skipping %d duplicate photo(s) at upload", len(removed))
        paths = [str(Path(p)) for p in unique]
        # Vinted renders one or more hidden <input type=file> elements.
        if not _try(
            lambda: page.set_input_files("input[type='file']", paths),
            "set photos via input[type=file]",
        ):
            log.warning("Photo auto-upload failed; please add the %d photos manually", len(paths))
        else:
            log.info("Uploaded %d photos", len(paths))
            page.wait_for_timeout(1500)

    def _fill_text(self, page: Page, product: Product) -> None:
        # Title.
        title_filled = False
        for sel in (
            "input[name='title']",
            "[data-testid='title--input']",
            "input#title",
        ):
            if _try(lambda s=sel: page.fill(s, product.title, timeout=4000), f"fill title via {sel}"):
                title_filled = True
                break
        if not title_filled:
            _try(
                lambda: page.get_by_label("Titolo").fill(product.title),
                "fill title via label",
            )

        # Description.
        desc_filled = False
        for sel in (
            "textarea[name='description']",
            "[data-testid='description--input']",
            "textarea#description",
        ):
            if _try(
                lambda s=sel: page.fill(s, product.description, timeout=4000),
                f"fill description via {sel}",
            ):
                desc_filled = True
                break
        if not desc_filled:
            _try(
                lambda: page.get_by_label("Descrizione").fill(product.description),
                "fill description via label",
            )

    def _fill_price(self, page: Page, price: float) -> None:
        if price <= 0:
            return
        value = f"{price:.2f}".replace(".", ",")  # Italian decimal comma
        for sel in (
            "input[name='price']",
            "[data-testid='price-input--input']",
            "input#price",
        ):
            if _try(lambda s=sel: page.fill(s, value, timeout=4000), f"fill price via {sel}"):
                return
        _try(lambda: page.get_by_label("Prezzo").fill(value), "fill price via label")

    def _fill_isbn(self, page: Page, product: Product) -> None:
        """Fill the ISBN field for books/comics. The field (testid 'isbn--input',
        name 'isbn' — captured live via scripts/inspect_isbn.py) only renders once a
        book category is chosen, so this is called after _fill_category and simply
        no-ops on non-book categories. Filling it also makes Vinted auto-populate the
        book's author/title. Best-effort: any miss is logged and swallowed."""
        isbn = (getattr(product, "isbn", "") or "").strip()
        if not isbn:
            return
        page.wait_for_timeout(500)  # let the field mount after category select
        for sel in (
            "[data-testid='isbn--input']",
            "input[name='isbn']",
            "input#isbn",
        ):
            if _try(lambda s=sel: page.fill(s, isbn, timeout=2500), f"fill ISBN via {sel}"):
                log.info("ISBN set: %s", isbn)
                return
        log.info("ISBN field not found for this category; leaving manual")

    def _robust_click(self, el) -> bool:
        """Click that survives off-screen elements and click-intercepting parents."""
        try:
            el.scroll_into_view_if_needed(timeout=2000)
        except Exception:  # noqa: BLE001
            pass
        try:
            el.click(timeout=3000)
            return True
        except Exception:  # noqa: BLE001
            pass
        # Fallback: force past actionability checks (covered / non-stable rows).
        try:
            el.click(force=True, timeout=3000)
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Robust click failed: %s", exc)
            return False

    def _category_search_results(self, page: Page) -> list[dict]:
        """Read the form category-search result cells as [{id, text}] (full path)."""
        js = r"""() => {
          const c = document.querySelector("[data-testid='catalog-select-dropdown-content']");
          if (!c) return [];
          return [...c.querySelectorAll("[id^='catalog-search-'][id$='-result']")]
            .map(e => {
              const r = e.getBoundingClientRect();
              return {id: e.id,
                      text: (e.innerText || '').trim().replace(/\s+/g,' '),
                      visible: !!(r.width && r.height)};
            })
            .filter(o => o.visible && o.text);
        }"""
        try:
            return page.evaluate(js)
        except Exception as exc:  # noqa: BLE001
            log.warning("Reading category results failed: %s", exc)
            return []

    def _fill_category(self, page: Page, product) -> bool:
        """Select the listing category via the form's SEARCH box (the reliable path).
        Returns True if a category was set, False if left for the human.

        The form's category field (#catalog-search-input) filters categories as you
        type and returns result cells whose text is the full breadcrumb (e.g.
        "Cuscini Casa > Tessili"). Clicking a result SETS the category without any
        navigation. The AI picks the best-matching result. (We deliberately do NOT
        touch the header 'Catalogo' menu, whose links navigate away and broke the
        form before.)
        """
        if not self.autofill_category or self.ai is None:
            return False

        if not _try(
            lambda: page.click("[data-testid='catalog-select-dropdown-input']", timeout=3000),
            "open category field",
        ):
            log.info("Category field not found; leaving category manual")
            return False
        page.wait_for_timeout(600)

        # Vinted pre-populates recommended categories (inferred from the photos and
        # title) in the dropdown BEFORE any typing. The operator confirmed these are
        # often correct, so try them first. Fully gated: the AI must positively pick
        # one and the click must not navigate away, else we fall through to search.
        suggested = self._category_search_results(page)
        if suggested:
            paths = [r["text"] for r in suggested]
            log.info("Suggested categories: %s", paths)
            try:
                choice = self.ai.choose_category_result(
                    product.item_name, product.attributes, paths
                )
            except Exception as exc:  # noqa: BLE001
                choice = ""
                log.warning("Suggested-category chooser failed: %s", exc)
            if choice:
                rid = next((r["id"] for r in suggested if r["text"] == choice), None)
                if rid and self._robust_click(page.locator(f"#{rid}").first):
                    page.wait_for_timeout(700)
                    if "/items/new" in page.url:
                        log.info("Category set from suggestion: %s", choice)
                        self._trace_add({
                            "phase": "category", "search_terms": ["(suggested)"],
                            "term": "(suggested)", "results": paths,
                            "ai_choice": choice, "clicked": True,
                            "navigated_away": False, "category_set": True})
                        return True
                    log.warning("Suggested-category click navigated away (%s)", page.url)

        terms = self.ai.category_search_terms(product.item_name, product.category_path)
        if not terms:
            return False
        # Try each search term in turn. A term may return results the AI rejects
        # (e.g. an over-broad query); don't give up — fall through to the next
        # term, which is often more specific (item-name words like "HP"/"laptop").
        for term in terms:
            if not _try(
                lambda t=term: page.fill("#catalog-search-input", t, timeout=3000),
                f"type category search '{term}'",
            ):
                continue
            page.wait_for_timeout(1100)
            results = self._category_search_results(page)
            log.info("Category search %r -> %d results", term, len(results))
            paths = [r["text"] for r in results]
            if not results:
                self._trace_add({"phase": "category", "search_terms": terms, "term": term,
                                 "results": [], "ai_choice": "", "clicked": False,
                                 "navigated_away": False, "category_set": False})
                continue
            try:
                choice = self.ai.choose_category_result(
                    product.item_name, product.attributes, paths
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Category chooser failed: %s", exc)
                self._trace_add({"phase": "category", "search_terms": terms, "term": term,
                                 "results": paths, "ai_choice": f"(chooser error: {exc})",
                                 "clicked": False, "navigated_away": False, "category_set": False})
                continue
            if not choice:
                log.info("No suitable category for term %r; trying next term", term)
                self._trace_add({"phase": "category", "search_terms": terms, "term": term,
                                 "results": paths, "ai_choice": "", "clicked": False,
                                 "navigated_away": False, "category_set": False})
                continue
            rid = next((r["id"] for r in results if r["text"] == choice), None)
            if rid is None:
                self._trace_add({"phase": "category", "search_terms": terms, "term": term,
                                 "results": paths, "ai_choice": choice, "clicked": False,
                                 "navigated_away": False, "category_set": False})
                continue
            if not self._robust_click(page.locator(f"#{rid}").first):
                log.info("Could not click category result; leaving manual")
                self._trace_add({"phase": "category", "search_terms": terms, "term": term,
                                 "results": paths, "ai_choice": choice, "clicked": False,
                                 "navigated_away": False, "category_set": False})
                return False
            page.wait_for_timeout(700)
            if "/items/new" not in page.url:
                log.warning("Category click navigated away (%s)", page.url)
                self._trace_add({"phase": "category", "search_terms": terms, "term": term,
                                 "results": paths, "ai_choice": choice, "clicked": True,
                                 "navigated_away": True, "category_set": False})
                return False
            log.info("Category set: %s", choice)
            self._trace_add({"phase": "category", "search_terms": terms, "term": term,
                             "results": paths, "ai_choice": choice, "clicked": True,
                             "navigated_away": False, "category_set": True})
            return True

        log.info("No suitable category among any search term; leaving category manual")
        return False

    # ------------------------------------------------------------------
    # Dynamic attribute fields (Brand / Taglia / Condizioni / Colori / Materiale)
    # These appear ONLY after a category is chosen and vary per category. Each is
    # a custom dropdown that mounts an option panel in a portal while open.
    # Field families and their exact selectors were captured with
    #   python run.py inspect-form
    # (see data/diagnostics/). The category field itself is handled by
    # _fill_category above; here we fill whatever attribute fields are present.
    # ------------------------------------------------------------------

    # input testid -> the panel that opens is the same prefix with -content.
    # 'search' is the testid of the in-panel search box for big lists (brand),
    # or None for fully-listed pickers (condition/color/material/size).
    _ATTR_FIELDS = [
        {"label": "Brand", "input": "brand-select-dropdown-input",
         "search": "brand-search--input", "source": "brand"},
        {"label": "Taglia", "input": "category-size-single-grid-input",
         "search": None, "source": "size"},
        {"label": "Condizioni", "input": "category-condition-single-list-input",
         "search": None, "source": "condition"},
        {"label": "Colori", "input": "color-select-dropdown-input",
         "search": None, "source": "color"},
        {"label": "Materiale", "input": "category-material-multi-list-input",
         "search": None, "source": "material"},
    ]

    # Read the option rows inside an open dropdown panel as [{sel, title}].
    # Works across all families: list/grid options carry a stable data-testid
    # like 'condition-6' / 'color-1' / 'size-group-14-grid-option-206' (with the
    # human label in a '<testid>--title' child), while brand/category results
    # carry an id ('brand-14939' / '...-result'). We skip '--title/-content/
    # -suffix' children and the search input itself.
    _READ_OPTIONS_JS = r"""(containerTestid) => {
      const c = document.querySelector(`[data-testid='${containerTestid}']`);
      if (!c) return [];
      const seen = new Set(); const out = [];
      const sel = "[role='button'],[role='checkbox'],[role='option']," +
                  "[id$='-result'],[id^='brand-']";
      c.querySelectorAll(sel).forEach(el => {
        if (el.tagName === 'INPUT') return;
        const tid = el.getAttribute('data-testid') || '';
        if (tid.includes('--')) return;                 // skip sub-elements
        const r = el.getBoundingClientRect();
        if (!(r.width && r.height)) return;             // visible only
        const key = tid || el.id;
        if (!key || seen.has(key)) return; seen.add(key);
        const t = el.querySelector("[data-testid$='--title']");
        const title = ((t ? t.innerText : el.innerText) || '')
                        .trim().replace(/\s+/g, ' ');
        if (!title) return;
        out.push({sel: tid ? `[data-testid='${tid}']` : `[id='${el.id}']`,
                  title: title.slice(0, 80)});
      });
      return out;
    }"""

    def _attr_context(self, product) -> dict:
        """Compact bundle of everything we know, for the AI option chooser.

        Includes the whole recognised-attribute bag so NOVEL fields detected
        dynamically (e.g. Memoria, Modello) have signal to choose from, not just
        the five we originally hardcoded."""
        answers = {q.key: q.answer for q in product.questions if q.answer}
        return {
            "item_name": product.item_name,
            "brand": product.brand,
            "condition": product.condition,
            "color": product.attributes.get("color", ""),
            "material": product.attributes.get("material", ""),
            "attributes": dict(product.attributes),
            "seller_answers": answers,
        }

    def _read_field_options(self, page: Page, container_testid: str) -> list[dict]:
        try:
            return page.evaluate(self._READ_OPTIONS_JS, container_testid)
        except Exception as exc:  # noqa: BLE001
            log.warning("Reading options for %s failed: %s", container_testid, exc)
            return []

    def _fill_dynamic_attributes(self, page: Page, product) -> tuple[list[str], list[str]]:
        """Fill every attribute field the chosen category rendered. Returns
        (filled, manual): labels successfully set, and labels present but left for
        the human. Fields not present for this category appear in neither list.

        Fields are DETECTED from the live form (any category, no hardcoded list),
        then optionally enriched by the generated catalog. Exotic widgets the catalog
        flagged as needing custom code are reported manual rather than mis-clicked."""
        filled: list[str] = []
        manual: list[str] = []
        if not self.autofill_category or self.ai is None:
            return filled, manual
        context = self._attr_context(product)
        for fam in self._detect_attr_fields(page):
            fam = self._enrich_family(fam, self._catalog)
            if fam.get("exotic"):
                log.info("%s: exotic widget (catalog-flagged); leaving manual", fam["label"])
                manual.append(fam["label"])
                continue
            if self._fill_one_attribute(page, product, fam, context):
                filled.append(fam["label"])
            else:
                manual.append(fam["label"])
        return filled, manual

    @staticmethod
    def _discover_search_input(page: Page) -> str:
        """Return the testid of a visible in-panel search box (e.g. 'brand-search--input')
        in the currently open dropdown, or "" if none. The search testid is NOT
        derivable from the field's input testid, so we read it from the live panel."""
        js = r"""() => {
          const els = [...document.querySelectorAll("[data-testid$='-search--input']")];
          for (const e of els) {
            const r = e.getBoundingClientRect();
            if (r.width && r.height) return e.getAttribute('data-testid') || '';
          }
          return '';
        }"""
        try:
            return page.evaluate(js) or ""
        except Exception:  # noqa: BLE001
            return ""

    def _fill_one_attribute(self, page: Page, product, fam: dict, context: dict) -> bool:
        """Open one attribute dropdown, let the AI pick from the live options,
        click it. Best-effort: any failure returns False (-> left for the human).

        Detection-driven: `fam` may be a hardcoded family OR one discovered live for
        a category we've never seen. The in-panel search box and multi-vs-single
        behaviour are resolved at runtime so novel fields just work."""
        label = fam["label"]
        container = fam.get("container") or fam["input"].replace("-input", "-content")
        self._close_any_popup(page)
        if not _try(
            lambda: page.click(f"[data-testid='{fam['input']}']", timeout=3000),
            f"open {label} field",
        ):
            return False
        page.wait_for_timeout(700)

        # Big lists (brand) need a typed query to surface the right options. The
        # search box testid is discovered live (brand's isn't derivable from input).
        search_tid = fam.get("search") or self._discover_search_input(page)
        query = self._query_for(fam["source"], product) if search_tid else ""
        if query and search_tid:
            _try(
                lambda: page.fill(f"[data-testid='{search_tid}']", query, timeout=3000),
                f"type {label} search",
            )
            page.wait_for_timeout(1100)

        options = self._read_field_options(page, container)
        if fam["source"] == "brand":
            # When no real brand matches, Vinted offers a synthetic "Utilizza «X»
            # come brand" (create-custom-brand) row. Drop it — never auto-create a
            # custom brand from a possibly-misread name.
            options = [o for o in options if not _is_custom_brand_option(o["title"])]
        titles = [o["title"] for o in options]

        def trace(choice: str, result: str) -> None:
            self._trace_add({"phase": "attribute", "label": label, "query": query,
                             "options": titles, "ai_choice": choice, "result": result})

        # Multi-select fields (e.g. Materiale) may take more than one value. Only
        # engage the multi path when the field is KNOWN multi — unknown/single
        # fields keep the exact single-pick behaviour (no regression).
        if fam.get("selection_type") == "multi" and fam["source"] != "brand":
            return self._pick_multi(page, label, context, container, options, trace)

        # ---- single-select (unchanged behaviour) ----
        # Let the AI pick a real catalogued option (skip if brand has nothing to
        # search — we go straight to the no-brand fallback below).
        choice = ""
        if options and (fam["source"] != "brand" or query):
            try:
                choice = self.ai.choose_attribute_option(label, context, titles)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s chooser failed: %s", label, exc)

        # Brand: if no real brand was chosen (none to search, or none matched),
        # explicitly select "Annuncio senza brand" rather than leaving it manual.
        if fam["source"] == "brand" and not choice:
            # We only searched when a real brand name was known (`query`). If that
            # returned zero catalogue matches, the brand may genuinely exist on
            # Vinted under a spelling our search missed — flag it to the operator
            # instead of silently burying a real label as "no brand".
            if query:
                log.info("Brand %r returned no catalogue match; flagging to operator", query)
                self._notes.append(f"Brand «{query}» non trovato in catalogo — verifica/aggiungilo a mano")
            ok = self._select_no_brand(page)
            trace("Annuncio senza brand" if ok else "", "no_brand" if ok else "manual")
            return ok

        if not choice:
            log.info("%s: AI found no matching option; leaving manual", label)
            trace("", "manual")
            self._close_any_popup(page)
            return False

        sel = next((o["sel"] for o in options if o["title"] == choice), None)
        if not sel or not self._robust_click(page.locator(sel).first):
            log.info("%s: could not click %r; leaving manual", label, choice)
            trace(choice, "manual")
            self._close_any_popup(page)
            return False
        page.wait_for_timeout(500)
        self._close_any_popup(page)
        log.info("%s set: %s", label, choice)
        trace(choice, "filled")
        return True

    def _pick_multi(self, page: Page, label: str, context: dict, container: str,
                    options: list[dict], trace) -> bool:
        """Pick up to 3 values for a multi-select field. The panel stays open after
        each click, so we re-read and ask again until the AI returns "" (nothing else
        fits) or the cap is hit. Best-effort: returns True if at least one was set."""
        picked: list[str] = []
        current = options
        for _ in range(3):
            remaining = [o for o in current if o["title"] not in picked]
            if not remaining:
                break
            rem_titles = [o["title"] for o in remaining]
            try:
                ctx = dict(context)
                ctx["already_selected"] = picked
                choice = self.ai.choose_attribute_option(label, ctx, rem_titles)
            except Exception as exc:  # noqa: BLE001
                log.warning("%s chooser failed: %s", label, exc)
                break
            if not choice:
                break
            sel = next((o["sel"] for o in remaining if o["title"] == choice), None)
            if not sel or not self._robust_click(page.locator(sel).first):
                log.info("%s: could not click %r; stopping", label, choice)
                break
            picked.append(choice)
            page.wait_for_timeout(400)
            current = self._read_field_options(page, container) or current
        self._close_any_popup(page)
        if picked:
            log.info("%s set: %s", label, ", ".join(picked))
            trace(", ".join(picked), "filled")
            return True
        log.info("%s: AI found no matching option; leaving manual", label)
        trace("", "manual")
        return False

    def _select_no_brand(self, page: Page) -> bool:
        """Select Vinted's "Annuncio senza brand" entry (id 'empty-brand'). Used
        when the item has no brand or its brand isn't in Vinted's catalogue. The
        brand dropdown is assumed already open; clear any typed query first so the
        full list (which contains the no-brand row) is shown."""
        _try(
            lambda: page.fill("[data-testid='brand-search--input']", "", timeout=2000),
            "clear brand search",
        )
        page.wait_for_timeout(500)
        if self._robust_click(page.locator("#empty-brand").first):
            page.wait_for_timeout(400)
            self._close_any_popup(page)
            log.info("Brand set: Annuncio senza brand")
            return True
        log.info("Brand: could not select 'Annuncio senza brand'; leaving manual")
        self._close_any_popup(page)
        return False

    @staticmethod
    def _query_for(source: str, product) -> str:
        """Search query for a search-type field. Only brand uses one today."""
        if source == "brand":
            b = (product.brand or "").strip()
            return "" if b.lower() in ("", "unknown", "sconosciuto", "no brand") else b
        return ""

    def _wait_for_publish(self, page: Page) -> tuple[bool, str]:
        """Poll until the form is left behind (publish succeeded) or timeout.

        We start ON /items/new. Pressing Publish navigates away — usually to the
        new item page (/items/<id>-slug), but Vinted may instead land on the
        seller's closet, a 'promote your item' step, or a success screen. So we
        treat ANY move off /items/new (that isn't a login wall) as published,
        rather than requiring a specific /items/<id> URL — that narrow check was
        missing real publishes and timing out. The final URL is logged so the
        real post-publish destination is on record.
        """
        deadline = time.time() + self.publish_wait
        while time.time() < deadline:
            url = page.url
            on_form = "/items/new" in url
            on_login = "/member/general/login" in url or "login" in url
            if not on_form and not on_login:
                log.info("Publish detected; landed on %s", url)
                # Prefer the item-page URL; otherwise hand back whatever we got.
                return True, url if "/items/" in url else ""
            try:
                page.wait_for_timeout(1500)
            except PWTimeout:
                pass
            except Exception:  # noqa: BLE001 - page may navigate/close
                break
        log.info("Publish wait timed out; last URL was %s", page.url)
        return False, ""
