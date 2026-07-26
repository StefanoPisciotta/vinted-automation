"""Pipeline orchestration: ties watcher -> AI -> pricing -> uploader together,
driven by the Telegram conversation. All blocking work (Claude CLI, HTTP,
Playwright) is pushed to worker threads so the asyncio bot stays responsive.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import shutil
from datetime import datetime
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from .images import dedupe_paths
from .models import Product, Stage

log = logging.getLogger("pipeline")


def md(s) -> str:
    """Escape dynamic text for Telegram HTML parse mode.

    We use ParseMode.HTML everywhere because legacy Markdown can't escape special
    characters (a stray _ or * crashes the whole message). In HTML only < > &
    are special, and html.escape handles them reliably. Templates use <b>/<i>.
    """
    return html.escape(str(s))


def _clean_query(brand: str, item_name: str) -> str:
    """Build a focused Vinted search query: drop quotes/parentheses and
    de-duplicate words (the brand often repeats inside item_name)."""
    raw = f"{brand} {item_name}"
    raw = re.sub(r"[\"'()\[\]·–—]", " ", raw)
    seen: set[str] = set()
    words: list[str] = []
    for w in raw.split():
        lw = w.lower()
        if lw not in seen:
            seen.add(lw)
            words.append(w)
    return " ".join(words[:8]).strip()

# Stages that mean "a product is actively being worked / talked about".
BUSY_STAGES = {
    Stage.RECOGNIZING,
    Stage.ASKING,
    Stage.PRICING,
    Stage.AWAITING_APPROVAL,
    Stage.UPLOADING,
}


class Pipeline:
    """Holds shared services and the per-stage logic."""

    def __init__(self, services):
        self.s = services  # see bot.Services
        # Self-improvement mode: chat_id -> path of the report awaiting the
        # operator's (optional, non-blocking) feedback. See _run_self_improve.
        self._pending_improve: dict[int, str] = {}

    # -- helpers ------------------------------------------------------------
    @property
    def chat_id(self) -> int:
        return self.s.config.allowed_user_ids[0]

    async def send(self, ctx: ContextTypes.DEFAULT_TYPE, text: str, **kw):
        await ctx.bot.send_message(
            chat_id=self.chat_id, text=text, parse_mode=ParseMode.HTML, **kw
        )

    @staticmethod
    def _is_book(category_path: list[str]) -> bool:
        """True for book-like categories (books, comics, manga, magazines), where
        Vinted's form has an ISBN field worth filling."""
        blob = " ".join(category_path or []).lower()
        return bool(re.search(r"libri|fumett|manga|rivist|book|comic", blob))

    def _move_folder(self, product: Product, dest_root: Path) -> None:
        src = Path(product.folder)
        if not src.exists():
            return
        dest = dest_root / src.name
        try:
            if dest.exists():
                dest = dest_root / f"{src.name}_{product.id}"
            shutil.move(str(src), str(dest))
            product.folder = str(dest)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not move folder %s: %s", src, exc)

    # -- 1. ingest + recognition -------------------------------------------
    async def poll_and_advance(self, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """JobQueue tick: ingest new folders, then start the next product if free."""
        store = self.s.store

        # Ingest newly-ready folders as DETECTED (only if folder watching is on).
        if self.s.config.get("watcher", "enabled", default=False):
            for product in self.s.watcher.scan():
                store.add(product)
                log.info("Ingested product %s (%s)", product.id, Path(product.folder).name)

        # If something is already in flight, do nothing else.
        if store.find_by_stage(*BUSY_STAGES):
            return

        # Start the oldest pending product.
        pending = store.find_by_stage(Stage.DETECTED)
        if not pending:
            return
        product = sorted(pending, key=lambda p: p.created_at)[0]
        await self.run_recognition(ctx, product)

    async def ingest_batch(
        self, ctx: ContextTypes.DEFAULT_TYPE, images: list[str], caption: str = ""
    ) -> None:
        """Register a batch of photos (already downloaded) as a new product and,
        if nothing else is in flight, start working on it immediately."""
        if not images:
            return
        # Drop content-duplicate photos (e.g. the same album sent twice).
        images, removed = dedupe_paths(images, delete_dups=True)
        if removed:
            log.info("Ignored %d duplicate photo(s) in batch", len(removed))
            await self.send(
                ctx, f"🔁 Ho ignorato {len(removed)} foto duplicate."
            )
        product = Product(folder=str(Path(images[0]).parent), images=images, caption=caption)
        self.s.store.add(product)
        log.info("Ingested Telegram batch %s (%d photos)", product.id, len(images))

        if self.s.store.find_by_stage(*BUSY_STAGES):
            queued = len(self.s.store.find_by_stage(Stage.DETECTED))
            await self.send(
                ctx,
                f"📥 Got {len(images)} photos — <b>queued</b> (position {queued}). "
                f"I'll get to it after the current item.",
            )
            return
        await self.run_recognition(ctx, product)

    async def run_recognition(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product) -> None:
        product.stage = Stage.RECOGNIZING
        self.s.store.save()
        await self.send(
            ctx,
            f"🔎 Got <b>{product.photo_count} photos</b>. Identifying the item…",
        )
        max_imgs = self.s.config.get("ai", "max_images_per_product", default=6)
        try:
            result = await asyncio.to_thread(
                self.s.ai.recognize, product.images[:max_imgs], product.caption
            )
        except Exception as exc:  # noqa: BLE001
            product.stage = Stage.FAILED
            product.last_error = str(exc)
            self.s.store.save()
            await self.send(ctx, f"⚠️ Recognition failed: {md(exc)}")
            return

        product.item_name = result.get("item_name", "Unknown item")
        product.brand = result.get("brand", "")
        product.category_path = result.get("category_path", []) or []
        product.attributes = {
            "color": result.get("color", ""),
            "material": result.get("material", ""),
            "condition_guess": result.get("condition_guess", ""),
            "notable_features": result.get("notable_features", []),
            "visible_flaws": result.get("visible_flaws", []),
        }
        product.recognition_notes = result.get("recognition_notes", "")

        # ISBN for books/comics: prefer what was read off the photos; if missing,
        # web-look it up by title/author (only for book-like categories, to keep
        # the extra call off everything else).
        product.isbn = str(result.get("isbn", "") or "").strip()
        if not product.isbn and self._is_book(product.category_path):
            try:
                product.isbn = await asyncio.to_thread(
                    self.s.ai.lookup_isbn,
                    product.item_name,
                    product.brand,
                    product.attributes,
                )
            except Exception as exc:  # noqa: BLE001 - best-effort enrichment
                log.warning("ISBN lookup failed: %s", exc)

        from .models import Question

        product.questions = [
            Question(key=q.get("key", f"q{i}"), text=q.get("text", ""))
            for i, q in enumerate(result.get("questions", []))
            if q.get("text")
        ]
        product.question_index = 0

        # Build a recognition summary.
        cat = " › ".join(product.category_path) if product.category_path else "—"
        flaws = product.attributes.get("visible_flaws") or []
        lines = [
            f"📦 <b>Item:</b> {md(product.item_name)}",
            f"🏷 <b>Brand:</b> {md(product.brand or '—')}",
            f"🗂 <b>Category:</b> {md(cat)}",
            f"🎨 <b>Colour:</b> {md(product.attributes.get('color') or '—')}",
            f"📸 <b>Photos of this product:</b> {product.photo_count}",
        ]
        if flaws:
            lines.append(f"⚠️ <b>Visible flaws:</b> {md(', '.join(flaws))}")
        if result.get("looks_like_multiple_products"):
            lines.append(
                "\n❗ These photos <b>might show more than one product</b>. "
                "If so, cancel with /skip and split them into separate folders."
            )
        await self.send(ctx, "\n".join(lines))

        if product.questions:
            product.stage = Stage.ASKING
            self.s.store.save()
            await self._ask_all_questions(ctx, product)
        else:
            await self.run_pricing(ctx, product)

    # -- 2. questions (all at once) ----------------------------------------
    async def _ask_all_questions(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product) -> None:
        if not product.questions:
            await self.run_pricing(ctx, product)
            return
        lines = [
            "❓ <b>Alcune domande</b> — rispondi pure tutte in un solo messaggio:",
            "",
        ]
        for i, q in enumerate(product.questions, 1):
            lines.append(f"{i}. {md(q.text)}")
        lines.append("")
        lines.append("<i>Se qualcosa non lo sai, salta pure quella domanda.</i>")
        await self.send(ctx, "\n".join(lines))

    async def handle_answer(self, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> bool:
        """Consume one combined reply answering all questions at once.

        Returns True if the text was consumed as the answer.
        """
        product = self.s.store.active_for_user()
        if product is None or product.stage != Stage.ASKING:
            return False

        # Keep the raw reply so nothing is lost.
        product.attributes["seller_note"] = text.strip()
        questions = [{"key": q.key, "text": q.text} for q in product.questions]
        mapping = await asyncio.to_thread(self.s.ai.map_answers, questions, text.strip())
        for q in product.questions:
            ans = mapping.get(q.key, "")
            if ans:
                q.answer = str(ans)
        self.s.store.save()
        await self.run_pricing(ctx, product)
        return True

    # -- 3. pricing + listing ----------------------------------------------
    async def run_pricing(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product) -> None:
        product.stage = Stage.PRICING
        self.s.store.save()
        await self.send(ctx, "💶 Researching comparable prices on Vinted and writing the listing…")

        query = _clean_query(product.brand, product.item_name)
        research = await asyncio.to_thread(self.s.pricing.research, query)

        comparables: list[dict] = []
        market_band = "No comparable data found on Vinted."
        if research is not None:
            product.price_low = research.low
            product.price_high = research.high
            comparables = research.comparables
            market_band = research.band()

        answers = {q.key: q.answer for q in product.questions}
        try:
            listing = await asyncio.to_thread(
                self.s.ai.build_listing,
                product.item_name,
                product.brand,
                product.attributes,
                answers,
                comparables,
                self.s.config.currency_symbol,
            )
        except Exception as exc:  # noqa: BLE001
            product.stage = Stage.FAILED
            product.last_error = str(exc)
            self.s.store.save()
            await self.send(ctx, f"⚠️ Could not write the listing: {md(exc)}")
            return

        product.title = listing.get("title", product.item_name)
        product.description = listing.get("description", "")
        product.condition = listing.get("condition", product.attributes.get("condition_guess", ""))
        # The AI decides the price (judging comparables + what the seller paid).
        try:
            ai_price = float(listing.get("suggested_price", 0) or 0)
        except (TypeError, ValueError):
            ai_price = 0.0
        product.suggested_price = round(ai_price, 0)
        reasoning = listing.get("price_reasoning", "").strip()
        product.price_basis = " · ".join(x for x in [reasoning, market_band] if x)
        product.stage = Stage.AWAITING_APPROVAL
        self.s.store.save()
        await self._send_approval(ctx, product)

    async def _send_approval(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product) -> None:
        sym = self.s.config.currency_symbol
        price_line = (
            f"{sym}{product.suggested_price:.0f}"
            if product.suggested_price > 0
            else "<i>not set — tap ✏️ Prezzo</i>"
        )
        text = (
            f"🧾 <b>Listing ready for review</b>\n\n"
            f"<b>Title:</b> {md(product.title)}\n\n"
            f"<b>Description:</b>\n{md(product.description)}\n\n"
            f"<b>Condition:</b> {md(product.condition or '—')}\n"
            f"<b>Price:</b> {price_line}\n"
            f"<i>{md(product.price_basis)}</i>\n\n"
            f"Approve to open Vinted with everything pre-filled."
        )
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Approva", callback_data=f"approve:{product.id}"),
                    InlineKeyboardButton("✏️ Prezzo", callback_data=f"price:{product.id}"),
                ],
                [
                    InlineKeyboardButton("💡 Suggerimenti", callback_data=f"instruct:{product.id}"),
                    InlineKeyboardButton("🔁 Riscrivi", callback_data=f"rewrite:{product.id}"),
                ],
                [
                    InlineKeyboardButton("❌ Rifiuta", callback_data=f"reject:{product.id}"),
                ],
            ]
        )
        await ctx.bot.send_message(
            chat_id=self.chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=kb
        )

    # -- 4. approval callbacks ---------------------------------------------
    async def on_approve(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product) -> None:
        if product.suggested_price <= 0:
            await self.send(ctx, "Please set a price first with ✏️ Price.")
            await self._send_approval(ctx, product)
            return
        product.stage = Stage.UPLOADING
        self.s.store.save()
        cat = " › ".join(product.category_path) if product.category_path else "—"
        await self.send(
            ctx,
            "🚀 Opening Vinted and pre-filling the listing. A browser window will appear.\n"
            f"👉 Suggested <b>category</b>: {md(cat)}\n"
            "Review category/size, then press <b>Publish</b> there.",
        )

        # Report which detail fields were/weren't auto-filled while the browser is
        # still on the form (create_listing then blocks until the human publishes).
        loop = asyncio.get_running_loop()

        def notify_filled(summary: dict) -> None:
            category_set = summary.get("category_set", False)
            filled = summary.get("filled", [])
            manual = summary.get("manual", [])
            notes = summary.get("notes", [])
            lines = ["📋 <b>Dettagli</b>:"]
            if not category_set:
                lines.append("⚠️ <b>Categoria NON impostata</b> — scegli la categoria a mano "
                             "(gli altri campi appaiono solo dopo).")
            if filled:
                lines.append(f"✅ Compilati: {md(', '.join(filled))}")
            if manual:
                lines.append(f"✋ Da completare a mano: {md(', '.join(manual))}")
            for note in notes:
                lines.append(f"⚠️ {md(note)}")
            if category_set and not filled and not manual:
                lines.append("✅ Categoria impostata; nessun altro campo per questa categoria.")
            lines.append("Controlla e premi <b>Pubblica</b>.")
            asyncio.run_coroutine_threadsafe(self.send(ctx, "\n".join(lines)), loop)

        # In self-improvement mode, remember where the run log is so we can grab
        # just this item's slice afterwards (rotation-safe; see _read_log_tail).
        log_start = self._log_offset() if self.s.self_improve else 0

        try:
            result = await asyncio.to_thread(
                self.s.uploader.create_listing, product, notify_filled
            )
        except Exception as exc:  # noqa: BLE001
            product.stage = Stage.FAILED
            product.last_error = str(exc)
            self.s.store.save()
            await self.send(ctx, f"⚠️ Upload error: {md(exc)}")
            return

        published = bool(result.get("published"))
        if published:
            product.stage = Stage.ONLINE
            product.listing_url = str(result.get("url", ""))
            self._move_folder(product, self.s.config.path("paths", "done"))
            self.s.store.save()
            link = product.listing_url or "(check your Vinted profile)"
            await self.send(ctx, f"✅ <b>Online!</b> Your item is live:\n{md(link)}")
        else:
            product.stage = Stage.AWAITING_APPROVAL  # let them retry
            self.s.store.save()
            await self.send(
                ctx,
                f"ℹ️ {md(result.get('message','Not published yet.'))}\n"
                f"Tap ✅ Approve to try again when ready.",
            )

        if self.s.self_improve:
            log_tail = self._read_log_tail(log_start)
            await self._run_self_improve(ctx, product, result, log_tail, published)

    # -- self-improvement mode ---------------------------------------------
    def _log_path(self) -> Path | None:
        raw = self.s.config.get("logging", "file")
        if not raw:
            return None
        try:
            return self.s.config.path("logging", "file")
        except Exception:  # noqa: BLE001
            return None

    def _log_offset(self) -> int:
        path = self._log_path()
        try:
            return path.stat().st_size if path and path.exists() else 0
        except Exception:  # noqa: BLE001
            return 0

    def _read_log_tail(self, start: int, max_chars: int = 20000) -> str:
        """Return the run-log text written since `start` (this item's slice).

        Rotation-safe: RotatingFileHandler renames the file, so the live file can
        shrink mid-upload — in that case we fall back to the last ~400 lines.
        Best-effort: any failure yields "" (the analysis still runs on the trace).
        """
        path = self._log_path()
        if path is None:
            return ""
        try:
            if not path.exists():
                return ""
            size = path.stat().st_size
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                if size >= start:
                    fh.seek(start)
                    text = fh.read()
                else:  # rotated away — take the tail of whatever is current
                    text = "".join(fh.readlines()[-400:])
            return text[-max_chars:]
        except Exception:  # noqa: BLE001
            return ""

    async def _run_self_improve(
        self, ctx: ContextTypes.DEFAULT_TYPE, product: Product,
        result: dict, log_tail: str, published: bool,
    ) -> None:
        """Analyze one finished listing, write a report + learnings, and ALWAYS ask
        the operator for feedback (improve mode collects ground truth on every item —
        the category you fixed by hand is the signal logs/trace can't capture).
        Wrapped whole: a failure here must NEVER break the run (matches the
        uploader's contract)."""
        try:
            summary = result.get("summary", {}) or {}
            trace = result.get("trace", []) or []
            analysis = await asyncio.to_thread(
                self.s.ai.analyze_listing, summary, trace, log_tail, published
            )
            report_path = self._write_report(product, result, analysis, log_tail, published)
            self._append_learnings(analysis.get("learnings", []))

            issues = analysis.get("issues", [])
            note = "🔎 Self-improve: analisi salvata"
            if issues:
                note += f" — {len(issues)} problema/i rilevato/i"
            await self.send(ctx, f"{note}.")

            # Always prompt: use the AI's targeted question if it has one, else a
            # generic confirm/correct. We can only attach the answer if the report
            # was written; otherwise there's nowhere to record it.
            if report_path:
                question = analysis.get("feedback_question", "").strip() or (
                    "Era tutto corretto (categoria, taglia, brand, condizioni)?"
                )
                self._pending_improve[self.chat_id] = str(report_path)
                await self.send(
                    ctx,
                    f"🛠 <b>Feedback</b>: {md(question)}\n"
                    "Rispondi con le correzioni (o scrivi <i>ok</i> se era giusto). "
                    "Lo allego al report.",
                )
        except Exception as exc:  # noqa: BLE001 - self-improvement is best-effort
            log.warning("Self-improvement step failed: %s", exc)

    def _write_report(
        self, product: Product, result: dict, analysis: dict,
        log_tail: str, published: bool,
    ) -> Path | None:
        """Write the per-item markdown report. Returns its path (or None on error)."""
        try:
            report_dir = Path(
                self.s.config.get("improve", "report_dir", default="data/improvements")
            )
            if not report_dir.is_absolute():
                from .config import ROOT
                report_dir = ROOT / report_dir
            report_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = report_dir / f"{ts}_{product.id}.md"
            path.write_text(
                self._render_report(product, result, analysis, log_tail, published),
                encoding="utf-8",
            )
            log.info("Self-improvement report written: %s", path)
            return path
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not write improvement report: %s", exc)
            return None

    def _render_report(
        self, product: Product, result: dict, analysis: dict,
        log_tail: str, published: bool,
    ) -> str:
        summary = result.get("summary", {}) or {}
        trace = result.get("trace", []) or []
        cat = " › ".join(product.category_path) if product.category_path else "—"
        lines: list[str] = []
        lines.append(f"# Listing Improvement Report — {product.item_name} ({product.id})")
        lines.append("")
        lines.append(f"- **Date:** {datetime.now().isoformat(timespec='seconds')}")
        lines.append(f"- **Status:** {'PUBLISHED' if published else 'NOT PUBLISHED'}")
        lines.append(f"- **Listing URL:** {result.get('url') or '—'}")
        lines.append(f"- **Suggested category:** {cat}")
        lines.append(f"- **Category set by automation:** {summary.get('category_set', False)}")
        lines.append(f"- **Auto-filled:** {', '.join(summary.get('filled', [])) or '—'}")
        lines.append(f"- **Left manual:** {', '.join(summary.get('manual', [])) or '—'}")
        if summary.get("notes"):
            lines.append(f"- **Notes:** {'; '.join(summary.get('notes', []))}")
        lines.append(f"- **Title:** {product.title}")
        lines.append(f"- **Condition:** {product.condition}")
        lines.append(f"- **Price:** {product.suggested_price}")
        lines.append("")
        lines.append("## AI Verdict")
        lines.append(analysis.get("summary", "(none)"))
        lines.append("")
        lines.append("## Issues")
        issues = analysis.get("issues", [])
        if not issues:
            lines.append("_No issues reported._")
        for it in issues:
            lines.append(f"### {it.get('field', '?')} — {it.get('severity', '?')}")
            lines.append(f"- **What happened:** {it.get('what_happened', '')}")
            lines.append(f"- **Likely cause:** {it.get('likely_cause', '')}")
            lines.append(f"- **Suggested fix:** {it.get('suggested_fix', '')}")
            lines.append("")
        lines.append("## Decision Trace (evidence)")
        lines.append("```json")
        lines.append(json.dumps(trace, ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")
        lines.append("## Listing Inputs")
        lines.append(f"- **item_name:** {product.item_name}")
        lines.append(f"- **brand:** {product.brand}")
        lines.append(f"- **category_path:** {product.category_path}")
        lines.append(f"- **attributes:** {json.dumps(product.attributes, ensure_ascii=False)}")
        answers = {q.key: q.answer for q in product.questions if q.answer}
        lines.append(f"- **seller answers:** {json.dumps(answers, ensure_ascii=False)}")
        lines.append(f"- **description:** {product.description}")
        lines.append("")
        lines.append("## Log Tail")
        lines.append("```")
        lines.append(log_tail or "(empty)")
        lines.append("```")
        lines.append("")
        lines.append("## Learnings Emitted")
        learnings = analysis.get("learnings", [])
        if not learnings:
            lines.append("_None._")
        for ln in learnings:
            lines.append(f"- {ln}")
        lines.append("")
        return "\n".join(lines)

    def _learnings_file(self) -> Path:
        raw = self.s.config.get("improve", "learnings_file", default="data/learnings.md")
        path = Path(raw)
        if not path.is_absolute():
            from .config import ROOT
            path = ROOT / path
        return path

    def _append_learnings(self, learnings: list[str]) -> None:
        """Append new, non-duplicate learning bullets to the learnings file."""
        bullets = [str(x).strip() for x in (learnings or []) if str(x).strip()]
        if not bullets:
            return
        try:
            path = self._learnings_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            existing = ""
            if path.exists():
                existing = path.read_text(encoding="utf-8")
            existing_lines = {ln.strip().lstrip("- ").strip() for ln in existing.splitlines()}
            new = [b for b in bullets if b not in existing_lines]
            if not new:
                return
            with open(path, "a", encoding="utf-8") as fh:
                if existing and not existing.endswith("\n"):
                    fh.write("\n")
                for b in new:
                    fh.write(f"- {b}\n")
            log.info("Appended %d learning(s) to %s", len(new), path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not append learnings: %s", exc)

    async def on_improve_feedback(
        self, ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str
    ) -> None:
        """Augment the most recent report with the operator's free-text feedback
        (non-blocking: the report already exists). Clears the pending state."""
        report_path = self._pending_improve.pop(chat_id, None)
        try:
            if report_path:
                with open(report_path, "a", encoding="utf-8") as fh:
                    fh.write(f"\n## Operator Feedback\n{text}\n")
            if text.strip().lower() not in {"ok", "okay", "va bene", "tutto ok"}:
                self._append_learnings([f"(operator) {text.strip()[:160]}"])
            await self.send(ctx, "🙏 Grazie, annotato nel report.")
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not record operator feedback: %s", exc)
            await self.send(ctx, "🙏 Grazie (non sono riuscito a salvarlo nel report).")

    async def on_reject(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product) -> None:
        product.stage = Stage.REJECTED
        self._move_folder(product, self.s.config.path("paths", "failed"))
        self.s.store.save()
        await self.send(ctx, "🗑 Rejected. I'll move on to the next batch.")

    async def set_price(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product, value: float) -> None:
        product.suggested_price = value
        self.s.store.save()
        await self.send(ctx, f"Price set to {self.s.config.currency_symbol}{value:.0f}.")
        await self._send_approval(ctx, product)

    async def rewrite(self, ctx: ContextTypes.DEFAULT_TYPE, product: Product) -> None:
        """Regenerate title/description from the same answers."""
        await self.run_pricing(ctx, product)

    async def apply_instructions(
        self, ctx: ContextTypes.DEFAULT_TYPE, product: Product, instructions: str
    ) -> None:
        """Revise the listing per the seller's free-text instructions."""
        await self.send(ctx, "🪄 Applying your changes…")
        try:
            revised = await asyncio.to_thread(
                self.s.ai.revise_listing,
                product.title,
                product.description,
                product.condition,
                instructions,
            )
        except Exception as exc:  # noqa: BLE001
            await self.send(ctx, f"⚠️ Could not apply the changes: {md(exc)}")
            await self._send_approval(ctx, product)
            return
        product.title = revised.get("title", product.title)
        product.description = revised.get("description", product.description)
        product.condition = revised.get("condition", product.condition)
        self.s.store.save()
        await self._send_approval(ctx, product)
