# Vinted Automation

Drop a batch of product photos → an AI identifies the item, asks you a few
questions over **Telegram**, researches comparable **Vinted** prices, writes the
title + description, and (after your approval) opens Vinted with everything
pre-filled so you just press **Publish**.

```
photos (Telegram or data/incoming/<product>/)  ──►  AI recognition (your Claude Pro)
        ──►  Telegram Q&A          ──►  price research + listing draft
        ──►  you approve           ──►  browser pre-filled  ──►  you Publish
        ──►  "✅ Online!"
```

Runs on **Windows, Linux, and macOS**. The only platform-specific part is how
you launch it (PowerShell vs. a shell), covered below.

---

## How it works (and what's fragile)

- **Solid:** folder/Telegram intake, AI recognition & description (uses your
  Claude Code subscription via the bundled CLI — no API key), the Telegram
  conversation, and price research.
- **Fragile by nature:** the Vinted upload. Vinted has **no public API** and
  uses bot-protection, so the app drives a **visible browser** with your saved
  login, pre-fills the form, and leaves the final **Publish** click to you. If
  Vinted changes their page and a field doesn't auto-fill, just complete it by
  hand — the photos and text are the time-savers.

This human-in-the-loop design is deliberate. It is also why the app is **not
shipped as a Docker container** — it needs a real, visible browser you interact
with and the desktop Claude CLI logged into your account, neither of which fits
a headless container cleanly. The code is plain cross-platform Python instead;
see [Why no Docker?](#why-no-docker) at the bottom.

---

## Requirements

- **Python 3.10+**
- **Google Chrome** (installed automatically for Playwright in setup)
- The **Claude desktop app** (or the Claude Code CLI on your `PATH`), logged in
  to a **Claude Pro/Max** account — this is the AI, no API key needed
- A **Telegram** account

---

## One-time setup

### Windows (PowerShell)

```powershell
# 1. Python environment
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
python -m playwright install chrome
```

The Claude CLI ships with the desktop app (a Store/MSIX package, so its CLI
lives under `Packages\…`). The app **auto-detects** it; you only need to make
sure it's logged in:

```powershell
$claude = (Get-ChildItem "$env:LOCALAPPDATA\Packages\Claude_*\LocalCache\Roaming\Claude\claude-code\*\claude.exe" | Sort-Object FullName | Select-Object -Last 1).FullName
& $claude /login   # sign in with your Pro/Max account
```

### Linux / macOS

```bash
make setup          # creates .venv, installs the package + Chrome
# then make sure the Claude CLI is installed and logged in:
claude /login
```

`make setup` is just a shortcut for the same steps as Windows. The app finds the
`claude` binary on your `PATH`. If yours lives somewhere unusual, set
`ai.claude_cli_path` in `config.yaml`.

### Both platforms — finish configuring

1. **Create the Telegram bot.** In Telegram, open **@BotFather** → `/newbot`,
   follow the prompts, copy the **token**. Open **@userinfobot** and copy your
   numeric **user id**.
2. **Fill in secrets.** Copy `.env.example` to `.env` and set
   `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS` (the bot only talks to
   those ids).

   ```bash
   cp .env.example .env      # Windows: Copy-Item .env.example .env
   ```
3. **Log in to Vinted** (saves a persistent browser session):

   ```bash
   python run.py vinted-login    # Linux/macOS: make login
   ```

   A browser opens — log in, then press **ENTER** in the terminal.
4. **Verify everything:**

   ```bash
   python run.py check           # Linux/macOS: make check
   ```

   You want all `[ok]` lines.

---

## Daily use

```bash
python run.py        # Windows: same, after activating .venv  |  Linux/macOS: make run
```

Then in Telegram send `/start` to your bot.

**To list an item: send the bot all the photos of that one item** (as an album
or several photos), then pause. After a few seconds
(`telegram.batch_debounce_seconds`) the bot bundles them as one product and
messages you. Answer its questions, approve the draft, press Publish in the
browser. Send the next item's photos whenever — they queue automatically.

> Tip: add a **caption** to your photos (e.g. "Nike, taglia M") and the AI uses
> it as a hint.

Downloaded photos live under `data/incoming/tg_<timestamp>/` and move to
`data/done/` (published) or `data/failed/` (rejected).

### Prefer dropping folders instead?

Set `input.mode: folder` and `watcher.enabled: true` in `config.yaml`, then drop
one subfolder of photos per product into `data/incoming/`. Both inputs can run
at once.

### Commands

In Telegram: `/status` (what it's working on), `/skip` (abandon current item),
`/help`.

In the terminal:

| Command | What it does |
| --- | --- |
| `python run.py` | Start the bot (+ watcher) |
| `python run.py check` | Health check |
| `python run.py vinted-login` | Re-save the Vinted session if it expires |
| `python run.py recognize <folder>` | Test AI recognition on a folder of photos |
| `python run.py improve` | Run + write a self-improvement report per published item |
| `python run.py inspect-form` | Dev tool: dump the live new-item form DOM |
| `python run.py crawl-categories` | Build the category attribute catalog (resumable) |

---

## Project structure

```
run.py                  Entry point / CLI (run, check, vinted-login, recognize, …)
config.yaml             All non-secret settings (market, paths, pricing, uploader)
.env                    Secrets only (Telegram token + allowed user ids)  ← not committed
pyproject.toml          Packaging + dependencies (pip install -e .)
Makefile                Linux/macOS convenience targets (setup/run/check/…)
vinted_auto/
  bot.py                Telegram app wiring + job queue
  pipeline.py           The state machine (DETECTED → … → ONLINE) — read this first
  ai_engine.py          Drives the bundled Claude CLI (recognition, listing, Q&A)
  pricing.py            Best-effort comparable-price research
  vinted_uploader.py    Playwright browser automation (pre-fill, you Publish)
  watcher.py            Optional folder-drop intake
  models.py / state.py  Product model + atomic JSON persistence
data/                   Runtime photos, logs, state  ← gitignored
sessions/               Saved Vinted browser profile  ← gitignored
```

---

## Configuration

Edit `config.yaml` — marketplace domain & language, intake mode, poll/debounce
intervals, image cap, pricing sample size & undercut factor, uploader behavior.
Secrets stay in `.env`.

> **Switching marketplace** is more than `market.domain`: the uploader's
> selectors, cookie-banner text, and price formatting are tuned for Italian
> `vinted.it`. Expect to adjust `vinted_auto/vinted_uploader.py`.

---

## Troubleshooting

- **`check` fails on Claude CLI** — make sure the Claude desktop app (or
  `claude` CLI) is installed and logged in (`claude /login`). Set
  `ai.claude_cli_path` in `config.yaml` if it isn't auto-found.
- **`check` fails on Playwright/Chrome** — run `python -m playwright install chrome`.
- **A Vinted field didn't auto-fill** — expected when Vinted changes their page.
  Fill it by hand; to repair the selectors, run `python run.py inspect-form`,
  read the dumped DOM under `data/diagnostics/`, and update `_ATTR_FIELDS` in
  `vinted_auto/vinted_uploader.py`.
- **Vinted session expired** — re-run `python run.py vinted-login`.

---

## Notes & limits

- One product is processed end-to-end at a time; extra batches queue
  automatically.
- Automating Vinted may conflict with Vinted's Terms of Service. The semi-auto
  "you press Publish" design keeps a human in the loop — use responsibly.

## Why no Docker?

A container is great for headless services, but this app is intentionally
interactive: you watch a real browser and click **Publish**, and the AI runs
through the Claude *desktop* CLI signed into your subscription. Putting that in a
container would mean a headless browser behind a VNC viewer plus switching the AI
to a paid API key — more moving parts and a higher bot-detection risk, not less.
Plain cross-platform Python (`pip install -e .`) keeps deployment simple on
Windows, Linux, and macOS alike. If you ever want a headless/API-key variant for
a server, that's a separate build worth doing on purpose.

## License

[MIT](LICENSE)
