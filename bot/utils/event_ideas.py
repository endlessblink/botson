"""Interest check: event ideas the operator is only considering.

- The operator adds ideas on the Events page (title, rough "when", city or online, a few words,
  optional picture and link) and closes them when decided.
- The public page (/welcome#ideas) lists the open ideas with an "interested" button and a count.
  The public page shows counts only, never names, and the same privacy rules as the events
  (city only, no addresses, chat / map / meeting links never public).
- The groups hear about the ideas only when the operator presses publish (real or test groups,
  the member events' switch): Telegram gets one post with an "interested" button per idea
  (a second tap takes it back), WhatsApp gets one text with the site link and one poll that
  allows several answers.
- Interest is kept per source: telegram (user id), whatsapp (voter id), site (a browser token).
  The same person on the same platform counts once, however many posts they answer.

Settings: `event_ideas`; wording: `copy.event_ideas`.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import time
from collections import defaultdict, deque

from .copy import load_copy

logger = logging.getLogger(__name__)

SOURCES = ("telegram", "whatsapp", "site")
IN_PERSON, ONLINE = "in_person", "online"
COOKIE = "idea_voter"


def cfg() -> dict:
    from .config import settings_shared

    return (settings_shared() or {}).get("event_ideas") or {}


def _limit(key: str, default: int) -> int:
    try:
        return max(1, int(cfg().get(key, default)))
    except (TypeError, ValueError):
        return default


def _clip(text, key: str, default: int) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[: _limit(key, default)].strip()


# ── the operator's ideas ──

def clean_idea(data: dict) -> tuple[dict, str | None]:
    """The idea's fields made safe and short; the second value is a copy key of the error, if any."""
    place = IN_PERSON if str(data.get("place_type") or "") != ONLINE else ONLINE
    fields = {
        "title": _clip(data.get("title"), "title_max_chars", 80),
        "when_text": _clip(data.get("when_text"), "when_max_chars", 40) or None,
        "place_type": place,
        "city": (_clip(data.get("city"), "city_max_chars", 40) or None) if place == IN_PERSON else None,
        "description": str(data.get("description") or "").strip()[: _limit("description_max_chars", 300)] or None,
        "cover_path": str(data.get("cover_path") or "").strip() or None,
        "link": str(data.get("link") or "").strip() or None,
    }
    if fields["cover_path"] and (fields["cover_path"].startswith("/") or ".." in fields["cover_path"]):
        fields["cover_path"] = None
    if fields["link"] and not re.fullmatch(r"https?://\S+", fields["link"]):
        fields["link"] = None
    return fields, (None if fields["title"] else "err_title")


# ── names typed on the site ──

_NAME_MARKS = "".join(map(chr, (0x5F3, 0x5F4, 0x5BE)))  # geresh, gershayim, maqaf (allowed in names)
_NAME_OK = re.compile(r"[^\w\s'\".\-" + _NAME_MARKS + "]", re.UNICODE)


def clean_name(raw) -> str | None:
    """A short plain-text name, or None when nothing usable is left (links and markup are refused)."""
    text = str(raw or "")
    if re.search(r"https?:|www\.|[<>@/\\]", text, re.IGNORECASE):
        return None
    text = _NAME_OK.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()[: _limit("name_max_chars", 30)].strip()
    return text if re.search(r"\w", text) else None


_hits: dict[str, deque] = defaultdict(deque)


def rate_ok(address: str, *, now: float | None = None) -> bool:
    """At most `site_rate_limit_per_hour` site answers from one address in the last hour."""
    now = time.monotonic() if now is None else now
    q = _hits[address or "?"]
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= _limit("site_rate_limit_per_hour", 20):
        return False
    q.append(now)
    return True


def new_browser_token() -> str:
    return secrets.token_urlsafe(18)


def valid_browser_token(token: str | None) -> bool:
    return bool(token) and bool(re.fullmatch(r"[A-Za-z0-9_-]{16,64}", str(token)))


# ── what readers see ──

def place_text(idea: dict) -> str | None:
    if idea.get("place_type") == ONLINE:
        return load_copy("event_ideas", "online")
    from .community_page import public_place

    return public_place(idea.get("city"))


def count_text(n: int) -> str:
    if n <= 0:
        return load_copy("event_ideas", "count_zero")
    if n == 1:
        return load_copy("event_ideas", "count_one")
    return load_copy("event_ideas", "count", n=n)


async def public_ideas(db, *, answered: set[int] | frozenset = frozenset()) -> list[dict]:
    """Open ideas as the public page shows them: no names, no addresses, no chat or meeting links."""
    from .community_page import _cover_url, public_description, public_link, public_title

    counts = await db.idea_interest_counts()
    out = []
    for idea in await db.list_event_ideas("open"):
        n = counts.get(idea["id"], 0)
        out.append({
            "id": idea["id"],
            "title": public_title(idea["title"]),
            "when": idea.get("when_text") or "",
            "place": place_text(idea),
            "description": public_description(idea.get("description"), idea.get("city")),
            "link": public_link(idea.get("link")),
            "cover_url": _cover_url(idea.get("cover_path")),
            "count": n,
            "count_text": count_text(n),
            "answered": idea["id"] in answered,
        })
    return out


async def answered_by_browser(db, token: str | None) -> set[int]:
    if not valid_browser_token(token):
        return set()
    return {int(r["idea_id"]) for r in await db.list_idea_interest() if r["source"] == "site" and r["person"] == token}


async def summary(db) -> list[dict]:
    """For the Events page: every idea with its total and the names by source."""
    rows = await db.list_idea_interest()
    by_idea: dict[int, dict[str, list[str]]] = defaultdict(lambda: {s: [] for s in SOURCES})
    for r in rows:
        if r["source"] in SOURCES:
            by_idea[int(r["idea_id"])][r["source"]].append(r.get("name") or "")
    out = []
    for idea in await db.list_event_ideas():
        names = by_idea[idea["id"]]
        out.append({**idea, "place": place_text(idea), "names": names, "total": sum(len(v) for v in names.values())})
    return out


# ── answers ──

async def answer_from_site(db, idea_id: int, token: str, name: str) -> str:
    """'ok' / 'already' / 'closed'. The caller checked the name, the token and the rate limit."""
    idea = await db.get_event_idea(idea_id)
    if not idea or idea["status"] != "open":
        return "closed"
    return "ok" if await db.add_idea_interest(idea_id, "site", token, name) else "already"


async def toggle_from_telegram(db, idea_id: int, user_id: int, name: str) -> str | None:
    """'added' / 'removed', or None when the idea is no longer open."""
    idea = await db.get_event_idea(idea_id)
    if not idea or idea["status"] != "open":
        return None
    if await db.remove_idea_interest(idea_id, "telegram", str(user_id)):
        return "removed"
    await db.add_idea_interest(idea_id, "telegram", str(user_id), name)
    return "added"


async def whatsapp_vote(db, post: dict, voter: str, options: list[str], name: str | None = None) -> list[int]:
    """A WhatsApp poll answer: `options` is the voter's whole current choice in that poll.
    Ideas chosen are added, ideas of that poll no longer chosen are removed. Returns the chosen ids."""
    mapping = {str(text): int(idea_id) for idea_id, text in json.loads(post["ideas"])}
    chosen = {mapping[o] for o in (str(x).strip() for x in options) if o in mapping}
    for idea_id in mapping.values():
        if idea_id in chosen:
            idea = await db.get_event_idea(idea_id)
            if idea and idea["status"] == "open":
                await db.add_idea_interest(idea_id, "whatsapp", voter, name)
        else:
            await db.remove_idea_interest(idea_id, "whatsapp", voter)
    return sorted(chosen)


# ── group posts (only when the operator publishes) ──

def section_url() -> str | None:
    from .community_page import page_url

    url = page_url()
    return f"{url}#ideas" if url else None


def _lines(ideas: list[dict]) -> list[str]:
    out = []
    for n, idea in enumerate(ideas, 1):
        details = "".join(load_copy("event_ideas", "post_detail", text=t)
                          for t in (idea.get("when_text"), place_text(idea)) if t)
        out.append(load_copy("event_ideas", "post_line", n=n, title=idea["title"], details=details))
        if idea.get("description"):
            out.append(load_copy("event_ideas", "post_description", text=idea["description"]))
    return out


def post_text(ideas: list[dict], *, extra: str | None = None) -> str:
    parts = [load_copy("event_ideas", "post_intro"), "", *_lines(ideas)]
    if extra:
        parts += ["", extra]
    url = section_url()
    if url:
        parts += ["", load_copy("event_ideas", "post_link", url=url)]
    return "\n".join(parts)


def telegram_markup(ideas: list[dict], counts: dict[int, int]):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    rows = []
    for idea in ideas:
        n = counts.get(idea["id"], 0)
        label = (load_copy("event_ideas", "tg_button_count", title=idea["title"], n=n) if n
                 else load_copy("event_ideas", "tg_button", title=idea["title"]))
        rows.append([InlineKeyboardButton(label[:64], callback_data=f"idea_{idea['id']}")])
    return InlineKeyboardMarkup(rows)


def poll_options(ideas: list[dict]) -> list[list]:
    """[[idea_id, option text]], each text unique and within WhatsApp's limit."""
    from .whatsapp_sender import POLL_OPTION_MAX_CHARS

    seen, out = set(), []
    for idea in ideas:
        base = idea["title"][:POLL_OPTION_MAX_CHARS - 4].strip()
        text, k = base, 2
        while text in seen:
            text, k = f"{base} ({k})", k + 1
        seen.add(text)
        out.append([idea["id"], text])
    return out


async def publish(bot, db, mode: str | None, *, ideas: list[dict] | None = None) -> dict:
    """Post the open ideas (or just `ideas`, e.g. the ones the operator wrote in a chat) to the
    Telegram and WhatsApp groups of `mode` ('real' / 'test')."""
    import os

    from . import whatsapp_sender
    from .shared_events import stanza_of, targets_for
    from .topic_guard import safe_send

    ideas = (ideas if ideas is not None else await db.list_event_ideas("open"))[
        : min(_limit("max_published", 10), whatsapp_sender.POLL_MAX_OPTIONS)]
    if not ideas:
        return {"status": "none"}
    tg_target, wa_target = targets_for(mode)
    result = {"status": "ok", "telegram": None, "whatsapp": None}
    try:
        chat_id = int(os.getenv("TEST_GROUP_ID" if tg_target == "test" else "GROUP_ID", "0") or 0)
        topic = None
        if tg_target != "test":
            routing = await db.get_handler_routing("events_publish")
            topic = routing["play_topic_id"] if routing else None
        counts = await db.idea_interest_counts()
        sent = await safe_send(bot, db, "send_message", chat_id=chat_id, message_thread_id=topic,
                               text=post_text(ideas, extra=load_copy("event_ideas", "tg_hint")),
                               reply_markup=telegram_markup(ideas, counts), disable_web_page_preview=True)
        await db.save_idea_post(platform="telegram", target=tg_target, chat_id=str(chat_id),
                                message_id=str(sent.message_id), poll_stanza=None,
                                ideas=json.dumps([[i["id"], i["title"]] for i in ideas], ensure_ascii=False))
        result["telegram"] = "ok"
    except Exception as exc:
        logger.exception("event_ideas: Telegram publish failed")
        result.update(status="partial", telegram=str(exc)[:200])
    try:
        chat = whatsapp_sender.resolve_chat_id(wa_target)
        options = poll_options(ideas)
        await whatsapp_sender.send_text(chat, post_text(ideas))
        poll_id = await whatsapp_sender.send_poll(chat, load_copy("event_ideas", "wa_poll_question"),
                                                  [t for _, t in options], multiple=True)
        stanza = stanza_of(poll_id)
        if not stanza:
            raise RuntimeError("WhatsApp did not return a poll id")
        await db.save_idea_post(platform="whatsapp", target=wa_target, chat_id=chat, message_id=str(poll_id),
                                poll_stanza=stanza, ideas=json.dumps(options, ensure_ascii=False))
        result["whatsapp"] = "ok"
    except Exception as exc:
        logger.exception("event_ideas: WhatsApp publish failed")
        result.update(status="partial", whatsapp=str(exc)[:200])
    if result["telegram"] != "ok" and result["whatsapp"] != "ok":
        result["status"] = "failed"
    await db.log_activity("event", f"event ideas published ({mode or 'default'}): {result['status']}")
    return result


async def refresh_telegram_post(bot, db, chat_id, message_id) -> None:
    """Redraw the buttons of one Telegram ideas post with the current counts (closed ideas drop out)."""
    post = await db.get_idea_post(chat_id=chat_id, message_id=message_id)
    if not post:
        return
    ideas = []
    for idea_id, _title in json.loads(post["ideas"]):
        idea = await db.get_event_idea(int(idea_id))
        if idea and idea["status"] == "open":
            ideas.append(idea)
    await bot.edit_message_reply_markup(chat_id=int(chat_id), message_id=int(message_id),
                                        reply_markup=telegram_markup(ideas, await db.idea_interest_counts()))
