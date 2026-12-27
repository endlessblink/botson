"""Weekly question bank: generate, DM one-tap review cards, schedule approved.

The approval path never calls a model: approve/skip/undo flip rows, swap pulls
a ready backup, edit stores the operator's own text. See bot/utils/question_bank.py.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from ..database.db import Database
from ..utils import question_bank as qb
from ..utils.config import ADMIN_IDS, get_settings
from ..utils.copy import load_copy, load_copy_block

logger = logging.getLogger(__name__)
_TZ = ZoneInfo("Asia/Jerusalem")
_CB = "qb"
_PREPARE_FLAG = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "question-bank.prepare")
_prepare_lock = asyncio.Lock()


def _c(key: str, **fmt) -> str:
    return load_copy("question_bank", key, **fmt)


def _reviewers(cfg: dict) -> list[int]:
    ids = [int(x) for x in (cfg.get("reviewer_ids") or []) if str(x).strip()]
    return ids or list(ADMIN_IDS)


def _day_name(iso: str) -> str:
    names = load_copy_block("question_bank", default={}) or {}
    names = names.get("day_names") or []
    try:
        index = (datetime.fromisoformat(iso).weekday() + 1) % 7
        return str(names[index])
    except (ValueError, IndexError):
        return iso


def _topics() -> dict[str, int]:
    raw = ((get_settings().get("topics") or {}).get("discussions") or {})
    out = {}
    for key, tid in raw.items():
        try:
            if tid:
                out[str(key)] = int(tid)
        except (TypeError, ValueError):
            continue
    return out


def sendable_topics(topics: dict[str, int], verified: dict[int, str]) -> dict[str, int]:
    """Only topics the send guard accepts in the main group. A question written for a
    topic that no longer exists (singles, 59, on 14.12) would be refused when its slot
    comes. With no verified list at all, keep every topic rather than write nothing."""
    if not verified:
        return dict(topics)
    return {key: tid for key, tid in topics.items() if tid in verified}


async def _topic_names(db: Database) -> dict[int, str]:
    try:
        rows = await db.get_verified_forum_topics()
    except Exception:  # noqa: BLE001
        return {}
    return {int(r["topic_id"]): str(r.get("verified_name") or r.get("category_key") or "") for r in rows}


# ------------------------------------------------------------- generation ---

async def _ask(prompt: str, cfg: dict, *, context: str, claude_model: str) -> str | None:
    """Providers in the configured order (codex works on the VPS today); first non-empty answer wins."""
    from ..scheduler.materializer import _generate_with_claude
    from ..utils.codex_cli import run_codex

    budget = int(cfg.get("writer_timeout_s") or 0) or None
    for provider in cfg.get("providers") or ["codex", "claude"]:
        if provider == "codex":
            out = await run_codex(prompt, timeout=budget or 300, context=context)
        elif provider == "claude":
            out = await _generate_with_claude(prompt, allow_paid_fallback=False, model=claude_model,
                                              timeout=budget, context=context)
        else:
            continue
        if out and out.strip():
            return out
        logger.warning("question bank: %s gave no answer (%s), trying the next provider", provider, context)
    return None


async def _writer(prompt: str, cfg: dict) -> str | None:
    return await _ask(prompt, cfg, context="question_bank", claude_model=str(cfg.get("writer_model") or "sonnet"))


async def _review(batch: list[dict], cfg: dict) -> dict[int, tuple[bool, str]]:
    from ..utils.conversation_quality import review_conversations

    async def generate(prompt: str) -> str:
        return await _ask(prompt, cfg, context="question_bank_review", claude_model="haiku") or ""

    return await review_conversations(batch, generate=generate)


async def _chat_lines(db: Database, cfg: dict) -> list[str]:
    from ..utils.config import GROUP_ID
    from ..utils.redaction import redact_sensitive

    since = datetime.now(_TZ) - timedelta(hours=int(cfg.get("community_hours") or 0))
    try:
        rows = await db.get_recent_community_messages(
            GROUP_ID, since=since, limit=int(cfg.get("community_lines") or 0), prune_expired=False,
        )
    except Exception:  # noqa: BLE001 - fresh hooks are optional input
        return []
    # Only channels where several people talked count as live topics; names stay out of the prompt.
    clean = [{**r, "text": redact_sensitive(str(r.get("text") or ""))} for r in rows]
    return qb.live_threads(clean, min_speakers=int(cfg.get("hook_min_speakers") or 1),
                           per_thread=int(cfg.get("hook_lines_per_thread") or 6),
                           topic_names=await _topic_names(db))


async def prepare_week(bot, db: Database, *, force: bool = False) -> int:
    """Write next week's questions and DM the review cards. Returns cards sent."""
    cfg = qb.config()
    if not cfg.get("enabled"):
        return 0
    async with _prepare_lock:
        await qb.ensure_schema(db)
        today = datetime.now(_TZ).date()
        slots = qb.week_slots(cfg, today)
        if not slots:
            return 0
        if not force and await qb.batch_exists_for(db, [d for d, _ in slots]):
            return 0
        week = _c("week_label", start=slots[0][0], end=slots[-1][0])
        reviewers = _reviewers(cfg)
        try:
            rows = await _build_rows(db, cfg, slots, week, today)
        except Exception as error:  # noqa: BLE001 - tell the operator, never crash the bot
            logger.exception("question bank generation failed")
            await _dm(bot, reviewers, _c("generation_failed", reason=str(error)[:200]))
            await _push(db, "push_failed")
            return 0
        proposed = [r for r in rows if r["status"] == "proposed"]
        if not proposed:
            await _dm(bot, reviewers, _c("nothing_generated", week=week))
            await _push(db, "push_failed")
            return 0
        await _send_cards(bot, db, cfg, reviewers, week, rows)
        await _push(db, "push_ready", count=len(proposed))
        return len(proposed)


async def _build_rows(db: Database, cfg: dict, slots, week: str, today, *, count: int | None = None) -> list[dict]:
    from ..utils.freshness import freshness_rejection, near_duplicate
    from ..utils.operator_anchors import render_anchor_block, render_learned_rules_block
    from ..utils.quality_rules import load_quality_rules_short

    names = await _topic_names(db)
    topics = sendable_topics(_topics(), names)
    since = (today - timedelta(days=int(cfg.get("lookback_days") or 0))).isoformat()
    history = await qb.sent_question_history(db, since=since, exclude_user_ids=ADMIN_IDS)
    scores = [s for s in qb.topic_scores(history, topics)]
    count = int(count or cfg.get("candidates_per_run") or 0)
    plan = qb.plan_topics(scores, max(count, len(slots)), explore_share=float(cfg.get("explore_share") or 0),
                          min_posts=int(cfg.get("min_posts_for_score") or 0))
    avoid_since = (today - timedelta(weeks=int(cfg.get("avoid_weeks") or 0))).isoformat()
    avoid = [h["text"] for h in history if (h["date"] or "") >= avoid_since]
    # Questions already proposed or held in the bank are repeats too.
    avoid += await qb.bank_texts(db)
    best, misses = qb.examples(history, top=int(cfg.get("top_examples") or 0),
                               weak=int(cfg.get("weak_examples") or 0), weak_since=avoid_since)
    rejections = await qb.recent_rejections(db, int(cfg.get("rejection_examples") or 0))
    chat = await _chat_lines(db, cfg)
    approved = await qb.recent_approved(db, int(cfg.get("approved_examples") or 0))
    rules = "\n\n".join(b for b in (load_quality_rules_short(), render_learned_rules_block(),
                                    render_anchor_block()) if b)
    prompt = qb.build_prompt(
        template=_c("writer_prompt"),
        community_context=str((get_settings().get("bot") or {}).get("community_context") or ""),
        rules_block=rules, plan=plan, topic_names=names, best=best, misses=misses, rejections=rejections,
        avoid=avoid, chat_lines=chat, count=count, week_label=week, approved=approved,
    )
    logger.info("question bank prompt: %d chat lines, %d best, %d misses, %d rejections, %d to avoid, %d chars",
                len(chat), len(best), len(misses), len(rejections), len(avoid), len(prompt))
    passed, log = await qb.generate_batch(
        db, generate=lambda p: _writer(p, cfg), review=lambda batch: _review(batch, cfg), prompt=prompt, allowed_keys=set(topics),
        avoid=avoid, rejection_for=lambda t: freshness_rejection(t, scheduled_date=slots[0][0] if slots else None),
        near_duplicate=lambda t, others: near_duplicate(t, others),
    )
    passed, interest_log = await qb.interest_filter(
        passed, generate=lambda p: _ask(p, cfg, context="question_bank_interest", claude_model="haiku"),
        template=_c("interest_prompt"),
        community_context=str((get_settings().get("bot") or {}).get("community_context") or ""),
        approved=approved, rejections=rejections, min_score=int(cfg.get("interest_min_score") or 0),
    )
    log += interest_log
    logger.info("question bank: %d passed for %s; %s", len(passed), week, " | ".join(log)[:2000])
    rows = qb.assign_slots(passed, slots, plan, int(cfg.get("backups_per_slot") or 0))
    placed = {r["text"] for r in rows}
    spares = [{**c, "slot_date": None, "slot_time": None, "status": "backup"}
              for c in passed if c["text"] not in placed]
    batch = datetime.now(_TZ).strftime("%Y%m%d%H%M")
    ids = await qb.insert_rows(db, batch, rows + spares, topics)
    for row, row_id in zip(rows + spares, ids):
        row["id"] = row_id
    return rows + spares


# ------------------------------------------------------------------- cards ---

def _card_text(row: dict, names: dict[int, str], state_key: str | None = None) -> str:
    topic = names.get(int(row["topic_id"])) if row.get("topic_id") else None
    text = _c("card", day=_day_name(row["slot_date"]), time=row["slot_time"],
              topic=topic or row.get("category_key") or "", text=row["text"])
    if row.get("hook") and not state_key:
        text += _c("card_hook", hook=row["hook"])
    if state_key:
        text += "\n\n" + _c(state_key, day=_day_name(row["slot_date"]), time=row["slot_time"])
    return text


def _card_buttons(row_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(_c("btn_approve"), callback_data=f"{_CB}:a:{row_id}"),
         InlineKeyboardButton(_c("btn_swap"), callback_data=f"{_CB}:s:{row_id}"),
         InlineKeyboardButton(_c("btn_edit"), callback_data=f"{_CB}:e:{row_id}")],
        [InlineKeyboardButton(_c("btn_whatsapp"), callback_data=f"{_CB}:w:{row_id}"),
         InlineKeyboardButton(_c("btn_skip"), callback_data=f"{_CB}:k:{row_id}")],
    ])


def _undo_button(row_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(_c("btn_undo"), callback_data=f"{_CB}:u:{row_id}")]])


async def _push(db: Database, key: str, **fmt) -> int:
    """Phone notification that opens the review page (replaces the Telegram DM)."""
    from ..utils import web_push

    return await web_push.notify(db, _c("push_title"), _c(key, **fmt))


async def _dm(bot, reviewers: list[int], text: str, **kwargs):
    sent = []
    if not qb.config().get("telegram_review"):
        return sent  # review lives on the dashboard page (operator is leaving Telegram for admin work)
    for chat_id in reviewers:
        try:
            sent.append(await bot.send_message(chat_id=chat_id, text=text, **kwargs))
        except Exception as error:  # noqa: BLE001
            logger.warning("question bank DM to %s failed: %s", chat_id, error)
    return sent


async def _send_cards(bot, db: Database, cfg: dict, reviewers: list[int], week: str, rows: list[dict]) -> None:
    names = await _topic_names(db)
    proposed = [r for r in rows if r["status"] == "proposed"]
    rule = _c("untouched_sends" if cfg.get("send_if_untouched") else "untouched_waits")
    await _dm(bot, reviewers, _c("intro", week=week, count=len(proposed), untouched_rule=rule))
    for row in proposed:
        await _dm(bot, reviewers, _card_text(row, names), reply_markup=_card_buttons(row["id"]))
    await _send_spares(bot, reviewers, rows)


async def _send_spares(bot, reviewers: list[int], rows: list[dict]) -> None:
    spares = [r for r in rows if r["status"] == "backup" and not r.get("slot_date")]
    if spares:
        lines = [_c("spares_intro", count=len(spares))] + [f"{i}. {r['text']}" for i, r in enumerate(spares, 1)]
        buttons = [InlineKeyboardButton(f"📲 {i}", callback_data=f"{_CB}:w:{r['id']}")
                   for i, r in enumerate(spares, 1)]
        await _dm(bot, reviewers, "\n\n".join(lines),
                  reply_markup=InlineKeyboardMarkup([buttons[i:i + 4] for i in range(0, len(buttons), 4)]))


# ------------------------------------------------------------ operations ---

def _target(cfg: dict) -> str:
    return str(cfg.get("target_group") or "main")


async def approve(db: Database, row: dict, cfg: dict, *, text: str | None = None) -> int:
    return await qb.schedule(db, row, cfg, text=text)


_TAP = {"a": "approve", "s": "swap", "w": "whatsapp", "k": "skip", "u": "undo"}


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    cfg = qb.config()
    if not query or not update.effective_user or update.effective_user.id not in _reviewers(cfg):
        if query:
            await query.answer()
        return
    try:
        _, action, raw_id = (query.data or "").split(":", 2)
        row_id = int(raw_id)
    except ValueError:
        await query.answer()
        return
    db: Database = context.bot_data["db"]
    row = await qb.get(db, row_id)
    if not row:
        await query.answer()
        return
    names = await _topic_names(db)

    async def show(current: dict, state_key: str | None, markup) -> None:
        try:
            await query.edit_message_text(_card_text(current, names, state_key), reply_markup=markup)
        except Exception as error:  # noqa: BLE001 - "message is not modified" and similar
            logger.debug("question bank card edit skipped: %s", error)

    if action == "e":
        if row["status"] != "proposed":
            await query.answer()
            return
        await query.answer()
        prompt = await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=_c("edit_prompt", day=_day_name(row["slot_date"]), time=row["slot_time"]),
            reply_markup=ForceReply(selective=True),
        )
        pending = context.bot_data.setdefault("qb_edit", {})
        pending[prompt.message_id] = (row_id, query.message.chat_id, query.message.message_id)
        return
    name = _TAP.get(action)
    result = await qb.act(db, row_id, name, cfg) if name else {"ok": False}
    if not result["ok"]:
        sent = result.get("error") == "already_sent"
        await query.answer(_c("page_info_only") if sent else None, show_alert=sent)
        return
    if result.get("moved"):  # its hour is over: it waits on another day now
        await query.answer(_c("page_slot_moved", day=_day_name(result["moved"][0]), time=result["moved"][1]), show_alert=True)
        await show(result["row"], None, _card_buttons(row_id))
        return
    if result.get("spare"):
        await query.answer(_c("card_state_whatsapp"))
    elif name == "approve":
        await query.answer()
        await show(result["row"], "card_state_approved", _undo_button(row_id))
    elif name in {"swap", "whatsapp"}:
        replacement = result.get("replacement")
        if replacement:
            await query.answer(_c("card_state_whatsapp") if name == "whatsapp" else None)
            await show(replacement, None, _card_buttons(replacement["id"]))
        else:
            await query.answer(_c("no_backup"), show_alert=True)
            await show(row, "card_state_skipped", None)
            context.application.create_task(_refill(context.bot, db))
    elif name == "skip":
        await query.answer()
        await show(row, "card_state_skipped", _undo_button(row_id))
    else:  # undo
        await query.answer()
        await show(result["row"], None, _card_buttons(row_id))


async def on_edit_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if not message or not message.reply_to_message or not update.effective_user:
        return
    pending = context.bot_data.get("qb_edit") or {}
    entry = pending.pop(message.reply_to_message.message_id, None)
    if not entry:
        return
    cfg = qb.config()
    if update.effective_user.id not in _reviewers(cfg):
        return
    row_id, card_chat, card_message = entry
    db: Database = context.bot_data["db"]
    row = await qb.get(db, row_id)
    text = " ".join(str(message.text or "").split())
    if not row or row["status"] != "proposed" or not text:
        return
    result = await qb.act(db, row_id, "edit", cfg, text=text)
    if not result["ok"]:
        await message.reply_text(_c("page_no_free_day" if result.get("error") == "no_free_day" else "page_error"))
        return
    moved = result.get("moved")
    if moved:
        row = result["row"]
    names = await _topic_names(db)
    try:
        await context.bot.edit_message_text(
            chat_id=card_chat, message_id=card_message,
            text=_card_text({**row, "text": text}, names, None if moved else "card_state_edited"),
            reply_markup=_card_buttons(row_id) if moved else _undo_button(row_id),
        )
    except Exception as error:  # noqa: BLE001
        logger.debug("question bank card edit after reply skipped: %s", error)
    await message.reply_text(_c("page_slot_moved", day=_day_name(moved[0]), time=moved[1]) if moved else _c("edit_saved"))


_refilling = False


async def _refill(bot, db: Database, count: int | None = None) -> None:
    """Few ready questions left: write a fresh batch of spares (background, may take minutes)."""
    global _refilling
    if _refilling:
        return
    _refilling = True
    try:
        cfg = qb.config()
        today = datetime.now(_TZ).date()
        slots = qb.week_slots(cfg, today)
        week = _c("week_label", start=slots[0][0], end=slots[-1][0]) if slots else ""
        rows = await _build_rows(db, cfg, [], week, today, count=count)
        await _send_spares(bot, _reviewers(cfg), rows)
        await _autofill(db, cfg, count)
    except Exception:  # noqa: BLE001
        logger.exception("question bank refill failed")
    finally:
        _refilling = False


async def _autofill(db: Database, cfg: dict, requested: int | None = None) -> int:
    """Free days in the coming week get a ready question, waiting for the operator's approval."""
    filled = await qb.autofill(db, cfg, datetime.now(_TZ).date(), requested)
    if filled:
        await _push(db, "push_ready", count=len(filled))
    offered = await qb.fill_whatsapp(db, cfg, datetime.now(_TZ).date())
    if offered:
        await _push(db, "push_whatsapp", count=len(offered))
    return len(filled)


async def fill_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Keep the coming days filled, and write more questions before the ready ones run out."""
    cfg = qb.config()
    if not cfg.get("enabled"):
        return
    db: Database = context.bot_data["db"]
    await qb.ensure_schema(db)
    await _autofill(db, cfg)
    if await qb.spare_count(db) < int(cfg.get("min_spares") or 0):
        context.application.create_task(_refill(context.bot, db))


# -------------------------------------------------------------------- jobs ---

async def weekly_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await prepare_week(context.bot, context.bot_data["db"])


async def flag_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Dashboard "prepare now" writes a flag file; the bot owns the work."""
    if os.path.exists(_PREPARE_FLAG):
        with open(_PREPARE_FLAG, encoding="utf-8") as handle:
            kind = handle.read().strip()
        os.unlink(_PREPARE_FLAG)
        if kind.startswith("refill"):
            # "refill" or "refill:N" (the operator asked for N new questions on the page)
            raw = kind.partition(":")[2]
            cap = int(qb.config().get("max_requested") or 0)
            count = min(int(raw), cap) if raw.isdigit() and cap else None
            await _refill(context.bot, context.bot_data["db"], count)
        else:
            await prepare_week(context.bot, context.bot_data["db"], force=True)


async def reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = qb.config()
    db: Database = context.bot_data["db"]
    await qb.ensure_schema(db)
    tomorrow = (datetime.now(_TZ).date() + timedelta(days=1)).isoformat()
    waiting = [r for r in await qb.rows_for_slots(db, ["proposed"], tomorrow) if r["slot_date"] == tomorrow]
    if waiting and not cfg.get("send_if_untouched"):
        await _dm(context.bot, _reviewers(cfg), _c("reminder", count=len(waiting)))
        await _push(db, "push_reminder", count=len(waiting))


async def untouched_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """With send_if_untouched on, a proposed question is approved shortly before its slot."""
    cfg = qb.config()
    if not cfg.get("send_if_untouched"):
        return
    db: Database = context.bot_data["db"]
    await qb.ensure_schema(db)
    now = datetime.now(_TZ)
    for row in await qb.rows_for_slots(db, ["proposed"], now.date().isoformat()):
        try:
            due = datetime.fromisoformat(f"{row['slot_date']}T{row['slot_time']}").replace(tzinfo=_TZ)
        except ValueError:
            continue
        if now >= due - timedelta(minutes=int(cfg.get("untouched_lead_minutes") or 0)):
            await approve(db, row, cfg)


async def questions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = qb.config()
    if not update.effective_user or update.effective_user.id not in _reviewers(cfg):
        return
    if update.effective_chat and update.effective_chat.type != "private":
        return
    await update.effective_message.reply_text(_c("manual_started"))
    context.application.create_task(prepare_week(context.bot, context.bot_data["db"], force=True))


def setup_jobs(app) -> None:
    cfg = qb.config()
    if not cfg.get("enabled") or not app.job_queue:
        return
    jq = app.job_queue
    for name in ("question_bank_weekly", "question_bank_reminder", "question_bank_untouched", "question_bank_flag"):
        for job in jq.get_jobs_by_name(name):
            job.schedule_removal()
    hh, mm = (int(x) for x in str(cfg.get("prepare_time") or "00:00").split(":"))
    jq.run_daily(weekly_job, time=dtime(hh, mm, tzinfo=_TZ), days=(int(cfg.get("prepare_day") or 0) % 7,),
                 name="question_bank_weekly")
    rh, rm = (int(x) for x in str(cfg.get("reminder_time") or "00:00").split(":"))
    jq.run_daily(reminder_job, time=dtime(rh, rm, tzinfo=_TZ), name="question_bank_reminder")
    jq.run_repeating(untouched_job, interval=300, first=120, name="question_bank_untouched")
    jq.run_repeating(flag_job, interval=10, first=15, name="question_bank_flag")
    jq.run_repeating(fill_job, interval=int(qb.config().get("fill_check_minutes") or 30) * 60, first=120,
                     name="question_bank_fill")


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(on_button, pattern=rf"^{_CB}:"))
    if qb.config().get("telegram_review"):
        app.add_handler(CommandHandler("questions", questions_command))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & filters.REPLY & filters.TEXT & ~filters.COMMAND,
                                   on_edit_reply), group=97)
    setup_jobs(app)
