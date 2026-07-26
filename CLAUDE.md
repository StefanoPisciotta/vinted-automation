# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A cross-platform (Windows/Linux/macOS) Python app that turns a batch of product photos into a (semi-)published Vinted listing. The seller sends photos to a Telegram bot; the app recognizes the item with AI, asks a few clarifying questions, researches comparable prices, drafts a title/description/price, and — after the seller approves — opens a visible browser with the Vinted listing form pre-filled so the seller manually clicks **Publish**.

## Commands

All commands run from the project root with the venv active (`.\.venv\Scripts\Activate.ps1` on Windows, `source .venv/bin/activate` elsewhere). Linux/macOS also has `make run|check|login|recognize` shortcuts.

```powershell
python run.py                              # start the Telegram bot + folder watcher (normal run)
python run.py improve                      # same, plus a per-item AI review -> data/improvements/ + data/learnings.md
python run.py check                        # health check: Claude CLI login, Telegram config, Playwright/Chrome
python run.py vinted-login                 # open a browser to log in to Vinted once (persists session)
python run.py recognize data\incoming\foo  # test AI recognition on one folder, prints JSON
python run.py inspect-form                 # dev tool: dump the live new-item form DOM (see below)
python run.py crawl-categories [fresh]     # build the category attribute catalog (resumable; `fresh` restarts)
```

Setup (one-time): `pip install -e .` then `python -m playwright install chrome`. `pyproject.toml` is the single source of truth for dependencies — there is no `requirements.txt`. Installing also provides a `vinted-auto` console script equivalent to `python run.py`. There is **no test suite, linter, or build step** — `python run.py check` is the closest thing to a smoke test, and `recognize` is how you exercise the AI path in isolation.

## Configuration & secrets

- `config.yaml` — all non-secret tunables (marketplace domain, language, debounce/poll intervals, image cap, pricing sample size/undercut, uploader behavior). Loaded via `Config.get(*keys, default=...)` and `Config.path(*keys)` (the latter resolves relative paths against the project root).
- `.env` — secrets only: `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS` (comma-separated). The bot **only** responds to those user ids; the first id is treated as *the* operator chat (`Pipeline.chat_id`).
- Changing the marketplace means more than `market.domain`: the uploader's selectors, cookie-banner text, and price formatting (Italian decimal comma) are Italian/`vinted.it`-specific.

## Architecture

The app is a single-process `python-telegram-bot` v21 application. Its asyncio event loop owns all state; **every blocking call (Claude CLI subprocess, HTTP, Playwright) is offloaded with `asyncio.to_thread`** so the bot stays responsive. There is no locking because mutation only happens back on the loop.

Wiring lives in [vinted_auto/bot.py](vinted_auto/bot.py): `build_services()` constructs a `Services` dataclass (config, store, ai, pricing, uploader, watcher) held in `app.bot_data`, and `build_application()` registers handlers + a repeating `JobQueue` tick (`_poll_job` → `Pipeline.poll_and_advance`).

### The pipeline is a state machine

A `Product` ([vinted_auto/models.py](vinted_auto/models.py)) moves through `Stage`:

```
DETECTED → RECOGNIZING → ASKING → PRICING → AWAITING_APPROVAL → UPLOADING → ONLINE
                                                                          ↘ REJECTED / FAILED
```

[vinted_auto/pipeline.py](vinted_auto/pipeline.py) drives every transition and is the place to read first. Key invariants:

- **Only one product is worked end-to-end at a time.** `BUSY_STAGES` gates this; new photo batches that arrive while busy are queued as `DETECTED` and picked up by the next poll tick (oldest first). `Store.active_for_user()` resolves "the product currently in conversation" by a fixed stage priority.
- **Questions are asked all at once**, not one-by-one. The seller answers in a single free-text message, and `AIEngine.map_answers` maps that free text back onto question keys.
- The **AI sets the final price**, not the pricing module. `PricingClient` only returns an observed market band + raw comparables; `AIEngine.build_listing` judges which comparables are relevant and picks a sellable price.
- State is persisted to `data/state.json` after **every** transition via `Store.save()` ([vinted_auto/state.py](vinted_auto/state.py), atomic tmp-then-replace). On startup `_recover_stale()` rewinds products left mid-flight by a crash (`UPLOADING`→`AWAITING_APPROVAL`, `RECOGNIZING`/`PRICING`→`DETECTED`).

### Two input paths feed the same pipeline

1. **Telegram (default, `input.mode: telegram`)** — photos arrive as a burst; `on_photo` buffers them per chat and a debounced `JobQueue` job (`telegram.batch_debounce_seconds`) flushes the whole burst as one product via `Pipeline.ingest_batch`. Photos sent *while a product is active* attach to that product instead of starting a new one.
2. **Folder watcher (opt-in, `watcher.enabled: true`)** — `FolderWatcher.scan` ([vinted_auto/watcher.py](vinted_auto/watcher.py)) treats one subfolder of `data/incoming/` as one product, considering it ready only once its file signature is stable for `stable_seconds`.

Photos live in `data/incoming/`; on terminal state the product's folder is moved to `data/done/` (published) or `data/failed/` (rejected).

### AI engine — Claude CLI, not the API

[vinted_auto/ai_engine.py](vinted_auto/ai_engine.py) shells out to the **bundled Claude Code CLI** (`claude -p "<prompt>" --output-format json`) using the user's Pro/Max subscription — there is **no API key**. `resolve_claude_cli()` auto-discovers `claude.exe`, including under the MSIX/Store package path (`%LOCALAPPDATA%\Packages\Claude_*\...`). Prompts reference local image files by absolute path; Claude reads them with its own file tools. All high-level methods (`recognize`, `build_listing`, `revise_listing`, `map_answers`, `choose_category_result`, `choose_attribute_option`) ask for one JSON object and parse it robustly via `_run_json`. Prompt language is driven by `market.language`. `recognize` is deliberately *attribute-aware*: it also asks the seller for structured attributes Vinted will require but the photos don't show (size, platform, material), so the uploader can fill those dropdowns later.

### Vinted uploader — fragile by design

[vinted_auto/vinted_uploader.py](vinted_auto/vinted_uploader.py) is the most brittle component and is intentionally **semi-automatic**: Vinted has no public API and uses DataDome bot-protection, so the app drives a **visible** Chrome via Playwright's *sync* API (called through `asyncio.to_thread`) with a persistent logged-in profile in `sessions/vinted/`. It pre-fills photos, title, description, price, category, and the per-category attribute dropdowns, then waits for the **human** to click Publish (`_wait_for_publish` polls the URL until it leaves `/items/new`).

When touching this file:
- Every DOM action goes through the `_try` / `_robust_click` best-effort helpers — **failures are logged and swallowed**, never raised, because the human finishes the form by hand. Preserve that contract; don't make selector failures fatal.
- Selectors are centralized with multiple fallbacks per field. They are locale/version-specific and **will** drift as Vinted changes their page — this is expected maintenance, not a bug.
- Category autofill (`uploader.autofill_category`) is deliberately click-only inside the form's catalog dropdown (`data-testid='catalog-select-dropdown-*'`); it never touches the header catalog menu (which navigates away and broke the form previously) and bails to manual on any mismatch.
- Stealth launch args hide the automation signals; keep them when modifying `_launch`.

#### Dynamic attribute fields (Brand / Taglia / Condizioni / Colori / Materiale)

Choosing a category makes Vinted spawn extra attribute dropdowns that **vary per category** (a parka shows size+material; a phone doesn't). `_fill_dynamic_attributes` fills only the fields actually present, so it adapts to any category with no code change. Each family's selectors live in the `_ATTR_FIELDS` table; the panel container is the input testid with `-input`→`-content`. The generic `_READ_OPTIONS_JS` reads the live option labels (from each option's `--title` child), the AI picks one via `choose_attribute_option` (or `""` = leave manual), and `_robust_click` selects it. The whole step is best-effort: unfilled fields are returned as `manual_fields` and reported to the operator over Telegram via the `on_filled` callback **before** the publish wait (the worker thread schedules the message onto the bot loop with `run_coroutine_threadsafe`). Key gotcha: these dropdowns **don't close on Escape and the open panel intercepts clicks**, so `_close_any_popup` dismisses them by clicking the empty left gutter (`x=20`).

These selectors were not guessed — they were captured from the live form with **`python run.py inspect-form`** (`capture_form_diagnostics`): it opens the logged-in form, you pick a category by hand, and it dumps the full open-state DOM (per-field HTML + screenshot + structured option lists) to `data/diagnostics/<timestamp>/`. **When Vinted changes the form and a field stops filling, re-run `inspect-form`, read the new `open_*.html`, and update `_ATTR_FIELDS` — do not iterate blind selector guesses.** The capture tool whitelists only product-form fields (`_is_attr_field`), never the header search.

### Pricing — best-effort, degrades to None

[vinted_auto/pricing.py](vinted_auto/pricing.py) calls Vinted's unauthenticated internal `/api/v2/catalog/items` (seeding anonymous cookies from the homepage first). Any failure — including DataDome blocks — returns `None`, and the pipeline proceeds with the AI estimating from the seller's stated paid price instead. Don't make pricing failures fatal.

## Conventions

- **Telegram messages use `ParseMode.HTML`, never Markdown** — always wrap dynamic text in `md()` (`html.escape`) from `pipeline.py`. A stray `_`/`*` in Markdown would crash the message.
- Operator-facing bot strings are in **Italian** (the configured market language); internal logs/comments are in English.
- Windows console is forced to UTF-8 in `run.py` (`_force_utf8_console`) so emoji in logs/output don't crash on cp1252.
