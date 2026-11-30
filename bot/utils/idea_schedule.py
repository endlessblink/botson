"""When an interest check started in chat should go out: "מחר ב12", "ביום שישי ב-10:00",
"היום ב20:30", "בעוד שעתיים", "3.12 ב-12". Read by rules from config (Israel time, no AI).

A scheduled check is a scheduled_messages row (message_type "idea_check") that the calendar
dispatcher picks up like any other row, so it survives restarts. It is marked "sending" before
anything is posted, so it can only ever go out once.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .copy import load_copy, load_copy_block

logger = logging.getLogger(__name__)

IL = ZoneInfo("Asia/Jerusalem")
MESSAGE_TYPE = "idea_check"
_DATE = re.compile(r"(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?(?!\d)")
_CLOCK = re.compile(r"(?<![\d./])([01]?\d|2[0-3]):([0-5]\d)(?!\d)")


def cfg() -> dict:
    from .idea_chat import chat_cfg

    return chat_cfg().get("schedule") or {}


def _alt(words) -> str:
    return "|".join(re.escape(str(w)) for w in sorted(words or [], key=len, reverse=True) if str(w))


def parse(text: str | None, now: datetime, keep_day=None) -> dict | None:
    """{"at": datetime} or {"error": copy key}; None when the text names no time at all."""
    c, s = cfg(), " ".join(str(text or "").split())
    if not s:
        return None
    rel = _relative(s, c, now)
    if rel is not None:
        return _check(rel, now, c)
    day = None
    if m := _DATE.search(s):
        try:
            year = int(m[3]) if m[3] else now.year
            year += 2000 if year < 100 else 0
            day = datetime(year, int(m[2]), int(m[1]), tzinfo=IL).date()
        except ValueError:
            return {"error": "chat_when_bad"}
        s = s[:m.start()] + " " + s[m.end():]
    if day is None:
        for word, offset in sorted((c.get("day_offsets") or {}).items(), key=lambda kv: -len(kv[0])):
            if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", s):
                day = (now + timedelta(days=int(offset))).date()
                s = s.replace(word, " ", 1)
                break
    weekday = None
    if day is None:
        names = c.get("weekdays") or {}
        pre = _alt(c.get("weekday_prefixes"))
        if names and pre and (m := re.search(rf"(?:{pre})({_alt(names)})(?!\w)", s)):
            weekday = int(names[m[1]])
            s = s[:m.start()] + " " + s[m.end():]
    hour = minute = None
    if m := _CLOCK.search(s):
        hour, minute = int(m[1]), int(m[2])
    else:
        pre = _alt(c.get("hour_prefixes"))
        if pre and (m := re.search(rf"(?:{pre})([01]?\d|2[0-3])(?![\d:])", s)):
            hour, minute = int(m[1]), 0
    if hour is None:
        return {"error": "chat_when_need_hour"} if (day or weekday is not None) else None
    given = day is not None or weekday is not None
    if keep_day is not None and not given:  # "תשנה ל-14": same day, new hour
        day = keep_day
    if weekday is not None:
        ahead = (weekday - now.weekday()) % 7
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=ahead)
        if at <= now:
            at += timedelta(days=7)
        return _check(at, now, c)
    day = day or now.date()
    return _check(datetime(day.year, day.month, day.day, hour, minute, tzinfo=IL), now, c)


def _relative(s: str, c: dict, now: datetime) -> datetime | None:
    words = _alt(c.get("in_words"))
    if not words or not (m := re.search(rf"(?:{words})\s+(.+)", s)):
        return None
    rest = m[1]
    for phrase, minutes in sorted((c.get("fixed_spans") or {}).items(), key=lambda kv: -len(kv[0])):
        if rest.startswith(phrase):
            return now + timedelta(minutes=int(minutes))
    n = re.match(r"(\d{1,3})\s*(\S+)", rest)
    if not n:
        return None
    for unit, minutes in (c.get("units") or {}).items():
        if n[2].startswith(str(unit)):
            return now + timedelta(minutes=int(n[1]) * int(minutes))
    return None


def _check(at: datetime, now: datetime, c: dict) -> dict:
    if at <= now + timedelta(minutes=int(c.get("min_minutes_ahead", 2))):
        return {"error": "chat_when_past"}
    if at > now + timedelta(days=int(c.get("max_days_ahead", 14))):
        return {"error": "chat_when_too_far", "days": int(c.get("max_days_ahead", 14))}
    return {"at": at.replace(second=0, microsecond=0)}


def error_text(result: dict) -> str:
    return load_copy("event_ideas", result["error"], days=result.get("days", ""))


def when_text(at: datetime) -> str:
    names = (load_copy_block("member_events", default={}) or {}).get("day_names") or []
    day = names[(at.weekday() + 1) % 7] if len(names) == 7 else ""
    return load_copy("event_ideas", "chat_when_format", day=day, date=f"{at.day}.{at.month}",
                     time=at.strftime("%H:%M"))


# ── the scheduled row ──

def _cards_text(ideas: list[dict]) -> str:
    """What the row shows in the calendar: the same cards the group will get."""
    from .idea_post import whatsapp_card

    return "\n\n".join(whatsapp_card(i) for i in ideas)



async def schedule(db, *, ideas: list[dict], mode: str, at: datetime, platform: str, user_id: str) -> int:

    return await db.create_scheduled_message(
        text=_cards_text(ideas), message_type=MESSAGE_TYPE, channel_topic_id=None,
        target_group="test" if mode == "test" else "main",
        scheduled_date=at.strftime("%Y-%m-%d"), scheduled_time=at.strftime("%H:%M"), created_by="idea_chat",
        poll_options=json.dumps({"ideas": ideas, "mode": mode, "platform": platform, "user_id": str(user_id)},
                                ensure_ascii=False))


async def pending(db) -> list[dict]:
    rows = [r for r in await db.list_scheduled_by_type(MESSAGE_TYPE) if r["status"] in ("scheduled", "draft")]
    out = []
    for r in rows:
        data = json.loads(r.get("poll_options") or "{}")
        at = datetime.strptime(f"{r['scheduled_date']} {r['scheduled_time'][:5]}", "%Y-%m-%d %H:%M").replace(tzinfo=IL)
        out.append({"id": r["id"], "at": at, "when": when_text(at), "mode": data.get("mode"),
                    "held": r["status"] == "draft", "ideas": data.get("ideas") or [],
                    "titles": [i["title"] for i in data.get("ideas") or []],
                    "lines": "\n".join(idea_line(i) for i in data.get("ideas") or []),
                    "local": at.strftime("%Y-%m-%dT%H:%M")})
    return sorted(out, key=lambda r: r["at"])


def idea_line(idea: dict) -> str:
    """One idea as a line the idea reader understands again (for editing)."""
    from .copy import load_copy as _lc

    return "".join([idea["title"], f" {idea['when_text']}" if idea.get("when_text") else "",
                    _lc("event_ideas", "edit_city_sep", city=idea["city"]) if idea.get("city") else ""])


async def update(db, row_id: int, *, ideas: list[dict], mode: str, at: datetime, status: str = "scheduled") -> bool:
    """New content / time for a check that has not gone out yet; status "draft" holds it back."""

    row = await db.get_scheduled_message(int(row_id))
    if not row or row.get("message_type") != MESSAGE_TYPE or row.get("status") not in ("scheduled", "draft"):
        return False
    data = {**json.loads(row.get("poll_options") or "{}"), "ideas": ideas, "mode": mode}
    await db.update_scheduled_message(int(row_id), text=_cards_text(ideas), status=status,
                                      target_group="test" if mode == "test" else "main",
                                      scheduled_date=at.strftime("%Y-%m-%d"), scheduled_time=at.strftime("%H:%M"),
                                      poll_options=json.dumps(data, ensure_ascii=False))
    return True


async def hold(db, row_id: int) -> None:
    await db.update_scheduled_message(int(row_id), status="draft")


async def recently_sent(db, now: datetime) -> bool:
    hours = int(cfg().get("after_sent_hours", 48))
    for r in await db.list_scheduled_by_type(MESSAGE_TYPE):
        if r["status"] == "sent" and r.get("sent_at"):
            try:
                sent = datetime.fromisoformat(str(r["sent_at"])).replace(tzinfo=IL)
            except ValueError:
                continue
            if now - sent <= timedelta(hours=hours):
                return True
    return False


async def cancel(db, row_id: int) -> bool:
    row = await db.get_scheduled_message(int(row_id))
    if not row or row.get("message_type") != MESSAGE_TYPE or row.get("status") not in ("scheduled", "draft"):
        return False
    await db.update_scheduled_message(int(row_id), status="cancelled")
    return True


async def run(bot, db, msg: dict, now: datetime) -> None:
    """The dispatcher reached a scheduled check (already claimed): post it once, then tell him."""
    from .event_ideas import publish
    from .idea_chat import events_page_url

    await db.update_scheduled_message(int(msg["id"]), status="sending")  # never picked up again
    data = json.loads(msg.get("poll_options") or "{}")
    mode = data.get("mode") if data.get("mode") in ("test", "real") else "test"
    where = load_copy("event_ideas", f"chat_where_{mode}")
    at = datetime.strptime(f"{msg['scheduled_date']} {msg['scheduled_time'][:5]}", "%Y-%m-%d %H:%M").replace(tzinfo=IL)
    late = (now - at).total_seconds() / 60
    if late > int(cfg().get("late_minutes", 30)):
        await db.mark_message_failed(int(msg["id"]), f"idea_check late {int(late)} min")
        await _tell(bot, data, load_copy("event_ideas", "chat_scheduled_late", when=when_text(at)))
        return
    try:
        saved = []
        for idea in data.get("ideas") or []:
            saved.append(await db.get_event_idea(await db.create_event_idea(**idea)))
        r = await publish(bot, db, mode, ideas=saved)
    except Exception as exc:
        logger.exception("idea_schedule: publish failed")
        r = {"status": "failed", "error": type(exc).__name__}
    if r.get("status") in ("ok", "partial"):
        await db.mark_message_sent(int(msg["id"]), 0)
        key = "chat_published" if r["status"] == "ok" else "chat_published_partial"
        text = load_copy("event_ideas", key, n=len(saved), where=where)
        url = events_page_url()
        if url:
            text += "\n" + load_copy("event_ideas", "chat_results_link", url=url)
    else:
        await db.mark_message_failed(int(msg["id"]), f"idea_check {r.get('status')}")
        text = load_copy("event_ideas", "chat_scheduled_failed", when=when_text(at))
    await _tell(bot, data, text)


async def _tell(bot, data: dict, text: str) -> None:
    """A private message to the operator, on the platform he scheduled it from."""
    try:
        if data.get("platform") == "telegram":
            await bot.send_message(chat_id=int(data["user_id"]), text=text, disable_web_page_preview=True)
        elif data.get("platform") == "whatsapp":
            from . import whatsapp_sender

            await whatsapp_sender.send_text(str(data["user_id"]), text)
    except Exception:
        logger.warning("idea_schedule: could not tell the operator", exc_info=True)
