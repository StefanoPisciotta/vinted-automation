"""Telegram bot wiring: builds services, registers handlers, runs the app."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .ai_engine import AIEngine, resolve_claude_cli
from .config import Config
from .images import file_hash
from .models import Stage
from .pipeline import BUSY_STAGES, Pipeline, md
from .pricing import PricingClient
from .state import Store
from .vinted_uploader import VintedUploader
from .watcher import FolderWatcher

log = logging.getLogger("bot")


def _resolve_under_root(config: Config, value: str) -> Path:
    """Resolve a (possibly relative) config path against the project root,
    without raising when the key is absent (unlike Config.path)."""
    from .config import ROOT

    p = Path(value)
    return p if p.is_absolute() else (ROOT / p)


@dataclass
class Services:
    config: Config
    store: Store
    ai: AIEngine
    pricing: PricingClient
    uploader: VintedUploader
    watcher: FolderWatcher
    self_improve: bool = False


def build_services(config: Config, self_improve: bool = False) -> Services:
    store = Store(config.path("paths", "incoming").parent / "state.json")

    cli = resolve_claude_cli(config.get("ai", "claude_cli_path", default=""))
    log.info("Using Claude CLI: %s", cli)
    learnings_raw = config.get("improve", "learnings_file", default="data/learnings.md")
    ai = AIEngine(
        cli_path=cli,
        timeout=config.get("ai", "timeout_seconds", default=240),
        language=config.language,
        learnings_path=str(_resolve_under_root(config, learnings_raw)),
        inject_learnings=config.get("improve", "inject_learnings", default=True),
    )
    pricing = PricingClient(
        domain=config.domain,
        currency_symbol=config.currency_symbol,
        sample_size=config.get("pricing", "sample_size", default=24),
        undercut_factor=config.get("pricing", "undercut_factor", default=0.95),
        timeout=config.get("pricing", "request_timeout_seconds", default=20),
    )
    crawl_out = config.get("crawl", "output", default="data/catalog_attributes.json")
    uploader = VintedUploader(
        domain=config.domain,
        session_dir=config.path("uploader", "session_dir"),
        headless=config.get("uploader", "headless", default=False),
        publish_wait=config.get("uploader", "publish_wait_seconds", default=600),
        autofill_category=config.get("uploader", "autofill_category", default=False),
        ai=ai,
        catalog_path=_resolve_under_root(config, crawl_out),
    )
    watcher = FolderWatcher(
        incoming=config.path("paths", "incoming"),
        image_extensions=config.get(
            "watcher", "image_extensions", default=[".jpg", ".jpeg", ".png", ".webp"]
        ),
        stable_seconds=config.get("watcher", "stable_seconds", default=20),
        seen_folders=store.seen_folders,
    )
    return Services(config, store, ai, pricing, uploader, watcher, self_improve)


# ---------------------------------------------------------------------------
# Auth guard
def _authorized(update: Update, config: Config) -> bool:
    user = update.effective_user
    return bool(user and user.id in config.allowed_user_ids)


def _pipeline(ctx: ContextTypes.DEFAULT_TYPE) -> Pipeline:
    return ctx.application.bot_data["pipeline"]


def _services(ctx: ContextTypes.DEFAULT_TYPE) -> Services:
    return ctx.application.bot_data["services"]


# ---------------------------------------------------------------------------
# Command handlers
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update, _services(ctx).config):
        await update.message.reply_text("Unauthorized.")
        return
    await update.message.reply_text(
        "👋 Vinted assistant is running.\n\n"
        "📸 <b>Just send me the photos of one item</b> (as an album or several photos). "
        "When you stop sending, I'll identify it, ask a few questions, research the "
        "price, and help you publish it.\n\n"
        "Tip: add a caption to your photos with any hint (brand, size…) and I'll use it.\n\n"
        "Commands: /status  /skip  /help",
        parse_mode=ParseMode.HTML,
    )


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update, _services(ctx).config):
        return
    await update.message.reply_text(
        "How it works:\n"
        "1. Send me all photos of ONE item (album or several photos), then pause\n"
        "2. I recognise the item and message you\n"
        "3. Answer my questions (just type)\n"
        "4. I research price + write the listing; approve with the buttons\n"
        "5. I open Vinted pre-filled; you press Publish; I confirm it's online\n\n"
        "Send the next item's photos any time — they queue up.\n\n"
        "/status – what I'm working on\n"
        "/skip – abandon the current item\n"
        "/reset – clear the whole queue and start fresh\n"
    )


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s = _services(ctx)
    if not _authorized(update, s.config):
        return
    active = s.store.active_for_user()
    pending = s.store.find_by_stage(Stage.DETECTED)
    lines = []
    if active:
        lines.append(f"▶️ Active: <b>{md(active.item_name or '(recognising)')}</b> — {active.stage.value}")
        if active.stage == Stage.ASKING:
            lines.append(f"   waiting for your answers to {len(active.questions)} question(s)")
    else:
        lines.append("Idle — send photos of an item to begin.")
    if pending:
        lines.append(f"⏳ Queued batches: {len(pending)}")
    online = s.store.find_by_stage(Stage.ONLINE)
    if online:
        lines.append(f"✅ Published this session: {len(online)}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_skip(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s = _services(ctx)
    if not _authorized(update, s.config):
        return
    active = s.store.active_for_user()
    if not active:
        await update.message.reply_text("Nothing active to skip.")
        return
    active.stage = Stage.REJECTED
    s.store.save()
    await update.message.reply_text(f"Skipped <b>{md(active.item_name)}</b>.", parse_mode=ParseMode.HTML)


async def cmd_reset(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Clear the whole queue (everything except already-published items)."""
    s = _services(ctx)
    if not _authorized(update, s.config):
        return
    keep = {pid: p for pid, p in s.store.products.items() if p.stage == Stage.ONLINE}
    removed = len(s.store.products) - len(keep)
    s.store.products = keep
    s.store.save()
    # Drop any buffered photos and pending flush jobs.
    ctx.application.bot_data["photo_buffers"] = {}
    for job in ctx.job_queue.jobs():
        if job.name and job.name.startswith("flush:"):
            job.schedule_removal()
    await update.message.reply_text(
        f"🧹 Queue cleared ({removed} item(s) removed). Send photos to start fresh."
    )


# ---------------------------------------------------------------------------
# Text handler (answers + price edits)
async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s = _services(ctx)
    if not _authorized(update, s.config):
        return
    text = (update.message.text or "").strip()
    pipe = _pipeline(ctx)

    # Self-improvement feedback pending? (non-blocking: the report already exists)
    chat_id = update.effective_chat.id
    if chat_id in pipe._pending_improve:
        await pipe.on_improve_feedback(ctx, chat_id, text)
        return

    # Instructions mode? (revise the listing per free-text request)
    pid_instr = ctx.user_data.get("awaiting_instructions")
    if pid_instr:
        ctx.user_data.pop("awaiting_instructions", None)
        product = s.store.get(pid_instr)
        if product is None:
            await update.message.reply_text("That item is no longer available.")
            return
        await pipe.apply_instructions(ctx, product, text)
        return

    # Price edit mode?
    awaiting = ctx.user_data.get("awaiting_price")
    if awaiting:
        product = s.store.get(awaiting)
        ctx.user_data.pop("awaiting_price", None)
        if product is None:
            await update.message.reply_text("That item is no longer available.")
            return
        value = _parse_price(text)
        if value is None:
            await update.message.reply_text("Please send a number, e.g. 25")
            ctx.user_data["awaiting_price"] = awaiting
            return
        await pipe.set_price(ctx, product, value)
        return

    consumed = await pipe.handle_answer(ctx, text)
    if not consumed:
        await update.message.reply_text(
            "I'm not expecting an answer right now. Use /status to see what's happening."
        )


def _parse_price(text: str) -> float | None:
    cleaned = text.replace("€", "").replace(",", ".").strip()
    try:
        v = float(cleaned)
        return v if v > 0 else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Photo intake.
async def _download_message_image(msg, dest_dir: Path, idx: int) -> str | None:
    """Download a photo (or image-document) from a message into dest_dir."""
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        if msg.photo:
            tg_file = await msg.photo[-1].get_file()
            ext = ".jpg"
        elif msg.document and (msg.document.mime_type or "").startswith("image/"):
            tg_file = await msg.document.get_file()
            ext = Path(msg.document.file_name or "img.jpg").suffix or ".jpg"
        else:
            return None
        dest = dest_dir / f"{idx:02d}{ext}"
        await tg_file.download_to_drive(custom_path=str(dest))
        return str(dest.resolve())
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to download a photo: %s", exc)
        return None


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s = _services(ctx)
    if not _authorized(update, s.config):
        return
    msg = update.message
    chat_id = update.effective_chat.id
    pipe = _pipeline(ctx)

    # If an item is already being worked on, attach incoming photos to IT instead
    # of starting a new item (the user is e.g. answering a question with a photo).
    busy = s.store.find_by_stage(*BUSY_STAGES)
    if busy:
        active = s.store.active_for_user() or busy[0]
        path = await _download_message_image(
            msg, Path(active.folder), len(active.images) + 1
        )
        if path:
            # Skip a photo that's a content-duplicate of one already attached
            # (e.g. the seller re-sent the same album). Drop the redundant file.
            new_hash = file_hash(path)
            existing = {file_hash(p) for p in active.images}
            if new_hash is not None and new_hash in existing:
                try:
                    Path(path).unlink()
                except OSError:
                    pass
                log.info("Ignored duplicate photo attached to %s", active.id)
            else:
                active.images.append(path)
                s.store.save()
        caption = (msg.caption or "").strip()
        if active.stage == Stage.ASKING and caption:
            # The caption is the textual answer to the current question.
            await pipe.handle_answer(ctx, caption)
        elif msg.media_group_id is None:
            await msg.reply_text(
                f"📎 Photo added to the current item (<b>{md(active.item_name or 'in lavorazione')}</b>).",
                parse_mode=ParseMode.HTML,
            )
        return

    # Otherwise: buffer this burst and debounce into a new product.
    buffers = ctx.application.bot_data.setdefault("photo_buffers", {})
    buf = buffers.get(chat_id)
    if buf is None:
        burst_dir = s.config.path("paths", "incoming") / f"tg_{int(time.time())}"
        burst_dir.mkdir(parents=True, exist_ok=True)
        buf = {"dir": burst_dir, "paths": [], "caption": ""}
        buffers[chat_id] = buf

    if msg.caption and not buf["caption"]:
        buf["caption"] = msg.caption.strip()

    path = await _download_message_image(msg, buf["dir"], len(buf["paths"]) + 1)
    if path:
        buf["paths"].append(path)

    # (Re)start the debounce timer for this chat.
    debounce = s.config.get("telegram", "batch_debounce_seconds", default=4)
    name = f"flush:{chat_id}"
    for job in ctx.job_queue.get_jobs_by_name(name):
        job.schedule_removal()
    ctx.job_queue.run_once(_flush_photos, when=debounce, chat_id=chat_id, name=name)


async def _flush_photos(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = ctx.job.chat_id
    buffers = ctx.application.bot_data.get("photo_buffers", {})
    buf = buffers.pop(chat_id, None)
    if not buf or not buf["paths"]:
        return
    await _pipeline(ctx).ingest_batch(ctx, buf["paths"], buf["caption"])


# ---------------------------------------------------------------------------
# Callback (button) handler
async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s = _services(ctx)
    query = update.callback_query
    await query.answer()
    if not _authorized(update, s.config):
        return
    action, _, pid = (query.data or "").partition(":")
    product = s.store.get(pid)
    pipe = _pipeline(ctx)
    if product is None:
        await query.edit_message_reply_markup(reply_markup=None)
        await ctx.bot.send_message(chat_id=pipe.chat_id, text="That item is no longer available.")
        return

    if action == "approve":
        await query.edit_message_reply_markup(reply_markup=None)
        await pipe.on_approve(ctx, product)
    elif action == "reject":
        await query.edit_message_reply_markup(reply_markup=None)
        await pipe.on_reject(ctx, product)
    elif action == "price":
        ctx.user_data["awaiting_price"] = pid
        await ctx.bot.send_message(
            chat_id=pipe.chat_id,
            text=f"Send the price in {s.config.currency_symbol} (e.g. 25):",
        )
    elif action == "rewrite":
        await query.edit_message_reply_markup(reply_markup=None)
        await pipe.rewrite(ctx, product)
    elif action == "instruct":
        ctx.user_data["awaiting_instructions"] = pid
        await ctx.bot.send_message(
            chat_id=pipe.chat_id,
            text=(
                "💡 Tell me what to change (e.g. <i>\"descrizione più corta\"</i>, "
                "<i>\"togli gli hashtag\"</i>, <i>\"tono più formale\"</i>, "
                "<i>\"aggiungi che è impermeabile\"</i>):"
            ),
            parse_mode=ParseMode.HTML,
        )


# ---------------------------------------------------------------------------
async def _poll_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _pipeline(ctx).poll_and_advance(ctx)


def _recover_stale(store: Store) -> list[str]:
    """Reset products left in a transient stage by a previous crash/restart.

    UPLOADING -> AWAITING_APPROVAL (the draft exists; the browser is gone).
    RECOGNIZING / PRICING -> DETECTED (will be re-processed from scratch).
    Returns short human notes about what was recovered.
    """
    notes: list[str] = []
    for p in store.products.values():
        if p.stage == Stage.UPLOADING:
            p.stage = Stage.AWAITING_APPROVAL
            notes.append(f"• “{p.item_name or 'item'}” was mid-upload — re-approve below.")
        elif p.stage in (Stage.RECOGNIZING, Stage.PRICING):
            p.stage = Stage.DETECTED
            notes.append(f"• “{p.item_name or 'item'}” was interrupted — I'll redo it.")
    if notes:
        store.save()
    return notes


async def _on_startup(app: Application) -> None:
    services: Services = app.bot_data["services"]
    pipeline: Pipeline = app.bot_data["pipeline"]
    chat_id = services.config.allowed_user_ids[0]

    notes = _recover_stale(services.store)
    try:
        await app.bot.send_message(
            chat_id=chat_id,
            text="✅ Vinted assistant started. Send me the photos of an item to begin.",
        )
        if notes:
            await app.bot.send_message(
                chat_id=chat_id,
                text="↩️ Recovered from the last restart:\n" + "\n".join(notes),
            )
            # Re-send approval cards for anything now awaiting approval.
            for p in services.store.find_by_stage(Stage.AWAITING_APPROVAL):
                await pipeline._send_approval(app, p)  # app exposes .bot
    except Exception as exc:  # noqa: BLE001
        log.warning("Could not send startup message (is your chat id correct?): %s", exc)


async def _on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Catch-all so one bad message never crashes a handler."""
    log.error("Handler error: %s", ctx.error, exc_info=ctx.error)
    try:
        services: Services = ctx.application.bot_data["services"]
        await ctx.bot.send_message(
            chat_id=services.config.allowed_user_ids[0],
            text="⚠️ Ops, qualcosa è andato storto in quell'operazione (l'ho registrato). "
            "Riprova o usa /status.",
        )
    except Exception:  # noqa: BLE001
        pass


def build_application(config: Config, self_improve: bool = False) -> Application:
    services = build_services(config, self_improve=self_improve)
    pipeline = Pipeline(services)
    if self_improve:
        log.info("Self-improvement mode ON: per-item analysis + reports enabled.")

    app = ApplicationBuilder().token(config.telegram_token).post_init(_on_startup).build()
    app.bot_data["services"] = services
    app.bot_data["pipeline"] = pipeline

    app.add_error_handler(_on_error)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("skip", cmd_skip))
    app.add_handler(CommandHandler("reset", cmd_reset))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    interval = config.get("watcher", "poll_interval_seconds", default=15)
    app.job_queue.run_repeating(_poll_job, interval=interval, first=5)
    return app
