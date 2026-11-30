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
_SEPARATOR = re.compile(r":|\s[-–—]\s")  # a dash only with spaces, so "ב-12" stays a time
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

def _early(low: str, words) -> bool:
    """One of the words / phrases starts within the first few words of the message, the way a
    request is written ("אני רוצה לעשות סקר על..."), not somewhere inside an event text."""
    limit = int(chat_cfg().get("start_within_words", 5))
    prefixes = str(chat_cfg().get("word_prefixes") or "")
    for w in (str(w).strip().lower() for w in words or []):
        if not w:
            continue
        for m in re.finditer(re.escape(w), low):
            before = low[: m.start()]
            whole = not before or not before[-1].isalnum() or (before[-1] in prefixes and (len(before) < 2 or not before[-2].isalnum()))
            if whole and len(before.split()) <= limit:
                return True
    return False


def asks_to_start(text: str | None) -> bool:
    """A start phrase near the start ("סקר עניין", "לעשות סקר על", "מי מתעניין ב..."), or a checking
    word near the start together with an interest word ("לבדוק אם יש עניין ב...")."""
    c, low = chat_cfg(), " ".join(str(text or "").lower().split())
    if _early(low, list(c.get("start_words") or []) + list(c.get("natural_start_words") or [])):
        return True
    return _early(low, c.get("check_words")) and _has(low, c.get("interest_words"))


def asks_for_results(text: str | None) -> bool:
    c, low = chat_cfg(), str(text or "").lower()
    return _has(low, c.get("results_words")) or (_has(low, c.get("results_ask_words")) and _has(low, c.get("interest_words")))


def answer_of(text: str | None) -> str | None:
    """'test' / 'real' / 'cancel' when the whole reply is one of the configured answer words."""
    key, rest = answer_and_rest(text)
    return key if key and not rest else None


def answer_and_rest(text: str | None) -> tuple[str | None, str]:
    """The answer word the reply starts with, and what follows it (a time, e.g. "אמיתי מחר ב12")."""
    reply = re.sub(r"[\s.!?,]+", " ", str(text or "")).strip().lower()
    pairs = [(str(w).strip().lower(), key) for key, words in (chat_cfg().get("answer_words") or {}).items()
             for w in words or [] if str(w).strip()]
    for word, key in sorted(pairs, key=lambda p: -len(p[0])):
        if reply == word or reply.startswith(word + " "):
            return key, reply[len(word):].strip()
    return None, ""


def asks_for_scheduled(text: str | None) -> bool:
    return _has(str(text or "").lower(), (chat_cfg().get("schedule") or {}).get("list_words"))


def asks_to_cancel_scheduled(text: str | None) -> bool:
    return _has(str(text or "").lower(), (chat_cfg().get("schedule") or {}).get("cancel_words"))


# ── splitting the ideas ──

def _request_head(text: str) -> str:
    """The request itself, without the ideas: where a time to send it may be written."""
    first = str(text or "").strip().partition("\n")[0]
    m = _SEPARATOR.search(first)
    return first[: m.start()] if m else first


def _parts(text: str) -> tuple[str, str]:
    """(the request line before ':' or a spaced dash, what follows it plus any later lines)."""
    text = str(text or "").strip()
    first, _, rest = text.partition("\n")
    m = _SEPARATOR.search(first)
    if m and asks_to_start(first[: m.start()]):
        return first[: m.start()], (first[m.end():] + ("\n" + rest if rest else "")).strip()
    if asks_to_start(first):
        return first, rest.strip()
    return "", ""


def _topic(head: str) -> str:
    """The subject named in the request itself: "סקר על פאב קוויז" -> "פאב קוויז"."""
    low = head.lower()
    best = None
    for w in sorted((str(w).lower() for w in chat_cfg().get("topic_words") or [] if str(w).strip()), key=len, reverse=True):
        at = low.find(w)
        if at >= 0 and (best is None or at < best[0]):
            best = (at, at + len(w))
    return head[best[1]:].strip(" :,.?!-") if best else ""


def _city_aliases() -> dict[str, str]:
    c = chat_cfg()
    names = {str(n): str(n) for n in c.get("cities") or []}
    names.update({str(k): str(v) for k, v in (c.get("city_aliases") or {}).items()})
    return names


def clean_description(text: str, *, caption: str = "", event_date: str | None = None, event_time: str | None = None,
                      drop: list[str] | None = None) -> str:
    """Only the event's own words: his request ("אני רוצה לעשות סקר על X:") and the date / time the
    card already shows are taken out, and a leading copy of the title or place."""
    out = str(text or "").strip()
    cap = " ".join(str(caption or "").split())
    if cap and " ".join(out.split()).startswith(cap):  # the reader copied his caption into the text
        out = " ".join(out.split())[len(cap):].strip(" :,.-")
    first, sep, rest = out.partition(":")
    if sep and asks_to_start(first):  # "אני רוצה לעשות סקר על פאב קוויז: ..."
        out = rest.strip()
    for d in _date_tokens(event_date):
        out = re.sub(rf"(?<![\d./]){re.escape(d)}(?![\d./])", " ", out)
    if event_time:
        out = re.sub(rf"(?<![\d:]){re.escape(event_time)}(?![\d:])", " ", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"\s+([,.])", r"\1", out).strip(" ,.-\n")
    for d in drop or []:
        d = str(d or "").strip()
        if d and out.startswith(d):
            out = out[len(d):].strip(" :,.-\n")
    return out


def _date_tokens(event_date: str | None) -> list[str]:
    from datetime import date as _date

    try:
        d = _date.fromisoformat(str(event_date))
    except (TypeError, ValueError):
        return []
    return [f"{d.day}.{d.month}.{d.year}", f"{d.day}/{d.month}/{d.year}", f"{d.day}.{d.month}", f"{d.day}/{d.month}",
            f"{d.day:02d}.{d.month:02d}", f"{d.day:02d}/{d.month:02d}"]


def exact_date(when: str | None) -> tuple[str | None, str | None]:
    """(ISO date, HH:MM) when the "when" names a plain date ("15.12", "15.12 20:00"); the year is the
    next time that day comes. Weekday words are left as written."""
    from datetime import date as _date

    m = _DATE.search(str(when or ""))
    if not m:
        return None, None
    parts = re.split(r"[./]", m.group(0))
    today = _now().date()
    try:
        day, month = int(parts[0]), int(parts[1])
        year = int(parts[2]) + (2000 if len(parts) > 2 and int(parts[2]) < 100 else 0) if len(parts) > 2 else today.year
        d = _date(year, month, day)
        if len(parts) < 3 and d < today:
            d = _date(year + 1, month, day)
    except ValueError:
        return None, None
    t = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", str(when))
    return d.isoformat(), (f"{int(t[1]):02d}:{t[2]}" if t else None)


def _city_in(text: str) -> str | None:
    """A configured city (or a short form of one) written in the text, in its configured name."""
    c = chat_cfg()
    names = _city_aliases()
    for short in sorted(names, key=len, reverse=True):
        prefixes = re.escape(str(c.get("word_prefixes") or ""))
        if re.search(rf"(?<!\w)[{prefixes}]?{re.escape(short)}(?!\w)", text):
            return names[short]
    return None


def is_list(body: str) -> bool:
    """He clearly listed several ideas: lines, numbers or bullets, or short comma items with no sentence."""
    lines = [ln for ln in body.splitlines() if ln.strip()]
    if len(lines) > 1 or (lines and _BULLET.match(lines[0]) and len(lines) > 1):
        return True
    if not lines:
        return False
    line = lines[0].strip(" .!?")
    items = [i for i in re.split(r"[,;|]", line) if i.strip()]
    longest = int(chat_cfg().get("list_item_max_words", 5))
    return (len(items) > 1 and not re.search(r"(?<!\d)[.!?](?:\s|$)", line)
            and all(len(i.split()) <= longest for i in items))


def described_idea(title_text: str, description: str) -> dict | None:
    """One idea told with details: a short title, when and city when written plainly, and the
    rest as its description (prices, group size and the like stay there, as he wrote them)."""
    head = _one(title_text) if title_text.strip() else None
    if not head:
        first = re.split(r"(?<!\d)[,.](?!\d)", description, maxsplit=1)[0]
        head = _one(" ".join(first.split()[: int(chat_cfg().get("title_max_words", 6))]))
        if not head:
            return None
    when = head.get("when_text")
    if not when:
        for phrase in sorted(chat_cfg().get("when_words") or [], key=len, reverse=True):
            if phrase in description:
                when = phrase
                break
        if not when and (m := _DATE.search(description)):
            when = m.group(0)
    city = head.get("city") or _city_in(f"{title_text} {description}")
    event_date, event_time = exact_date(when)
    place, description = place_clause(" ".join(description.split()), city)
    description = clean_description(description, event_date=event_date, event_time=event_time)
    fields, err = clean_idea({"title": head["title"], "when_text": when, "city": city, "place": place,
                              "event_date": event_date, "event_time": event_time, "description": description})
    return None if err else {k: fields[k] for k in ("title", "when_text", "event_date", "event_time", "place", "city",
                                                     "place_type", "description")}


def place_clause(text: str, city: str | None) -> tuple[str | None, str]:
    """The venue written next to the city ("..., בר גיורא בת"א. עולה ...") -> ("בר גיורא", the text
    without that clause). Only a short clause counts (place_max_words); otherwise nothing is taken."""
    if not city:
        return None, text
    names = [k for k, v in _city_aliases().items() if v == city] + [city]
    prefixes = re.escape(str(chat_cfg().get("word_prefixes") or ""))
    city_re = "|".join(re.escape(n) for n in sorted(set(names), key=len, reverse=True))
    for m in re.finditer(r"[^,.;\n]+", text):
        clause = m.group(0)
        hit = re.search(rf"(?<!\w)[{prefixes}]?(?:{city_re})(?!\w)", clause)
        if not hit:
            continue
        venue = " ".join((clause[: hit.start()] + " " + clause[hit.end():]).split()).strip(" ,-")
        if not venue or len(venue.split()) > int(chat_cfg().get("place_max_words", 4)):
            return None, text
        rest = (text[: m.start()].rstrip(" ,") + text[m.end():]).strip(" ,")
        return venue, re.sub(r"\s+([,.])", r"\1", rest)
    return None, text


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
    event_date, event_time = exact_date(when)
    fields, err = clean_idea({"title": item, "when_text": when, "city": city, "event_date": event_date,
                              "event_time": event_time})
    return None if err else {k: fields[k] for k in ("title", "when_text", "event_date", "event_time", "city", "place_type")}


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
    """Several ideas when he listed them; otherwise the one idea he described (or named)."""
    head, body = _parts(text)
    topic = _topic(head)
    if not topic and not body:
        return []
    if not topic and is_list(body):
        return split_ideas(body)
    idea = described_idea(topic, body)
    return [idea] if idea else []


# ── fixing a preview or a scheduled check ──

def _starts(low: str, words) -> str | None:
    """What follows the first configured word the message starts with (None when none does)."""
    for w in sorted((str(w).lower() for w in words or [] if str(w).strip()), key=len, reverse=True):
        if low == w or low.startswith(w):
            return low[len(w):].strip(" :-")
    return None


def edit(text: str, ideas: list[dict], at: datetime | None) -> tuple[str, list[dict], datetime | None] | None:
    """("ok", ideas, at) after one fix, ("bad", ...) when a fix word was there but the rest made no
    sense, or None when the message is not a fix. Words from config, never a guess."""
    from . import idea_schedule

    c = chat_cfg().get("edit") or {}
    raw = " ".join(str(text or "").split())
    low = raw.lower()
    bad = ("bad", ideas, at)
    if (rest := _starts(low, c.get("time_words"))) is not None:
        rest = f"{c.get('bare_hour_prefix', '')}{rest}" if rest[:1].isdigit() and ":" not in rest[:3] else rest
        when = idea_schedule.parse(rest, _now(), keep_day=at.date() if at else None)
        if not when or "error" in when:
            return ("bad_time", ideas, at) if when else bad
        return "ok", ideas, when["at"]
    if (rest := _starts(low, c.get("remove_words"))) is not None:
        numbers = {int(n) for n in re.findall(r"\d{1,2}", rest)}
        if not numbers or any(n < 1 or n > len(ideas) for n in numbers):
            return bad
        kept = [i for n, i in enumerate(ideas, 1) if n not in numbers]
        return ("empty", ideas, at) if not kept else ("ok", kept, at)
    if (rest := _starts(raw, c.get("add_words"))) is not None:
        new = [i for i in split_ideas(rest) if i["title"] not in {x["title"] for x in ideas}]
        return ("ok", ideas + new, at) if new else bad
    if (rest := _starts(raw, c.get("replace_all_words"))) is not None:
        new = split_ideas(rest)
        return ("ok", new, at) if new else bad
    instead = "|".join(re.escape(str(w)) for w in c.get("instead_words") or [])
    if instead and (m := re.match(rf"^(\d{{1,2}})\s*(?:{instead})\s*:?\s*(.*)$", raw)):
        n, new = int(m[1]), split_ideas(m[2])
        if not 1 <= n <= len(ideas) or len(new) != 1:
            return bad
        return "ok", [new[0] if k == n else i for k, i in enumerate(ideas, 1)], at
    return None


def edit_reply(kind: str, ideas: list[dict], at: datetime | None, *, again: bool = False) -> dict:
    if kind == "bad_time":
        return {"status": "reply", "text": load_copy("event_ideas", "chat_when_past")}
    if kind != "ok":
        return {"status": "reply", "text": load_copy("event_ideas", "chat_edit_empty" if kind == "empty" else "chat_edit_help")}
    return {"status": "reply", "text": load_copy("event_ideas", "chat_edit_help")}


# ── the preview and the answer ──

def _max() -> int:
    from .event_ideas import _limit
    from .whatsapp_sender import POLL_MAX_OPTIONS

    return min(_limit("max_published", 10), POLL_MAX_OPTIONS)


def preview_result(ideas: list[dict], dropped: int = 0, at: datetime | None = None, *, url: str | None = None,
                   again: bool = False) -> dict:
    """What the group will get, to be sent to him the same way (idea_post.render_*): the event cards,
    the real poll as its own message, then one short line (where to send, when, the form link).
    "text" is the same as plain text, for logs and tests only."""
    from .event_ideas import poll_spec
    from .idea_post import whatsapp_card
    from .idea_schedule import when_text

    question, options, several = poll_spec(ideas)
    line = []
    if again:
        line.append(load_copy("event_ideas", "chat_edit_reapprove"))
    if dropped:
        line.append(load_copy("event_ideas", "chat_too_many", n=_max(), dropped=dropped))
    line.append(load_copy("event_ideas", "chat_line_at", when=when_text(at)) if at
                else load_copy("event_ideas", "chat_line_now"))
    if url:
        line.append(load_copy("idea_form", "chat_link", url=url))
    poll = {"question": question, "options": [o[1] for o in options], "multiple": several}
    text = "\n\n".join([*(whatsapp_card(i) for i in ideas), "\n".join([question, *poll["options"]]), "\n".join(line)])
    return {"status": "preview", "ideas": ideas, "poll": poll, "line": "\n".join(line), "text": text,
            "buttons": buttons()}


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
    from . import idea_form, idea_schedule

    if not chat_cfg().get("enabled", True):
        return NOT_OURS
    row = await db.get_idea_chat_pending(platform=platform, user_id=user_id)
    answer, rest = answer_and_rest(text)
    if row and not _fresh(row):
        await db.clear_idea_chat_pending(platform=platform, user_id=user_id)
        if answer:
            return {"status": "reply", "text": load_copy("event_ideas", "chat_expired")}
        row = None
    if row and row["stage"] == "confirm" and not answer and asks_to_start(text):
        row = None  # a new request replaces the waiting preview
    if row and row["stage"] == "confirm":
        data = json.loads(row["data"])
        row_id = data.get("row_id")
        current = datetime.fromisoformat(data["at"]) if data.get("at") else None
        if not answer and (fixed := edit(text, data["ideas"], current)):
            kind, ideas, at = fixed
            if kind == "ok":
                return await _offer(db, platform, user_id, ideas, at=at, row_id=row_id, again=bool(row_id))
            return edit_reply(kind, ideas, at, again=bool(row_id))
        when = idea_schedule.parse(rest, _now()) if answer and rest else None
        if answer and rest and not when:
            answer = None  # "לא יודע עדיין" is not "cancel"
        if not answer and len(str(text or "").split()) <= int(chat_cfg().get("time_reply_max_words", 6)):
            when = idea_schedule.parse(text, _now(), keep_day=current.date() if current else None)
        if when and "error" in when:
            return {"status": "reply", "text": idea_schedule.error_text(when)}
        if answer == "cancel" and not rest:
            await db.clear_idea_chat_pending(platform=platform, user_id=user_id)
            await idea_form.close(db, data.get("form_token"))
            if row_id:
                await idea_schedule.cancel(db, row_id)
            return {"status": "reply", "text": load_copy("event_ideas", "chat_cancelled")}
        if answer in MODES:
            # Taken off first, so a second tap or a repeated message never posts twice.
            if not await db.clear_idea_chat_pending(platform=platform, user_id=user_id):
                return NOT_OURS
            await idea_form.close(db, data.get("form_token"))  # answered here: the form can't post it again
            at = when["at"] if when else current
            if at and at <= _now():
                return {"status": "reply", "text": load_copy("event_ideas", "chat_when_past")}
            if not at:
                return {"status": "reply", "text": await _publish(bot_factory(), db, data["ideas"], answer)}
            if row_id:  # a fixed check that was approved before: approved again, with the new content
                if not await idea_schedule.update(db, row_id, ideas=data["ideas"], mode=answer, at=at):
                    return {"status": "reply", "text": load_copy("event_ideas", "chat_expired")}
            else:
                await idea_schedule.schedule(db, ideas=data["ideas"], mode=answer, at=at, platform=platform,
                                             user_id=user_id)
            return {"status": "reply", "text": load_copy(
                "event_ideas", "chat_scheduled", n=len(data["ideas"]), when=idea_schedule.when_text(at),
                where=load_copy("event_ideas", f"chat_where_{answer}"))}
        if when and not answer:  # just a time: the same preview, now with when it goes out
            return await _offer(db, platform, user_id, data["ideas"], at=when["at"], row_id=row_id)
        if len(str(text or "").split()) <= int(chat_cfg().get("hint_max_words", 3)):
            return {"status": "reply", "text": load_copy("event_ideas", "chat_answer_hint"), "buttons": buttons()}
        return NOT_OURS  # a real message about something else; the question keeps waiting
    if row and row["stage"] == "ideas":
        await db.clear_idea_chat_pending(platform=platform, user_id=user_id)
        data = json.loads(row["data"] or "{}")
        at = datetime.fromisoformat(data["at"]) if data.get("at") else None
        return await _offer(db, platform, user_id, split_ideas(text), at=at)
    fixed = await _edit_scheduled(db, platform, user_id, text)
    if fixed:
        return fixed
    if asks_to_cancel_scheduled(text):
        return {"status": "reply", "text": await _cancel_scheduled(db, text)}
    if asks_for_scheduled(text):
        return {"status": "reply", "text": await _list_scheduled(db)}
    if asks_for_results(text) and not asks_to_start(text):
        return {"status": "reply", "text": await results_text(db)}
    if not asks_to_start(text):
        return NOT_OURS
    when = idea_schedule.parse(_request_head(text), _now())
    if when and "error" in when:
        return {"status": "reply", "text": idea_schedule.error_text(when)}
    at = when["at"] if when else None
    ideas = ideas_in_request(text)
    if not ideas:
        await db.set_idea_chat_pending(platform=platform, user_id=user_id, stage="ideas",
                                       data=json.dumps({"at": at.isoformat() if at else None}),
                                       created_at=_now().isoformat())
        return {"status": "reply", "text": load_copy("event_ideas", "chat_ask_ideas")}
    return await _offer(db, platform, user_id, ideas, at=at)


async def _edit_scheduled(db, platform: str, user_id: str, text: str) -> dict | None:
    """A fix to a check he already approved: it is held back and shown again for a new approval."""
    from . import idea_schedule

    rows = await idea_schedule.pending(db)
    if len(rows) != 1:
        if edit(text, [{}] * 9, None) is None:
            return None
        if rows:
            return {"status": "reply", "text": await _list_scheduled(db)}
        if await idea_schedule.recently_sent(db, _now()):
            return {"status": "reply", "text": load_copy("event_ideas", "chat_edit_after_sent")}
        return None
    row = rows[0]
    fixed = edit(text, row["ideas"], row["at"])
    if not fixed:
        return None
    kind, ideas, at = fixed
    if kind != "ok":
        return edit_reply(kind, ideas, at)
    await idea_schedule.hold(db, row["id"])  # nothing goes out with the old content, or unapproved
    return await _offer(db, platform, user_id, ideas, at=at, row_id=row["id"], again=True)


async def _offer(db, platform: str, user_id: str, ideas: list[dict], at: datetime | None = None,
                 row_id: int | None = None, again: bool = False) -> dict:
    if not ideas:  # asked once already: no second round
        return {"status": "reply", "text": load_copy("event_ideas", "chat_no_ideas")}
    from . import idea_form

    keep, dropped = ideas[: _max()], max(0, len(ideas) - _max())
    old = await db.get_idea_chat_pending(platform=platform, user_id=user_id)
    old_token = json.loads(old["data"] or "{}").get("form_token") if old else None
    token = None if row_id else await idea_form.open_form(db, platform=platform, user_id=user_id, ideas=keep, at=at,
                                                          token=old_token)
    await db.set_idea_chat_pending(platform=platform, user_id=user_id, stage="confirm",
                                   data=json.dumps({"ideas": keep, "at": at.isoformat() if at else None,
                                                    "row_id": row_id, "form_token": token}, ensure_ascii=False),
                                   created_at=_now().isoformat())
    url = idea_form.form_url(token) if token else None  # everything can also be edited there
    return preview_result(keep, dropped, at, url=url, again=again)


async def _list_scheduled(db) -> str:
    from .idea_schedule import pending

    rows = await pending(db)
    if not rows:
        return load_copy("event_ideas", "chat_scheduled_none")
    lines = [load_copy("event_ideas", "chat_scheduled_intro")]
    for n, r in enumerate(rows, 1):
        lines.append(load_copy("event_ideas", "chat_scheduled_line", n=n, when=r["when"],
                               where=load_copy("event_ideas", f"chat_where_{r['mode'] or 'test'}"),
                               titles=", ".join(r["titles"])))
    lines.append(load_copy("event_ideas", "chat_scheduled_cancel_hint"))
    return "\n".join(lines)


async def _cancel_scheduled(db, text: str) -> str:
    """Cancel the only scheduled check, or the one whose number is in the message."""
    from .idea_schedule import cancel, pending

    rows = await pending(db)
    if not rows:
        return load_copy("event_ideas", "chat_scheduled_none")
    m = re.search(r"(?<!\d)(\d{1,2})(?!\d)", str(text or ""))
    if m and 1 <= int(m[1]) <= len(rows):
        row = rows[int(m[1]) - 1]
    elif len(rows) == 1:
        row = rows[0]
    else:
        return await _list_scheduled(db)
    await cancel(db, row["id"])
    return load_copy("event_ideas", "chat_scheduled_cancelled", when=row["when"])


async def answer_button(db, *, platform: str, user_id: str, mode: str, bot_factory) -> str:
    """A Telegram button press: the same rules as a typed answer, for this user's own question only."""
    words = (chat_cfg().get("answer_words") or {}).get(mode) or [mode]
    r = await handle(db, platform=platform, user_id=user_id, text=str(words[0]), bot_factory=bot_factory)
    return r.get("text") if r.get("status") == "reply" else load_copy("event_ideas", "chat_expired")


__all__ = ["asks_to_start", "asks_for_results", "answer_of", "split_ideas", "ideas_in_request", "preview",
           "results_text", "handle", "answer_button", "place_text"]
