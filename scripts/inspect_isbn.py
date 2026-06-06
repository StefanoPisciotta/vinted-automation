"""One-off diagnostic: open the new-item form, auto-select a BOOK category, then
dump every <input>/<textarea> so we can read the real ISBN field selector.

Unlike `run.py inspect-form` this needs no manual ENTER — it drives the category
itself via the uploader's own _fill_category, then dumps the live DOM.

    python scripts/inspect_isbn.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playwright.sync_api import sync_playwright

from vinted_auto.ai_engine import AIEngine, resolve_claude_cli
from vinted_auto.config import load_config
from vinted_auto.models import Product
from vinted_auto.vinted_uploader import VintedUploader

_DUMP_JS = r"""() => {
  const out = [];
  document.querySelectorAll('input, textarea').forEach((e, i) => {
    const r = e.getBoundingClientRect();
    out.push({
      i,
      tag: e.tagName.toLowerCase(),
      type: e.getAttribute('type') || '',
      testid: e.getAttribute('data-testid') || '',
      name: e.getAttribute('name') || '',
      id: e.id || '',
      placeholder: e.getAttribute('placeholder') || '',
      aria: e.getAttribute('aria-label') || '',
      visible: !!(r.width && r.height),
    });
  });
  return out;
}"""


def main() -> int:
    config = load_config()
    cli = resolve_claude_cli(config.get("ai", "claude_cli_path", default=""))
    ai = AIEngine(cli_path=cli, timeout=120, language=config.language)
    up = VintedUploader(
        domain=config.domain,
        session_dir=config.path("uploader", "session_dir"),
        headless=False,
        publish_wait=0,
        autofill_category=True,
        ai=ai,
    )

    product = Product(
        folder="(diagnostic)",
        item_name="The Four. I padroni - Scott Galloway",
        category_path=["Libri", "Saggistica", "Economia e business"],
        attributes={"material": "carta", "color": "multicolore"},
    )

    out_dir = config.path("paths", "incoming").parent / "diagnostics"
    out_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        ctx = up._launch(pw, headless=False, height=1000)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(up.new_item_url, wait_until="domcontentloaded")
            up._dismiss_cookies(page)
            if "login" in page.url:
                print("Not logged in. Run: python run.py vinted-login")
                return 1

            print("Selecting a book category automatically...")
            ok = up._fill_category(page, product)
            print(f"_fill_category -> {ok}; url={page.url}")
            page.wait_for_timeout(1500)

            fields = page.evaluate(_DUMP_JS)
            (out_dir / "isbn_fields.json").write_text(
                json.dumps(fields, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (out_dir / "isbn_page.html").write_text(page.content(), encoding="utf-8")

            print(f"\nCaptured {len(fields)} input/textarea fields:")
            for f in fields:
                blob = " ".join(
                    str(f[k]) for k in ("testid", "name", "id", "placeholder", "aria")
                ).lower()
                mark = " <== ISBN?" if "isbn" in blob or "978" in blob else ""
                print(
                    f"  [{f['i']:>2}] {f['tag']}/{f['type']:<8} "
                    f"testid={f['testid']!r} name={f['name']!r} id={f['id']!r} "
                    f"ph={f['placeholder']!r} aria={f['aria']!r} vis={f['visible']}{mark}"
                )
            print(f"\nSaved to {out_dir}/isbn_fields.json and isbn_page.html")
        finally:
            ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
