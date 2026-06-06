"""Entry point for the Vinted automation.

Usage:
  python run.py                 # start the bot + folder watcher (normal run)
  python run.py improve         # like 'run', but reviews each published item and
                                #   writes a self-improvement report (data/improvements)
  python run.py check           # verify setup (config, Claude login, Playwright)
  python run.py vinted-login    # open a browser to log in to Vinted once
  python run.py recognize DIR   # test image recognition on a folder of photos
  python run.py inspect-form    # dump the live new-item form structure (dev tool)
  python run.py crawl-categories # crawl categories -> data/catalog_attributes.json
                                #   (resumable: re-run to continue; 'fresh' to restart)
"""

from __future__ import annotations

import sys
from pathlib import Path

from vinted_auto.config import load_config
from vinted_auto.logging_setup import setup_logging


def _setup_logging(config):
    setup_logging(
        level=config.get("logging", "level", default="INFO"),
        log_file=config.path("logging", "file") if config.get("logging", "file") else None,
    )


def cmd_run(self_improve: bool = False) -> int:
    config = load_config()
    _setup_logging(config)
    from vinted_auto.bot import build_application

    app = build_application(config, self_improve=self_improve)
    if self_improve:
        print("Starting bot in SELF-IMPROVEMENT mode… press Ctrl+C to stop.")
    else:
        print("Starting bot… press Ctrl+C to stop.")
    app.run_polling(allowed_updates=None)
    return 0


def cmd_check() -> int:
    config = load_config()
    _setup_logging(config)
    ok = True

    # Claude CLI
    from vinted_auto.ai_engine import AIError, AIEngine, resolve_claude_cli

    try:
        cli = resolve_claude_cli(config.get("ai", "claude_cli_path", default=""))
        print(f"[ok] Claude CLI found: {cli}")
        engine = AIEngine(cli, timeout=60, language=config.language)
        out = engine._run("Reply with exactly: PONG")
        if "PONG" in out:
            print("[ok] Claude CLI responds and is logged in.")
        else:
            print(f"[warn] Claude CLI replied unexpectedly: {out[:120]}")
    except AIError as exc:
        ok = False
        print(f"[FAIL] Claude CLI: {exc}")

    # Telegram config
    print(f"[ok] Telegram token set, {len(config.allowed_user_ids)} allowed user(s).")

    # Playwright
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, channel="chrome")
            browser.close()
        print("[ok] Playwright + Chrome available.")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"[FAIL] Playwright/Chrome: {exc}")
        print("       Run: python -m playwright install chrome")

    print("\nSetup looks", "GOOD ✅" if ok else "INCOMPLETE ❌")
    return 0 if ok else 1


def cmd_vinted_login() -> int:
    config = load_config()
    _setup_logging(config)
    from vinted_auto.vinted_uploader import VintedUploader

    up = VintedUploader(
        domain=config.domain,
        session_dir=config.path("uploader", "session_dir"),
        headless=False,
        publish_wait=0,
    )
    up.open_login()
    print("Vinted session saved.")
    return 0


def cmd_inspect_form() -> int:
    """Open the logged-in new-item form and dump its live DOM structure so the
    category/attribute fill logic can be written from ground truth."""
    config = load_config()
    _setup_logging(config)
    from vinted_auto.vinted_uploader import VintedUploader

    up = VintedUploader(
        domain=config.domain,
        session_dir=config.path("uploader", "session_dir"),
        headless=False,
        publish_wait=0,
    )
    up.capture_form_diagnostics()
    return 0


def cmd_crawl_categories(fresh: bool = False) -> int:
    """Explore Vinted's category tree and accumulate the generated attribute catalog
    the uploader uses to fill per-category fields (data/catalog_attributes.json).

    Resumable: re-running CONTINUES from where the last session stopped (results
    merge, the unexplored frontier is persisted). Run it a few times until it
    reports stopped=complete. Pass `fresh` to ignore prior progress and start over."""
    config = load_config()
    _setup_logging(config)
    from vinted_auto.config import ROOT
    from vinted_auto.vinted_uploader import VintedUploader

    out = config.get("crawl", "output", default="data/catalog_attributes.json")
    out_path = Path(out) if Path(out).is_absolute() else (ROOT / out)
    up = VintedUploader(
        domain=config.domain,
        session_dir=config.path("uploader", "session_dir"),
        headless=False,  # visible so the saved login / DataDome clearance applies
        publish_wait=0,
    )
    result = up.crawl_categories(
        out_path,
        saturation_k=config.get("crawl", "saturation_k", default=5),
        max_categories=config.get("crawl", "max_categories", default=200),
        max_minutes=config.get("crawl", "max_minutes", default=20),
        pace_seconds=config.get("crawl", "pace_seconds", default=1.5),
        fresh=fresh,
    )
    st = result.get("stats", {})
    stopped = st.get("stopped_reason", "?")
    print(
        f"Catalog written to {out_path}\n"
        f"  families: {len(result.get('families', {}))}  "
        f"leaves(total): {st.get('visited_total', 0)}  "
        f"stopped: {stopped}"
    )
    if stopped == "complete":
        print("  ✅ Whole category tree crawled.")
    else:
        print("  ↻ Not finished — run `python run.py crawl-categories` again to continue.")
    return 0


def cmd_recognize(folder: str) -> int:
    config = load_config()
    _setup_logging(config)
    from vinted_auto.ai_engine import AIEngine, resolve_claude_cli

    exts = {e.lower() for e in config.get("watcher", "image_extensions", default=[".jpg", ".png"])}
    images = [
        str(p.resolve())
        for p in sorted(Path(folder).iterdir())
        if p.is_file() and p.suffix.lower() in exts
    ]
    if not images:
        print(f"No images found in {folder}")
        return 1
    engine = AIEngine(
        resolve_claude_cli(config.get("ai", "claude_cli_path", default="")),
        timeout=config.get("ai", "timeout_seconds", default=240),
        language=config.language,
    )
    import json

    result = engine.recognize(images)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _force_utf8_console() -> None:
    # Windows consoles default to cp1252, which can't encode emoji used in
    # status output and logs. Reconfigure stdout/stderr to UTF-8.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    _force_utf8_console()
    args = sys.argv[1:]
    if not args or args[0] == "run":
        return cmd_run()
    cmd = args[0]
    if cmd == "improve":
        return cmd_run(self_improve=True)
    if cmd == "check":
        return cmd_check()
    if cmd == "vinted-login":
        return cmd_vinted_login()
    if cmd == "inspect-form":
        return cmd_inspect_form()
    if cmd == "crawl-categories":
        return cmd_crawl_categories(fresh=(len(args) > 1 and args[1] == "fresh"))
    if cmd == "recognize":
        if len(args) < 2:
            print("Usage: python run.py recognize <folder>")
            return 1
        return cmd_recognize(args[1])
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
