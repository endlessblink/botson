"""What the phone app's events screen shows, and what its buttons do.

Two lists: members' requests that still wait for the operator, and events that are out
and have not happened yet (with sign-up counts). Publishing itself is shared_events.py;
this module only adds editing a waiting request, cancelling a published event, and the
phone notification. All wording comes from config/copy/phone_events.yaml.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta

from .copy import load_copy

logger = logging.getLogger(__name__)

COPY = "phone_events"
EDITABLE = ("title", "event_date", "event_time", "location", "description", "link", "organizer", "online_link")


def day_label(iso: str | None, today: date) -> str:
    try:
        day = date.fromisoformat(str(iso or ""))
    except ValueError:
        return str(iso or "")
    if day == today:
        return load_copy(COPY, "today")
    if day == today + timedelta(days=1):
        return load_copy(COPY, "tomorrow")
    names = load_copy(COPY, "day_names")
    name = names[(day.weekday() + 1) % 7] if isinstance(names, list) and len(names) == 7 else ""
    return f"{name} {day.day}.{day.month}".strip()


def started(item: dict, now: datetime) -> bool:
    """Its hour has come. With no hour known, it counts as ahead until its day is over."""
    day = str(item.get("event_date") or "")
    hour = str(item.get("event_time") or "").zfill(5)
    if day != now.date().isoformat():
        return day < now.date().isoformat()
    return len(hour) == 5 and hour[2] == ":" and hour <= now.strftime("%H:%M")


async def build(db, now: datetime) -> dict:
    """{'requests': [...], 'published': [...]}, soonest first, as of `now` (Israel time).
    Whatever already started is left out: nothing to publish or cancel any more."""
    from .event_place import ONLINE, normalize, place_label

    today = now.date()
    requests = []
    for r in await db.list_event_requests(status="submitted"):
        if started(r, now):
            continue
        place = normalize({"place_type": r.get("place_type"), "online_link": r.get("online_link"),
                           "location": r.get("location")})
        requests.append({
            "ref": f"r{r['id']}", "id": r["id"], "online": place["place_type"] == ONLINE,
            "day": day_label(r["event_date"], today),
            "where": place_label(place["place_type"], place["online_link"], place["location"]),
            "cover": f"/media/{r['cover_path']}" if r.get("cover_path") else "",
            "by": r.get("requester_name") or "",
            **{k: r.get(k) or "" for k in EDITABLE},
        })
    requests.sort(key=lambda r: (r["event_date"], r["event_time"]))

    published = []
    for e in await db.get_published_events(int(os.getenv("GROUP_ID", "0") or 0)):
        if started(e, now):
            continue
        telegram = await db.get_event_voters(e["id"])
        whatsapp = await db.get_event_whatsapp_counts(e["id"])
        published.append({
            "id": e["id"], "title": e["title"], "day": day_label(e["event_date"], today),
            "num": date.fromisoformat(e["event_date"]).day, "time": e.get("event_time") or "",
            "where": e.get("location") or "",
            "yes": len(telegram["yes"]) + whatsapp["yes"], "maybe": len(telegram["maybe"]) + whatsapp["maybe"],
        })
    return {"requests": requests, "published": published}


async def edit_request(db, request_id: int, data: dict) -> tuple[str, dict]:
    """Save the operator's changes to a waiting request: ('ok' | 'already_decided' | 'invalid', errors).
    Same checks as the member's own form; nothing is published here."""
    from .shared_events import clean_form_fields

    req = await db.get_event_request(request_id=request_id)
    if not req or req["status"] != "submitted":
        return "already_decided", {}
    merged = {**req, **{k: data[k] for k in EDITABLE if k in data}}
    fields, errors = clean_form_fields(merged)
    if errors:
        return "invalid", errors
    saved = await db.update_event_request(
        request_id, expect_status="submitted", title=fields["title"], event_date=fields["event_date"],
        event_time=fields["event_time"], place_type=fields["place_type"], location=fields["location"] or None,
        description=fields["description"] or None, link=fields["link"] or None,
        organizer=fields["organizer"] or None, online_link=fields["online_link"] or None)
    return ("ok" if saved else "already_decided"), {}


async def cancel_event(bot, db, event_id: int, *, tell: bool, today: date) -> dict:
    """Take a published event down and, when asked, say so once in each group it went to."""
    from . import whatsapp_sender
    from .topic_guard import safe_send

    event = await db.get_event(event_id)
    if not event:
        return {"status": "not_found"}
    await db.delete_event(event_id)
    chat_id = event.get("tg_chat_id") or int(os.getenv("GROUP_ID", "0") or 0)
    if event.get("message_id") and chat_id:
        try:  # nobody can sign up to a cancelled event
            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=event["message_id"], reply_markup=None)
        except Exception:
            logger.warning("phone_events: could not remove the sign-up buttons of event %s", event_id, exc_info=True)
    if not tell:
        return {"status": "ok"}
    text = load_copy(COPY, "cancel_notice", title=event["title"], day=day_label(event["event_date"], today))
    failed = []
    if event.get("message_id") and chat_id:
        try:
            await safe_send(bot, db, "send_message", chat_id=chat_id, text=text,
                            message_thread_id=event.get("topic_id"), reply_to_message_id=event["message_id"],
                            allow_sending_without_reply=True)
        except Exception:
            logger.exception("phone_events: Telegram cancel notice failed for event %s", event_id)
            failed.append("telegram")
    if event.get("wa_target"):
        try:
            await whatsapp_sender.send_text(whatsapp_sender.resolve_chat_id(event["wa_target"]), text)
        except Exception:
            logger.exception("phone_events: WhatsApp cancel notice failed for event %s", event_id)
            failed.append("whatsapp")
    return {"status": "partial" if failed else "ok", "failed": failed}


async def notify_request(db, req: dict, today: date) -> int:
    """Phone notification for a new request; a tap opens its card."""
    from . import web_push

    return await web_push.notify(
        db, load_copy(COPY, "push_title"),
        load_copy(COPY, "push_request", name=req.get("requester_name") or load_copy(COPY, "push_unknown_name"),
                  title=req.get("title") or "", day=day_label(req.get("event_date"), today)),
        f"/questions#waiting/r{req['id']}")
