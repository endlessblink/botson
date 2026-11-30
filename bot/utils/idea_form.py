"""The interest check's own form, and a screenshot that starts one.

The form is a personal, short-lived link like the event form (a long random token), offered
only when the operator asked for a poll in a private chat. It opens filled with whatever he
sent; submitting it is his approval and goes through the same publish / schedule path. The
chat answers keep working: whichever approves first closes the other, so nothing posts twice.

A picture counts as a poll only from the operator, with a caption that asks for one ("סקר על
זה") or right after a poll request that is waiting for its ideas. It is read with the event
picture reader and kept as the idea's cover. Every other picture stays the event-from-picture flow.
"""
from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from .copy import load_copy

logger = logging.getLogger(__name__)


def cfg() -> dict:
    from .idea_chat import chat_cfg

    return chat_cfg().get("form") or {}


def _now():
    from .idea_chat import _now as now

    return now()


def form_url(token: str) -> str | None:
    from .config import PUBLIC_DASHBOARD_URL

    return f"{PUBLIC_DASHBOARD_URL}/p/{token}" if PUBLIC_DASHBOARD_URL else None


async def open_form(db, *, platform: str, user_id: str, ideas: list[dict], at: datetime | None,
                    token: str | None = None) -> str | None:
    """A new form (or the same one, refreshed) holding what the chat preview shows. Returns its token."""
    if not cfg().get("enabled", True):
        return None
    data = json.dumps({"ideas": ideas, "at": at.isoformat() if at else None}, ensure_ascii=False)
    now = _now()
    expires = (now + timedelta(minutes=int(cfg().get("link_minutes", 60)))).isoformat()
    row = await db.get_idea_form(token) if token else None
    if row and row["status"] == "open":
        await db.update_idea_form(token, data=data, expires_at=expires)
        return token
    token = secrets.token_urlsafe(16)
    await db.create_idea_form(token=token, platform=platform, user_id=str(user_id), data=data,
                              created_at=now.isoformat(), expires_at=expires)
    return token


def is_open(row: dict | None) -> bool:
    return bool(row and row["status"] == "open" and row["expires_at"] > _now().isoformat())


async def close(db, token: str | None) -> None:
    if token:
        await db.update_idea_form(token, status="closed")


async def submit(db, token: str, *, ideas: list[dict], mode: str, at: datetime | None, bot_factory) -> dict:
    """The operator sent the form: publish now, or schedule. Only once; the chat preview is closed."""
    from . import idea_chat, idea_schedule

    row = await db.get_idea_form(token)
    if not is_open(row):
        return {"status": "closed", "text": load_copy("idea_form", "closed")}
    if mode not in ("test", "real") or not ideas:
        return {"status": "bad", "text": load_copy("idea_form", "err_ideas")}
    if at is not None:
        checked = idea_schedule._check(at, _now(), idea_schedule.cfg())
        if "error" in checked:
            return {"status": "bad", "text": idea_schedule.error_text(checked)}
        at = checked["at"]
    await db.update_idea_form(token, status="used")  # first, so a second press posts nothing
    pending = await db.get_idea_chat_pending(platform=row["platform"], user_id=row["user_id"])
    if pending and json.loads(pending["data"] or "{}").get("form_token") == token:
        await db.clear_idea_chat_pending(platform=row["platform"], user_id=row["user_id"])
    ideas = ideas[: idea_chat._max()]
    if at:
        await idea_schedule.schedule(db, ideas=ideas, mode=mode, at=at, platform=row["platform"],
                                     user_id=row["user_id"])
        return {"status": "scheduled", "text": load_copy(
            "event_ideas", "chat_scheduled", n=len(ideas), when=idea_schedule.when_text(at),
            where=load_copy("event_ideas", f"chat_where_{mode}"))}
    return {"status": "ok", "text": await idea_chat._publish(bot_factory(), db, ideas, mode)}


# ── a screenshot that starts a poll ──

async def picture_wanted(db, *, platform: str, user_id: str, caption: str) -> bool:
    """The operator's picture is for a poll: its caption asks for one, or a poll request waits for ideas."""
    from . import idea_chat

    if idea_chat.asks_to_start(caption):
        return True
    row = await db.get_idea_chat_pending(platform=platform, user_id=user_id)
    if not row or row["stage"] != "ideas":
        return False
    made = datetime.fromisoformat(row["created_at"])
    return _now() - made <= timedelta(minutes=int(cfg().get("picture_window_minutes", 10)))


def save_cover(picture: bytes, ext: str, media_dir: Path) -> str:
    """Kept as the idea's cover, next to the event covers. Returns the path the ideas store."""
    import time

    covers = media_dir / "covers"
    covers.mkdir(parents=True, exist_ok=True)
    name = f"{int(time.time())}_idea_{secrets.token_hex(4)}.{ext}"
    (covers / name).write_bytes(picture)
    return f"covers/{name}"


def idea_from_fields(fields: dict, *, title_hint: str = "", cover_path: str | None = None,
                     caption: str = "") -> dict | None:
    """The picture reader's form fields as one idea, read the way an event is: title, exact date and
    time, venue and city, the event's own text (his request words and a repeated date taken out)."""
    from .event_ideas import clean_idea
    from .idea_chat import _city_in, clean_description

    place = str(fields.get("location") or "")
    city = _city_in(place) if place else None
    venue = venue_of(place, city)
    online = bool(fields.get("online_link"))
    title = title_hint or str(fields.get("title") or "")
    description = clean_description(str(fields.get("description") or ""), caption=caption,
                                    event_date=fields.get("event_date"), event_time=fields.get("event_time"),
                                    drop=[title, place])
    data, err = clean_idea({"title": title, "event_date": fields.get("event_date"), "event_time": fields.get("event_time"),
                            "city": None if online else city, "place": None if online else venue,
                            "place_type": "online" if online else "in_person",
                            "description": description, "cover_path": cover_path})
    if err:
        return None
    return {k: data[k] for k in ("title", "when_text", "event_date", "event_time", "place", "city", "place_type",
                                 "description", "cover_path")}


def venue_of(location: str, city: str | None) -> str | None:
    """The venue part of a place the reader gave ("בר גיורא, תל אביב" -> "בר גיורא")."""
    from .idea_chat import _city_aliases

    text = str(location or "")
    if city:
        for name in sorted([k for k, v in _city_aliases().items() if v == city] + [city], key=len, reverse=True):
            text = text.replace(name, " ")
    text = " ".join(text.split()).strip(" ,.-")
    prefixes = str(chat_cfg_prefixes())
    if len(text) > 1 and text[-1:] in prefixes and text[-2] == " ":  # a city's prefix letter left behind ("בר גיורא ב")
        text = text[:-2].strip(" ,")
    return text or None


def chat_cfg_prefixes() -> str:
    from .idea_chat import chat_cfg

    return str(chat_cfg().get("word_prefixes") or "")


async def offer_from_picture(db, *, platform: str, user_id: str, picture: bytes, ext: str, caption: str,
                             media_dir: Path, codex_bin: str) -> dict:
    """Read the picture, keep it as the cover, and show the same preview (with the form link)."""
    from dashboard import event_picture

    from . import idea_chat, idea_schedule

    cover = save_cover(picture, ext, media_dir)
    fields = await event_picture.read_event_picture(picture, ext, codex_bin=codex_bin, caption=caption)
    head, _body = idea_chat._parts(caption) if caption else ("", "")
    topic = idea_chat._topic(head)
    if topic.lower() in {str(w).lower() for w in cfg().get("topic_ignore") or []}:
        topic = ""
    idea = idea_from_fields(fields, title_hint=topic, cover_path=cover, caption=caption)
    pending = await db.get_idea_chat_pending(platform=platform, user_id=user_id)
    at = None
    if pending and pending["stage"] == "ideas":
        data = json.loads(pending["data"] or "{}")
        at = datetime.fromisoformat(data["at"]) if data.get("at") else None
        await db.clear_idea_chat_pending(platform=platform, user_id=user_id)
    when = idea_schedule.parse(idea_chat._request_head(caption), _now()) if caption else None
    if when and "error" not in when:
        at = when["at"]
    if not idea:
        return {"status": "reply", "text": load_copy("idea_form", "picture_unreadable")}
    return await idea_chat._offer(db, platform, user_id, [idea], at=at)
