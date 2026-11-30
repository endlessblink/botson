"""An interest check is shown and sent exactly like an event, through the event's own code.

Each idea is the event card (shared_events.format_card / telegram_card), sent the way an event is
sent: the picture with the card as its caption, or the card as text when it is too long or there
is no picture (shared_events.send_card_to_whatsapp, calendar.send_message_with_optional_cover).
On WhatsApp the poll follows as its own message. The operator's private preview is sent the same
way to his own chat, then one short line (where to send, the form link) with no link preview.
"""
from __future__ import annotations

import logging

from .copy import load_copy

logger = logging.getLogger(__name__)


def card_fields(idea: dict) -> dict:
    """The event card's fields for an idea: title, date with its weekday (or the "when" as written),
    place and city, the description."""
    online = idea.get("place_type") == "online"
    location = (load_copy("member_events", "place_online") if online
                else ", ".join(p for p in (idea.get("place"), idea.get("city")) if p) or None)
    return dict(title=idea["title"], description=idea.get("description"), event_date=idea.get("event_date"),
                event_time=idea.get("event_time"), location=location, link=None, by=None, organizer=None,
                online=online, online_link=None,
                when_text=None if idea.get("event_date") else idea.get("when_text"))


def whatsapp_card(idea: dict) -> str:
    from .shared_events import format_card

    return format_card(**card_fields(idea))


def telegram_card(idea: dict) -> tuple[str, list[dict]]:
    from .shared_events import telegram_card as event_telegram_card

    return event_telegram_card(**card_fields(idea))


def _cover_url(idea: dict) -> str | None:
    from ..handlers.calendar import _media_dir
    from .shared_events import _media_url

    path = str(idea.get("cover_path") or "")
    if not path.startswith("covers/") or ".." in path or not (_media_dir() / path).exists():
        return None
    return _media_url(path)


async def send_whatsapp_cards(chat_id: str, ideas: list[dict]) -> None:
    from .shared_events import send_card_to_whatsapp

    for idea in ideas:
        await send_card_to_whatsapp(chat_id, whatsapp_card(idea), _cover_url(idea))


async def send_telegram_card(bot, db, chat_id: int, idea: dict, *, topic: int | None = None, markup=None):
    from ..handlers.calendar import send_message_with_optional_cover
    from .shared_events import card_entities

    text, links = telegram_card(idea)
    cover = str(idea.get("cover_path") or "")
    return await send_message_with_optional_cover(
        bot, db=db, chat_id=chat_id, text=text, message_thread_id=topic,
        cover_path=cover if cover.startswith("covers/") and ".." not in cover else None,
        entities=card_entities(links, text), reply_markup=markup)


# ── the operator's private preview ──

async def render_whatsapp(chat_id: str, preview: dict) -> None:
    """In his private WhatsApp chat: the cards as the group will get them, the real poll, one line."""
    from . import whatsapp_sender

    await send_whatsapp_cards(chat_id, preview["ideas"])
    poll = preview["poll"]
    await whatsapp_sender.send_poll(chat_id, poll["question"], poll["options"], multiple=poll["multiple"])
    await whatsapp_sender.send_text(chat_id, preview["line"], link_preview=False)


async def render_telegram(bot, db, chat_id: int, preview: dict, markup=None) -> None:
    """In his private Telegram chat: the cards as the group will get them, then the line with the answers."""
    for idea in preview["ideas"]:
        await send_telegram_card(bot, db, chat_id, idea)
    await bot.send_message(chat_id=chat_id, text=preview["line"], reply_markup=markup, disable_web_page_preview=True)
