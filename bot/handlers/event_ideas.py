"""Telegram "interested" buttons on the event ideas post (bot/utils/event_ideas.py).
A tap records the person; a second tap takes it back."""
from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import CallbackQueryHandler, ContextTypes

from ..utils import event_ideas
from ..utils.copy import load_copy
from ..utils.helpers import get_display_name

logger = logging.getLogger(__name__)


async def handle_idea_tap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data:
        return
    try:
        idea_id = int(query.data.split("_", 1)[1])
    except (IndexError, ValueError):
        await query.answer()
        return
    user = update.effective_user
    db = context.bot_data["db"]
    result = await event_ideas.toggle_from_telegram(db, idea_id, user.id, get_display_name(user))
    key = {"added": "tg_added", "removed": "tg_removed"}.get(result, "tg_closed")
    await query.answer(load_copy("event_ideas", key))
    msg = query.message
    if msg is not None:
        try:
            await event_ideas.refresh_telegram_post(context.bot, db, msg.chat_id, msg.message_id)
        except Exception as e:
            if "not modified" not in str(e).lower():
                logger.warning("event_ideas: could not refresh the ideas post: %s", e)


def register(app) -> None:
    app.add_handler(CallbackQueryHandler(handle_idea_tap, pattern=r"^idea_\d+$"))
