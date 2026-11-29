"""An event described in a private message (pasted invitation, forwarded post, free words,
an event link) becomes the same personal form a picture fills.

The message goes through the picture reader (same CLIs, same cleaning, "never guess"). When
the must-have details are missing, Botty asks one question; the answer is merged with what
was read and the form goes out with whatever is known. A message that does not look like an
event costs nothing (no AI call, no limit) and gets no reply, as before.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import timedelta

from bot.utils.copy import load_copy, load_copy_block
from bot.utils.event_link import fetch_public_page, find_links, page_block
from bot.utils.shared_events import _has_word, _israel_now, clean_form_fields, member_cfg

logger = logging.getLogger(__name__)

_DATE = re.compile(r"(?<!\d)\d{1,2}[./]\d{1,2}(?:[./]\d{2,4})?(?!\d)")
_TIME = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
PLATFORM = "whatsapp"


def text_cfg() -> dict:
    return member_cfg().get("text") or {}


def looks_like_event(text: str) -> bool:
    """Cheap first look, before any AI call: a link, or enough event hints (all words from config)."""
    if find_links(text):
        return True
    cfg, low = text_cfg(), str(text or "").lower()
    hints = sum((
        _has_word(low, list(cfg.get("hint_words") or []) + list(member_cfg().get("event_words") or [])),
        _has_word(low, cfg.get("day_words")) or bool(_DATE.search(low)),
        bool(_TIME.search(low)),
    ))
    return hints >= int(cfg.get("min_hints", 2))


def missing(fields: dict) -> list[str]:
    return [f for f in text_cfg().get("must_have") or ("title", "event_date", "event_time") if not fields.get(f)]


def question(names: list[str]) -> str:
    block = load_copy_block("member_events", default={}) or {}
    labels = [str((block.get("text_missing_names") or {}).get(n) or n) for n in names]
    joiner, last = str(block.get("text_missing_joiner") or ", "), str(block.get("text_missing_last_joiner") or ", ")
    said = labels[0] if len(labels) == 1 else joiner.join(labels[:-1]) + last + labels[-1]
    return load_copy("member_events", "text_question", missing=said)


def _with_link(fields: dict, url: str | None) -> dict:
    """The sent link always reaches the form: as the meeting address for a video call, else the join link."""
    if not url:
        return fields
    from bot.utils.event_place import is_meeting_link

    key = "online_link" if is_meeting_link(url) else "link"
    if fields.get(key):
        return fields
    trial = {**fields, key: url, "place_type": "online" if key == "online_link" else fields.get("place_type")}
    checked, errors = clean_form_fields(trial)
    if key in errors:
        return fields
    out = {**fields, key: checked[key]}
    if key == "online_link":
        out["place_type"] = "online"
    return out


async def read(content: str, *, codex_bin: str) -> tuple[bool | None, dict]:
    from dashboard import event_picture

    return await event_picture.read_event_text(content, codex_bin=codex_bin)


async def start(db, *, requester: str, name: str, ids: list[str], text: str, operator: bool,
                claim_id: int | None, codex_bin: str) -> dict:
    """First message: read it (and its link), then ask, or make the form. Returns Botty's answer."""
    links = find_links(text)
    url = links[0] if links else None
    page = await fetch_public_page(url) if url else {}
    content = text + ("\n\n" + page_block(url, page) if page else "")
    is_event, fields = await read(content, codex_bin=codex_bin)
    if is_event is False and not url:
        if claim_id:
            await db.release_event_text(claim_id)
        return {"status": "not_event", "text": load_copy("member_events", "text_not_event_reply")}
    fields = _with_link(fields, url)
    if url and not page:
        # Nothing public behind the link (a login wall): the link goes in the form, and we ask for more.
        return await _form(db, requester, name, fields, operator, note=load_copy("member_events", "link_unreadable_reply"))
    if is_event is None:
        return await _form(db, requester, name, fields, operator, note=load_copy("member_events", "text_unreadable_reply"))
    gaps = missing(fields)
    if gaps:
        await db.set_event_text_pending(platform=PLATFORM, user_id=ids[0], created_at=_israel_now().isoformat(),
                                        data=json.dumps({"fields": fields, "content": content, "missing": gaps,
                                                         "operator": operator, "name": name}, ensure_ascii=False))
        return {"status": "question", "text": question(gaps)}
    return await _form(db, requester, name, fields, operator)


async def answer(db, *, requester: str, pending: dict, text: str, codex_bin: str) -> dict:
    """The reply to the one question: merged with what was read first, then the form, whatever is known."""
    data = json.loads(pending["data"])
    block = load_copy_block("member_events", default={}) or {}
    names = ", ".join(str((block.get("text_missing_names") or {}).get(n) or n) for n in data.get("missing") or [])
    content = (str(text_cfg().get("answer_block") or "").replace("{missing}", names)
               .replace("{original}", data.get("content") or "").replace("{answer}", text))
    _is_event, fresh = await read(content, codex_bin=codex_bin)
    merged = {**(data.get("fields") or {}), **{k: v for k, v in fresh.items() if v}}
    return await _form(db, requester, str(data.get("name") or ""), merged, data.get("operator") is True)


def pending_is_fresh(pending: dict | None) -> bool:
    if not pending:
        return False
    minutes = int(text_cfg().get("pending_minutes", 30))
    try:
        from datetime import datetime

        made = datetime.fromisoformat(pending["created_at"])
    except (KeyError, ValueError):
        return False
    return _israel_now() - made <= timedelta(minutes=minutes)


async def _form(db, requester: str, name: str, fields: dict, operator: bool, note: str = "") -> dict:
    from bot.utils.shared_events import create_request_link

    link = await create_request_link(db, platform=PLATFORM, requester_id=requester, requester_name=name,
                                     fresh=True, unlimited=operator)
    if link["status"] != "ok":
        return link
    if fields:
        req = await db.get_event_request(token=link["url"].rsplit("/", 1)[1])
        await db.update_event_request(req["id"], expect_status="open",
                                      prefill=json.dumps({**fields, "_from": "text"}, ensure_ascii=False))
    if note:
        link = {**link, "text": f"{note}\n{link['text']}"}
    return {**link, "read": bool(fields)}
