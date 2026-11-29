"""The operator starts an interest check by chatting with a bot in private (Telegram with
Botson, WhatsApp through Botty), the way events are created.

"סקר עניין: הליכה בגורדון ביום שישי, ערב משחקי קופסה, טיול לירושלים" -> a numbered preview of
exactly what will be posted -> his answer (test groups / real groups / cancel) -> the ideas are
saved as open ideas and published through the interest check's own publish path. Nothing is
saved or posted before he answers, the question expires, and only his own answer counts.
He can also ask for the current results. Recognising is by word combinations from config,
never an AI call. The caller decides who is the operator; everyone else never gets here.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta

from .copy import load_copy
from .event_ideas import cfg as ideas_cfg
from .event_ideas import clean_idea, place_text

logger = logging.getLogger(__name__)

MODES = ("test", "real")
_SEPARATOR = re.compile(r"[:\-–—]")
_BULLET = re.compile(r"^\s*(?:\d{1,2}\s*[.)\-]|[-*•·])\s*")
_DATE = re.compile(r"(?<!\d)\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?(?!\d)")
NOT_OURS = {"status": "not_ours"}


def chat_cfg() -> dict:
    return ideas_cfg().get("chat") or {}


def _has(low: str, words) -> bool:
    """A phrase of several words anywhere; a single word only as a whole word, or after one of
    the configured one-letter prefixes (so "עניין" is found in "לעניין" but not in "מעניין")."""
    tokens = set(re.findall(r"\w+", low))
    prefixes = str(chat_cfg().get("word_prefixes") or "")
    for w in (str(w).strip().lower() for w in words or []):
        if not w:
            continue
        if " " in w:
            if w in low:
                return True
        elif w in tokens or any(p + w in tokens for p in prefixes):
            return True
    return False


def _now():
    from .shared_events import _israel_now

    return _israel_now()


# ── recognising ──

def asks_to_start(text: str | None) -> bool:
    """A short form ("סקר עניין"), or a checking word together with an interest word."""
    c, low = chat_cfg(), str(text or "").lower()
    return _has(low, c.get("start_words")) or (_has(low, c.get("check_words")) and _has(low, c.get("interest_words")))


def asks_for_results(text: str | None) -> bool:
    c, low = chat_cfg(), str(text or "").lower()
    return _has(low, c.get("results_words")) or (_has(low, c.get("results_ask_words")) and _has(low, c.get("interest_words")))


def answer_of(text: str | None) -> str | None:
    """'test' / 'real' / 'cancel' when the whole reply is one of the configured answer words."""
    reply = re.sub(r"[\s.!?,]+", " ", str(text or "")).strip().lower()
    for key, words in (chat_cfg().get("answer_words") or {}).items():
        if any(reply == str(w).strip().lower() for w in words or []):
            return key
    return None


# ── splitting the ideas ──

def _ideas_part(text: str) -> str:
    """What follows the request: after the first ':' or dash, or the lines after the first."""
    text = str(text or "").strip()
    first, _, rest = text.partition("\n")
    m = _SEPARATOR.search(first)
    if m and asks_to_start(first[: m.start()]):
        return (first[m.end():] + ("\n" + rest if rest else "")).strip()
    if rest and asks_to_start(first):
        return rest.strip()
    return ""


def _one(item: str) -> dict | None:
    item = _BULLET.sub("", item).strip(" \t.,;")
    if not item:
        return None
    c, when, city = chat_cfg(), None, None
    for phrase in sorted(c.get("when_words") or [], key=len, reverse=True):
        at = item.find(phrase)
        if at >= 0:
            when, item = phrase, (item[:at] + item[at + len(phrase):])
            break
    if not when and (m := _DATE.search(item)):
        when, item = m.group(0), item[:m.start()] + item[m.end():]
    item = " ".join(item.split()).strip(" ,.;")
    for name in sorted(c.get("cities") or [], key=len, reverse=True):
        for pre in c.get("city_prefixes") or [", "]:
            if item.endswith(pre + name) and len(item) > len(pre + name):
                city, item = name, item[: -len(pre + name)].strip(" ,")
                break
        if city:
            break
    fields, err = clean_idea({"title": item, "when_text": when, "city": city})
    return None if err else {k: fields[k] for k in ("title", "when_text", "city", "place_type")}


def split_ideas(body: str) -> list[dict]:
    """Ideas from lines, or from commas / ';' / '|' on one line. Each: title, optional when and city."""
    lines = [ln for ln in str(body or "").splitlines() if ln.strip()]
    items = lines if len(lines) > 1 else re.split(r"[,;|]", lines[0]) if lines else []
    out = []
    for raw in items:
        idea = _one(raw)
        if idea and idea["title"] not in {i["title"] for i in out}:
            out.append(idea)
    return out


def ideas_in_request(text: str) -> list[dict]:
    return split_ideas(_ideas_part(text))


# ── the preview and the answer ──

def _max() -> int:
    from .event_ideas import _limit
    from .whatsapp_sender import POLL_MAX_OPTIONS

    return min(_limit("max_published", 10), POLL_MAX_OPTIONS)


def preview(ideas: list[dict], dropped: int = 0) -> str:
    """Exactly the group post (the same builder the publish uses), then the question."""
    from .event_ideas import post_text

    parts = [load_copy("event_ideas", "chat_preview_intro"), "", post_text(ideas)]
    if dropped:
        parts += ["", load_copy("event_ideas", "chat_too_many", n=_max(), dropped=dropped)]
    parts += ["", load_copy("event_ideas", "chat_where")]
    return "\n".join(parts)


def buttons() -> list[tuple[str, str]]:
    """(label, answer) for Telegram's buttons."""
    return [(load_copy("event_ideas", f"chat_button_{k}"), k) for k in ("test", "real", "cancel")]


def _fresh(row: dict | None) -> bool:
    if not row:
        return False
    try:
        made = datetime.fromisoformat(row["created_at"])
    except (KeyError, ValueError):
        return False
    return _now() - made <= timedelta(minutes=int(chat_cfg().get("expire_minutes", 30)))


def events_page_url() -> str | None:
    from .config import PUBLIC_DASHBOARD_URL

    return f"{PUBLIC_DASHBOARD_URL}/events#ideas-card" if PUBLIC_DASHBOARD_URL else None


async def results_text(db) -> str:
    """Who is interested in what, from the same summary the Events page shows."""
    from .event_ideas import summary

    rows = [r for r in await summary(db) if r["status"] == "open"]
    if not rows:
        return load_copy("event_ideas", "chat_results_none")
    lines = [load_copy("event_ideas", "chat_results_intro"), ""]
    for i, r in enumerate(rows, 1):
        names = [n for src in r["names"].values() for n in src if n]
        details = "".join(load_copy("event_ideas", "post_detail", text=t) for t in (r.get("when_text"), r.get("place")) if t)
        lines.append(load_copy("event_ideas", "chat_results_line", n=i, title=r["title"], details=details,
                               total=r["total"], names=", ".join(names) or load_copy("event_ideas", "chat_results_nobody")))
    url = events_page_url()
    if url:
        lines += ["", load_copy("event_ideas", "chat_results_link", url=url)]
    return "\n".join(lines)


async def _publish(bot, db, ideas: list[dict], mode: str) -> str:
    from .event_ideas import publish

    saved = []
    for idea in ideas:
        idea_id = await db.create_event_idea(**idea)
        saved.append(await db.get_event_idea(idea_id))
    r = await publish(bot, db, mode, ideas=saved)
    key = {"ok": "chat_published", "partial": "chat_published_partial"}.get(r.get("status"), "chat_publish_failed")
    where = load_copy("event_ideas", f"chat_where_{mode}")
    text = load_copy("event_ideas", key, n=len(saved), where=where)
    url = events_page_url()
    if url and r.get("status") in ("ok", "partial"):
        text += "\n" + load_copy("event_ideas", "chat_results_link", url=url)
    return text


# ── one message from the operator ──

async def handle(db, *, platform: str, user_id: str, text: str, bot_factory) -> dict:
    """The caller has checked this is the operator, in a private chat. Returns NOT_OURS (carry on as
    before) or {"status": "reply", "text", "buttons"?}. bot_factory() gives the Telegram bot to post with."""
    if not chat_cfg().get("enabled", True):
        return NOT_OURS
    row = await db.get_idea_chat_pending(platform=platform, user_id=user_id)
    answer = answer_of(text)
    if row and not _fresh(row):
        await db.clear_idea_chat_pending(platform=platform, user_id=user_id)
        if answer:
            return {"status": "reply", "text": load_copy("event_ideas", "chat_expired")}
        row = None
    if row and row["stage"] == "confirm" and not answer and asks_to_start(text):
        row = None  # a new request replaces the waiting preview
    if row and row["stage"] == "confirm":
        if answer == "cancel":
            await db.clear_idea_chat_pending(platform=platform, user_id=user_id)
            return {"status": "reply", "text": load_copy("event_ideas", "chat_cancelled")}
        if answer in MODES:
            # Taken off first, so a second tap or a repeated message never posts twice.
            if not await db.clear_idea_chat_pending(platform=platform, user_id=user_id):
                return NOT_OURS
            ideas = json.loads(row["data"])["ideas"]
            return {"status": "reply", "text": await _publish(bot_factory(), db, ideas, answer)}
        if len(str(text or "").split()) <= int(chat_cfg().get("hint_max_words", 3)):
            return {"status": "reply", "text": load_copy("event_ideas", "chat_answer_hint"), "buttons": buttons()}
        return NOT_OURS  # a real message about something else; the question keeps waiting
    if row and row["stage"] == "ideas":
        await db.clear_idea_chat_pending(platform=platform, user_id=user_id)
        return await _offer(db, platform, user_id, split_ideas(text))
    if asks_for_results(text) and not asks_to_start(text):
        return {"status": "reply", "text": await results_text(db)}
    if not asks_to_start(text):
        return NOT_OURS
    ideas = ideas_in_request(text)
    if not ideas:
        await db.set_idea_chat_pending(platform=platform, user_id=user_id, stage="ideas", data="{}",
                                       created_at=_now().isoformat())
        return {"status": "reply", "text": load_copy("event_ideas", "chat_ask_ideas")}
    return await _offer(db, platform, user_id, ideas)


async def _offer(db, platform: str, user_id: str, ideas: list[dict]) -> dict:
    if not ideas:  # asked once already: no second round
        return {"status": "reply", "text": load_copy("event_ideas", "chat_no_ideas")}
    keep, dropped = ideas[: _max()], max(0, len(ideas) - _max())
    await db.set_idea_chat_pending(platform=platform, user_id=user_id, stage="confirm",
                                   data=json.dumps({"ideas": keep}, ensure_ascii=False), created_at=_now().isoformat())
    return {"status": "reply", "text": preview(keep, dropped), "buttons": buttons()}


async def answer_button(db, *, platform: str, user_id: str, mode: str, bot_factory) -> str:
    """A Telegram button press: the same rules as a typed answer, for this user's own question only."""
    words = (chat_cfg().get("answer_words") or {}).get(mode) or [mode]
    r = await handle(db, platform=platform, user_id=user_id, text=str(words[0]), bot_factory=bot_factory)
    return r.get("text") if r.get("status") == "reply" else load_copy("event_ideas", "chat_expired")


__all__ = ["asks_to_start", "asks_for_results", "answer_of", "split_ideas", "ideas_in_request", "preview",
           "results_text", "handle", "answer_button", "place_text"]
