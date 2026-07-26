# Vinted Automation

**Photos in Telegram → an AI-drafted, price-researched Vinted listing, pre-filled in your browser. You press Publish.**

A single-process Python/asyncio app that turns a batch of product photos into a
ready-to-publish second-hand listing: it recognises the item, asks the seller a
short batch of clarifying questions over Telegram, researches comparable prices
on Vinted, writes the title, description and price, and — once you approve —
drives a visible Chrome session that fills the listing form, including the
dropdowns that only exist for that particular category.

The final **Publish** click is always a human's. That is a design decision, not a
missing feature — see [The problem, and the design decision](#the-problem-and-the-design-decision).

`Python 3.10+` · `asyncio` · `python-telegram-bot 21` · `Playwright` · `Claude Code CLI` · Windows / Linux / macOS

---

## The 60-second version

```
you ──photos──► Telegram bot
                     │
                     ▼
              AI recognition ────► "What size? Any flaws not in the photos?"
                     │                          │
                     │◄──── one free-text reply ┘
                     ▼
        comparable-price research on Vinted
                     │
                     ▼
     drafted title + description + price ──► you: ✅ Approva
                     │
                     ▼
        visible Chrome, form pre-filled ──► YOU press Publish
                     │
                     ▼
                 ✅ Online
```

**What's interesting about it, in one line each:**

- An explicit **state machine** persisted atomically at every transition, with
  crash recovery that rewinds anything left mid-flight.
- **Everything blocking runs off the event loop** (`asyncio.to_thread`) — a
  4-minute AI call or a 10-minute browser session never freezes the bot.
- The form filler **adapts to categories it has never seen**: it reads the live
  option labels out of the DOM and asks the model to choose.
- A **self-improvement loop**: after each published item an agent reviews the
  decision trace and writes lessons that are injected into future prompts.
- **Nothing fails hard.** Price research down? The model estimates. Selector
  drifted? The field is reported to the operator to finish by hand.

---

## Screenshots

> **🚧 TODO — placeholder section.** Drop the three PNGs into `docs/images/`
> using exactly these filenames, then delete this blockquote and uncomment the
> three image lines below. Recommended width ~900px. Blur or crop anything
> identifying: bot token, real usernames, your Vinted profile name.

| # | File to add | What to capture |
|---|---|---|
| 1 | `docs/images/telegram-qa.png` | The bot's recognition summary and the batched clarifying questions, plus your single free-text reply. |
| 2 | `docs/images/telegram-approval.png` | The listing-ready card: title, description, price, price reasoning, and the ✅ / ✏️ / 💡 / 🔁 / ❌ buttons. |
| 3 | `docs/images/vinted-form-filled.png` | The visible Chrome window on `/items/new` with photos, title, description, price, category and the per-category dropdowns already filled — before Publish. |

<!-- 1. Telegram: recognition + batched questions -->
<!-- ![Telegram Q&A](docs/images/telegram-qa.png) -->

<!-- 2. Telegram: the approval card -->
<!-- ![Approval card](docs/images/telegram-approval.png) -->

<!-- 3. The pre-filled Vinted form, waiting for a human Publish -->
<!-- ![Pre-filled Vinted listing form](docs/images/vinted-form-filled.png) -->

---

## The problem, and the design decision

Listing a second-hand item well is ten minutes of annoying work: identify it,
find what comparable items actually sell for, write a title and a description
that don't read like spam, then fight a web form with a dozen category-dependent
dropdowns. Multiply by a wardrobe.

The obvious build is "scrape Vinted, POST the listing". That build is wrong here:

- **Vinted has no public listing API.** Everything is the private endpoints the
  website calls.
- **The site is behind DataDome bot protection.** A headless, fully automated
  publisher is exactly the traffic shape it exists to stop.
- **Getting it wrong is expensive.** A mis-published listing with the wrong
  category or price is a real item, on a real account, seen by real buyers.

So the boundary was drawn deliberately: **automate everything up to the point of
irreversibility, and stop there.** The app opens a *visible* Chrome with your own
saved login, fills every field it confidently can, tells you over Telegram which
fields it could not fill, and hands you the keyboard. A human presses Publish.

That single decision explains most of the architecture below — why the browser is
visible, why every DOM action is best-effort instead of fatal, and why there is
[no Docker image](#why-no-docker).

---

## Architecture

One process, one asyncio event loop, one product in flight at a time.

```
┌─────────────────────────── single process ────────────────────────────┐
│                                                                       │
│   asyncio event loop (python-telegram-bot 21)                         │
│   ├── handlers: /start /help /status /skip /reset, photos, text       │
│   ├── JobQueue tick every `watcher.poll_interval_seconds`             │
│   │     └── Pipeline.poll_and_advance  → start next queued product    │
│   └── Pipeline: owns ALL state. No locks — nothing else mutates it.   │
│                                                                       │
│         │  asyncio.to_thread(...)          ▲  results come back       │
│         ▼                                  │  ON the loop             │
│   ┌────────────────── worker threads ─────────────────────────────┐   │
│   │  AIEngine    → subprocess: claude -p … --output-format json   │   │
│   │  Pricing     → httpx GET /api/v2/catalog/items                │   │
│   │  Uploader    → Playwright SYNC api, visible Chrome            │   │
│   └───────────────────────────────────────────────────────────────┘   │
│                                                                       │
│   Store → data/state.json  (atomic tmp-then-replace, every transition) │
└───────────────────────────────────────────────────────────────────────┘
```

Why threads rather than `asyncio.create_subprocess_exec` and an async browser
driver? Because the two hard dependencies are inherently blocking: the Claude
Code CLI is a subprocess that can run for minutes, and Playwright's *sync* API is
the one that behaves when a human is driving the same window. Pushing them to
`asyncio.to_thread` keeps the bot answering `/status` while a browser session is
open — and because the worker threads only *return* values, with mutation landing
back on the loop, there is no shared-state locking anywhere in the codebase. The
one place a thread talks back mid-flight — the uploader's "here's what I filled"
callback — goes through `asyncio.run_coroutine_threadsafe`.

### The pipeline is an explicit state machine

```mermaid
stateDiagram-v2
    [*] --> DETECTED: photos arrive (Telegram batch or dropped folder)
    DETECTED --> RECOGNIZING: queue is free
    RECOGNIZING --> ASKING: model returned clarifying questions
    RECOGNIZING --> PRICING: nothing to ask
    ASKING --> PRICING: seller answers everything in one message
    PRICING --> AWAITING_APPROVAL: comparables researched, listing drafted
    AWAITING_APPROVAL --> AWAITING_APPROVAL: edit price / add instructions / rewrite
    AWAITING_APPROVAL --> UPLOADING: approve
    UPLOADING --> ONLINE: human pressed Publish
    UPLOADING --> AWAITING_APPROVAL: publish wait timed out, retry
    AWAITING_APPROVAL --> REJECTED: reject
    RECOGNIZING --> FAILED: AI error
    PRICING --> FAILED: AI error
    ONLINE --> [*]
    REJECTED --> [*]
    FAILED --> [*]
```

On restart, `_recover_stale` rewinds anything caught mid-flight:
`UPLOADING` → `AWAITING_APPROVAL`, and `RECOGNIZING` / `PRICING` → `DETECTED`.

[`vinted_auto/pipeline.py`](vinted_auto/pipeline.py) owns every transition.
`BUSY_STAGES` is the gate that keeps exactly one product in flight while newer
photo batches sit in `DETECTED` and get picked up oldest-first by the next tick.

### Two intakes, one pipeline

Telegram is the default: photos arrive as a burst, `on_photo` buffers them per
chat, and a debounced job (`telegram.batch_debounce_seconds`) flushes the whole
burst as one product. An opt-in folder watcher treats one subfolder of
`data/incoming/` as one product, and only once its file signature has been stable
for `watcher.stable_seconds` — so a half-finished copy is never ingested. Both
can run at once and converge on the same `Pipeline.ingest_batch`.

---

## Engineering highlights

### Nothing blocks the event loop — and nothing needs a lock

[`pipeline.py`](vinted_auto/pipeline.py) · [`state.py`](vinted_auto/state.py)

Every slow dependency is offloaded with `asyncio.to_thread`: the Claude CLI
subprocess (up to `ai.timeout_seconds`, default 240s), the pricing HTTP call, and
the entire Playwright session — which stays open for as long as the human takes
to press Publish, up to `uploader.publish_wait_seconds` (default 10 minutes). The
loop stays free throughout, so `/status` and `/skip` still answer. Because the
workers are pure "take inputs, return a result" calls and every mutation lands
back on the loop, `Store` needs no locking at all.

### State survives a crash mid-upload

[`models.py`](vinted_auto/models.py) · [`state.py`](vinted_auto/state.py) · [`bot.py`](vinted_auto/bot.py)

Each product is a `Product` dataclass carrying a `Stage`. The store is written to
`data/state.json` at every transition via a tmp-file-then-`os.replace` swap, so a
hard kill halfway through a write cannot leave a truncated state file. On startup
`_recover_stale` rewinds anything caught mid-flight — `UPLOADING` back to
`AWAITING_APPROVAL` (the draft is fine, the browser is gone), `RECOGNIZING` and
`PRICING` back to `DETECTED` — reports what it recovered, and re-sends the
approval cards.

### The form filler adapts to categories it has never seen

[`vinted_uploader.py`](vinted_auto/vinted_uploader.py) — `_detect_attr_fields`, `_fill_dynamic_attributes`

Choosing a Vinted category makes the page spawn a different set of attribute
dropdowns: a parka gets Taglia and Materiale, a phone doesn't. Hardcoding a table
per category doesn't scale, and silently leaves fields blank for anything not on
the list.

Instead the uploader **detects** whatever dropdowns the chosen category rendered
(whitelisted by Vinted's stable `data-testid` families), opens each one, reads
the live option labels out of the DOM with a single generic JS reader, and asks
the model to pick one option *verbatim from that list* — or return `""` to leave
it for the human. Multi-select fields loop until the model stops choosing or a
cap is hit. A category the code has never encountered therefore just works, with
no code change. Whatever is left unfilled comes back as `manual_fields` and is
pushed to Telegram **before** the publish wait begins, so the operator reads
"✋ Da completare a mano: Taglia" while the browser is still on the form.

An optional catalog (built by `crawl-categories`) enriches this with known labels
and single-vs-multi hints, but it is purely additive: with no catalog file at
all, generic detection still fills everything it can.

### Selectors were captured, not guessed

`python run.py inspect-form` → `data/diagnostics/<timestamp>/`

Guessing selectors against a site you don't control is a loop of blind edits. So
there's a diagnostic mode instead: it opens the logged-in form, lets you pick a
category by hand, then dumps the full open-state DOM — page HTML, a screenshot,
the accessibility tree, a structured record of every visible field, and for each
attribute dropdown its *open* HTML plus the parsed option list. When Vinted
changes the form, the repair workflow is "re-run `inspect-form`, read the new
`open_*.html`, update the selector" — evidence-based, not trial and error.

`python run.py crawl-categories` is the same idea at scale: a resumable drill of
the category tree recording which attribute fields each leaf renders,
checkpointing both the catalog and its unexplored frontier to disk after every
leaf, so several short sessions accumulate into one complete catalog without
re-crawling. It paces itself and stops if it detects a DataDome challenge.

### A self-improvement loop that actually changes behaviour

`python run.py improve` · [`pipeline.py`](vinted_auto/pipeline.py) · [`ai_engine.py`](vinted_auto/ai_engine.py)

The uploader records a **decision trace** for every attempt: for each category
search and each attribute dropdown, exactly which options the model was shown,
which one it chose, and whether the click stuck. In `improve` mode, after each
item finishes, an agent reviews that trace plus the run's log slice and the
item's outcome, and emits a per-item markdown report — verdict, issues, likely
cause, suggested fix target — plus a list of terse, *generalisable* lessons. It
then always asks the operator one follow-up question over Telegram, because the
category you silently fixed by hand is exactly the signal the logs cannot
capture, and folds the reply in.

The lessons are appended, de-duplicated, to `data/learnings.md`. With
`improve.inject_learnings: true` (the default) the most recent ones are injected
into the category- and attribute-chooser prompts on **every** future run, not
just in improve mode. A correction made once becomes a constraint the chooser
carries forward.

### Graceful degradation is the default, everywhere

Price research ([`pricing.py`](vinted_auto/pricing.py)) returns `None` on *any*
failure — network, DataDome block, or simply too few comparables — and the
pipeline carries on with an empty comparables list, letting the model estimate
conservatively from the item type. Every DOM action in the uploader goes through
`_try` / `_robust_click`, which log and swallow rather than raise, with
scroll-into-view and force-click fallbacks; a failed field is a field the human
finishes, not a crashed run. Even the self-improvement step is wrapped whole, so
a bad analysis can never break a run that already succeeded. The only hard
failures in the app are "the AI call failed" and "you aren't logged into Vinted".

### Small things that took reading the page to learn

- Vinted's dropdowns **don't close on Escape**, and the open panel intercepts
  clicks — so they're dismissed by clicking the empty left gutter at `x=20`,
  outside both the form card and the photo dropzone.
- Category autofill is **click-only, inside the form's own catalog dropdown**.
  The header catalog menu looks equivalent, but its links navigate away and
  destroy the in-progress form; after any category click the code re-checks it is
  still on `/items/new` and bails to manual if not.
- The **ISBN field only mounts after a book category is selected**, so it's
  filled after the category step and no-ops elsewhere. If the ISBN isn't legible
  in the photos, one AI call — the only one granted web tools — looks it up by
  title and author, and is instructed to return empty rather than guess a wrong
  edition.
- The brand list offers a synthetic "use «X» as a custom brand" row when nothing
  matches. That row is filtered out so a misread name never creates a junk brand;
  the run falls back to "Annuncio senza brand" and flags the unmatched name to
  the operator.
- Publish detection treats *any* navigation away from `/items/new` as success —
  Vinted may land on the item page, your closet, or a promo step, and a narrower
  check misses real publishes.
- Photos are content-deduplicated at intake **and again** at upload, so an album
  sent twice doesn't become twelve photos of six things.

---

## Project layout

```
run.py                  Entry point / CLI (run, check, vinted-login, recognize, …)
config.yaml             All non-secret settings (market, paths, pricing, uploader)
.env                    Secrets only (Telegram token + allowed user ids)  ← not committed
pyproject.toml          Packaging + dependencies — the single source of truth
Makefile                Linux/macOS convenience targets (setup/run/check/login/…)
vinted_auto/
  bot.py                Telegram app wiring, handlers, job queue, crash recovery
  pipeline.py           The state machine (DETECTED → … → ONLINE) — read this first
  ai_engine.py          Drives the bundled Claude CLI (recognition, listing, Q&A)
  pricing.py            Best-effort comparable-price research
  vinted_uploader.py    Playwright browser automation (pre-fill, you Publish)
  catalog_store.py      Generated category→attribute catalog (built by crawl-categories)
  watcher.py            Optional folder-drop intake
  images.py             Photo selection + content dedupe
  config.py             config.yaml loader with path resolution
  logging_setup.py      Logging config
  models.py / state.py  Product model + atomic JSON persistence
scripts/                Standalone dev tools
docs/images/            README screenshots
data/                   Runtime photos, logs, state  ← gitignored
sessions/               Saved Vinted browser profile  ← gitignored
```

---

## Status & limitations

This is a working personal tool, published as a portfolio piece. Being explicit
about what it is not:

- **No automated test suite and no CI.** The dependencies that matter — a live,
  bot-protected website and a subscription-backed CLI — are exactly the ones you
  cannot meaningfully assert against in a unit test, and I chose not to write
  tests that only assert mocks. `python run.py check` is the smoke test,
  `python run.py recognize <folder>` exercises the AI path in isolation, and
  `inspect-form` verifies the browser path against ground truth. If this were a
  team project, the honest next step is fixture-based tests for the pure parts —
  `Store` round-trips, `_recover_stale`, the JSON extraction in `_run_json`, and
  the pricing statistics — which are all deterministic and currently untested.
- **Tuned for Italian `vinted.it`.** Selectors, cookie-banner text, the Italian
  decimal comma in the price field, and the operator-facing bot copy. Changing
  `market.domain` alone is not enough.
- **Cannot run headless on a server.** It needs a desktop session: a visible
  Chrome that you interact with, and the Claude Code CLI signed into a Pro/Max
  subscription. That is the cost of the human-in-the-loop design.
- **Selectors will drift.** Vinted changes their page; a field will eventually
  stop filling. That is expected maintenance, and `inspect-form` exists precisely
  to make the repair a short, evidence-based edit.
- **One item at a time**, by design. Extra photo batches queue automatically.
- **Terms of Service.** Automating Vinted may conflict with Vinted's ToS. The
  semi-automatic design — no headless publishing, your own logged-in session,
  every publish a deliberate human action, and a paced, self-limiting crawler —
  keeps a human accountable for everything that reaches the site. Use responsibly.

---

## Requirements

- **Python 3.10+**
- **Google Chrome** (installed for Playwright during setup)
- The **Claude desktop app** (or the Claude Code CLI on your `PATH`), logged in
  to a **Claude Pro/Max** account — this is the AI, no API key needed
- A **Telegram** account

## One-time setup

### Windows (PowerShell)

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
python -m playwright install chrome
```

The Claude CLI ships with the desktop app (a Store/MSIX package, so its CLI lives
under `Packages\…`). The app **auto-detects** it; you only need to make sure it's
logged in:

```powershell
$claude = (Get-ChildItem "$env:LOCALAPPDATA\Packages\Claude_*\LocalCache\Roaming\Claude\claude-code\*\claude.exe" | Sort-Object FullName | Select-Object -Last 1).FullName
& $claude /login   # sign in with your Pro/Max account
```

### Linux / macOS

```bash
make setup          # creates .venv, installs the package + Chrome
claude /login       # make sure the Claude CLI is installed and logged in
```

`make setup` is a shortcut for the same steps as Windows. The app finds the
`claude` binary on your `PATH`. If yours lives somewhere unusual, set
`ai.claude_cli_path` in `config.yaml`.

> `pip install -e .` also installs a **`vinted-auto`** console script, so
> `vinted-auto check` works anywhere in the activated venv — identical to
> `python run.py check`.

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

**To list an item: send the bot all the photos of that one item** (as an album or
several photos), then pause. After a few seconds
(`telegram.batch_debounce_seconds`) the bot bundles them as one product and
messages you. Answer its questions, approve the draft, press Publish in the
browser. Send the next item's photos whenever — they queue automatically.

> Tip: add a **caption** to your photos (e.g. "Nike, taglia M") and the AI uses
> it as a hint.

Downloaded photos live under `data/incoming/tg_<timestamp>/` and move to
`data/done/` (published) or `data/failed/` (rejected).

### Prefer dropping folders instead?

Set `input.mode: folder` and `watcher.enabled: true` in `config.yaml`, then drop
one subfolder of photos per product into `data/incoming/`. Both inputs can run at
once.

---

## Commands

### In Telegram

`/start` · `/help` · `/status` (what it's working on) · `/skip` (abandon the
current item) · `/reset` (clear the queue and start clean)

### In the terminal

Both forms work: `python run.py <cmd>` from the project root, or the
`vinted-auto <cmd>` console script installed by `pip install -e .`.

| Command | What it does | Makefile |
| --- | --- | --- |
| `python run.py` | Start the bot (+ folder watcher if enabled) | `make run` |
| `python run.py improve` | Same, plus a per-item AI review writing reports to `data/improvements/` and lessons to `data/learnings.md` | — |
| `python run.py check` | Health check: Claude CLI login, Telegram config, Playwright/Chrome | `make check` |
| `python run.py vinted-login` | Open a browser to save (or refresh) the Vinted session | `make login` |
| `python run.py recognize <folder>` | Test AI recognition on one folder, print the JSON | `make recognize DIR=…` |
| `python run.py inspect-form` | Dev tool: dump the live listing form's DOM to `data/diagnostics/` | — |
| `python run.py crawl-categories` | Build the category attribute catalog. **Resumable** — re-run to continue until it reports complete | — |
| `python run.py crawl-categories fresh` | Same, but ignore prior progress and start over | — |

---

## Configuration

`config.yaml` holds every non-secret setting. `.env` holds only
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_IDS` — the bot answers nobody
else, and the first id is the operator chat.

| Section | Controls |
| --- | --- |
| `market` | Marketplace domain, currency and symbol, and the language the AI writes titles, descriptions and questions in. |
| `paths` | Where photos live as they move: `incoming` → `done` / `failed`. |
| `input` | `telegram` (default) or `folder` intake. |
| `telegram` | `batch_debounce_seconds` — how long after the last photo a burst is treated as one product. |
| `watcher` | Folder intake: on/off, poll interval (which also drives the queue tick), how long a folder must be stable, accepted extensions. |
| `ai` | Claude CLI path (blank = auto-detect), per-call timeout, max photos sent per product. |
| `pricing` | Comparable sample size, undercut factor, request timeout. |
| `uploader` | Session profile dir, headless (keep `false`), category autofill on/off, how long to wait for you to press Publish. |
| `crawl` | `crawl-categories` tuning: output catalog path, `saturation_k` (how many consecutive no-new-field leaves before a fresh run stops early), and the `max_categories` / `max_minutes` / `pace_seconds` safety caps that keep the crawl polite. |
| `logging` | `level` and `file`. The log file doubles as the evidence slice fed to the self-improvement reviewer, so leave it set if you use `improve`. |
| `improve` | Where per-item reports go (`report_dir`), where lessons accumulate (`learnings_file`), and `inject_learnings` — whether those lessons are folded into the category/attribute chooser prompts on **every** run, not just in improve mode. |

> **Switching marketplace** is more than `market.domain`: the uploader's
> selectors, cookie-banner text, and price formatting are tuned for Italian
> `vinted.it`. Expect to adjust `vinted_auto/vinted_uploader.py`.

---

## Troubleshooting

- **`check` fails on Claude CLI** — make sure the Claude desktop app (or the
  `claude` CLI) is installed and logged in (`claude /login`). Set
  `ai.claude_cli_path` in `config.yaml` if it isn't auto-found.
- **`check` fails on Playwright/Chrome** — run `python -m playwright install chrome`.
- **A Vinted field didn't auto-fill** — expected when Vinted changes their page.
  Fill it by hand; to repair the selectors, run `python run.py inspect-form`,
  read the dumped DOM under `data/diagnostics/`, and update `_ATTR_FIELDS` in
  `vinted_auto/vinted_uploader.py`.
- **A dropdown filled with the wrong value** — run in `improve` mode for a few
  items. The correction you give it is appended to `data/learnings.md` and
  injected into the chooser prompts from then on.
- **Vinted session expired** — re-run `python run.py vinted-login`.

---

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
