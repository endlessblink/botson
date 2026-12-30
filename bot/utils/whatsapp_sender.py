"""Deliver Botson content to a WhatsApp group through Botty's WAHA session.

Botson stays the brain (generation, approval, quality gates, scheduling);
Botty's WhatsApp account only delivers. Configuration comes from env:

  WHATSAPP_WAHA_URL      base URL of Botty's WAHA (e.g. http://127.0.0.1:3051)
  WHATSAPP_WAHA_API_KEY  WAHA API key (secret; never committed)
  WHATSAPP_WAHA_SESSION  WAHA session name (default "default")
  WHATSAPP_GROUP_ID      target group JID, e.g. 1203...@g.us
  WHATSAPP_TEST_GROUP_ID optional test group JID
  WHATSAPP_PIN_WAHA_URL  optional second WAHA, same API key and session name, linked to the same
                         account, that only pins (deploy/whatsapp-pins); unset = pin on the main one

Rows opt in with scheduled_messages.target_group = "whatsapp" or
"whatsapp_test". Nothing here runs for Telegram rows.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re

import httpx

logger = logging.getLogger(__name__)

WHATSAPP_TARGETS = {"whatsapp": "WHATSAPP_GROUP_ID", "whatsapp_test": "WHATSAPP_TEST_GROUP_ID"}

# Types that carry over to WhatsApp in phase 1. Live games, RSVP buttons and
# forum-topic features have no WhatsApp equivalent yet.
SUPPORTED_TYPES = {"morning", "evening", "discussion", "custom", "poll"}


class WhatsAppNotConfigured(RuntimeError):
    pass


def is_whatsapp_target(target: str | None) -> bool:
    return str(target or "") in WHATSAPP_TARGETS


def resolve_chat_id(target: str) -> str:
    env_name = WHATSAPP_TARGETS.get(target)
    chat_id = (os.getenv(env_name, "") if env_name else "").strip()
    if not chat_id.endswith("@g.us"):
        raise WhatsAppNotConfigured(f"no WhatsApp group id for target '{target}'")
    return chat_id


def _config() -> tuple[str, str, str]:
    base = os.getenv("WHATSAPP_WAHA_URL", "").strip().rstrip("/")
    key = os.getenv("WHATSAPP_WAHA_API_KEY", "").strip()
    session = os.getenv("WHATSAPP_WAHA_SESSION", "default").strip() or "default"
    if not base or not key:
        raise WhatsAppNotConfigured("WHATSAPP_WAHA_URL / WHATSAPP_WAHA_API_KEY not set")
    return base, key, session


def sent_message_id(data) -> str | None:
    """The full id of a message WAHA just sent. GOWS gives "id"; NOWEB (Botty's connection since
    2026-12-29) gives it only for polls, and for text and pictures WhatsApp's own "key"."""
    if not isinstance(data, dict):
        return None
    msg_id = data.get("id")
    if isinstance(msg_id, dict):
        msg_id = msg_id.get("_serialized")
    if msg_id:
        return str(msg_id)
    key = data.get("key")
    if not (isinstance(key, dict) and key.get("id") and key.get("remoteJid")):
        return None
    jid = lambda value: re.sub(r"(:\d+)?@s\.whatsapp\.net$", "@c.us", str(value))  # as WAHA writes it
    parts = ["true" if key.get("fromMe") else "false", jid(key["remoteJid"]), str(key["id"])]
    return "_".join(parts + ([jid(key["participant"])] if key.get("participant") else []))


async def _post(path: str, payload: dict) -> str | None:
    base, key, session = _config()
    body = {"session": session, **payload}
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(f"{base}{path}", json=body, headers={"X-Api-Key": key})
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        return None
    return sent_message_id(data)


def pin_base() -> str:
    """The pin-only connection's address, or "" when pins go through the main connection."""
    return os.getenv("WHATSAPP_PIN_WAHA_URL", "").strip().rstrip("/")


async def _pin_call(method: str, path: str, body: dict | None = None) -> dict:
    _, key, _ = _config()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.request(method, f"{pin_base()}/api/{path}", json=body, headers={"X-Api-Key": key})
    resp.raise_for_status()
    data = resp.json() if resp.content else {}
    return data if isinstance(data, dict) else {}


async def pin_link_status() -> str:
    """"OFF" when there is no separate pin connection, else its login state ("WORKING", ...)."""
    if not pin_base():
        return "OFF"
    _, _, session = _config()
    return str((await _pin_call("GET", f"sessions/{session}")).get("status") or "UNKNOWN")


async def _pin_settled(want: str = "") -> str:
    """The pin connection's state once it is `want`, or once it is no longer starting; at most 20 seconds."""
    status = await pin_link_status()
    for _ in range(10):
        if status == want or (not want and status != "STARTING"):
            break
        await asyncio.sleep(2)
        status = await pin_link_status()
    return status


async def pin_link_code() -> str | None:
    """A fresh code that links the pin connection to Botty's WhatsApp account (typed on Botty's
    phone). None when it is already linked, or not ready to give one."""
    status = await _pin_settled()  # a linked connection that is just starting must not be reset
    if status in ("OFF", "WORKING", "STARTING"):
        return None
    _, _, session = _config()
    if status != "SCAN_QR_CODE":
        # It stops when nobody links it for a while, and a code that expired unused leaves a half
        # login behind that blocks every later code: clear it, then start again.
        await _pin_call("POST", f"sessions/{session}/logout")
        await _pin_call("POST", f"sessions/{session}/restart")
        if await _pin_settled("SCAN_QR_CODE") != "SCAN_QR_CODE":
            return None
    me = str(((await session_info()).get("me") or {}).get("id") or "")
    phone = re.split(r"[:@]", me)[0]
    if not phone.isdigit() or me.endswith("@lid"):
        raise RuntimeError("Botty's own WhatsApp number is unknown")
    answer = await _pin_call("POST", f"{session}/auth/request-code", {"phoneNumber": phone})
    return str(answer.get("code") or "") or None


async def session_info() -> dict:
    """Botty's WhatsApp login state: {"status": "WORKING" | "SCAN_QR_CODE" | "FAILED" | ...}."""
    base, key, session = _config()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{base}/api/sessions/{session}", headers={"X-Api-Key": key})
    resp.raise_for_status()
    return resp.json()


async def session_qr() -> bytes | None:
    """The current link QR (PNG) while the session waits for a scan, else None."""
    base, key, session = _config()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(f"{base}/api/{session}/auth/qr", params={"format": "image"},
                                headers={"X-Api-Key": key, "Accept": "image/png"})
    return resp.content if resp.status_code == 200 and resp.content[:4] == b"\x89PNG" else None


async def lid_for_phone(phone: str) -> str | None:
    """The hidden WhatsApp id (…@lid) that goes with a phone number, if WhatsApp knows it."""
    base, key, session = _config()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{base}/api/{session}/lids/pn/{phone}", headers={"X-Api-Key": key})
    return resp.json().get("lid") if resp.status_code == 200 else None


async def phone_for_lid(lid: str) -> str | None:
    """The phone number behind a hidden WhatsApp id (digits of …@lid), if WhatsApp knows it."""
    base, key, session = _config()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{base}/api/{session}/lids/{lid}", headers={"X-Api-Key": key})
    return resp.json().get("pn") if resp.status_code == 200 else None


async def group_member_ids(chat_id: str) -> list[str]:
    """Every id WhatsApp lists for the members of a group (phone or hidden id, as it comes)."""
    base, key, session = _config()
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(f"{base}/api/{session}/groups/{chat_id}/participants", headers={"X-Api-Key": key})
    resp.raise_for_status()
    data = resp.json()
    rows = data.get("participants") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise RuntimeError("unexpected participants answer")
    ids = []
    for row in rows:
        if not isinstance(row, dict) or row.get("role") == "left":
            continue
        for field in ("id", "lid", "pn", "jid", "phoneNumber"):
            value = row.get(field)
            value = value.get("_serialized") if isinstance(value, dict) else value
            if isinstance(value, str) and value:
                ids.append(value)
    return ids


async def restart_session() -> None:
    base, key, session = _config()
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(f"{base}/api/sessions/{session}/restart", json={}, headers={"X-Api-Key": key})
    resp.raise_for_status()


async def delivery_ack(chat_id: str, msg_id: str) -> int | None:
    """WhatsApp ack for a sent message: -1 error, 0 pending, 1 server, 2 device, 3 read."""
    base, key, session = _config()
    url = f"{base}/api/{session}/chats/{chat_id}/messages/{msg_id}"
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, params={"downloadMedia": "false"}, headers={"X-Api-Key": key})
    resp.raise_for_status()
    ack = resp.json().get("ack")
    return int(ack) if ack is not None else None


async def confirm_delivery(chat_id: str, msg_id: str | None, *, attempts: int = 10, delay_s: float = 3.0) -> int | None:
    """Poll until WhatsApp reports the message reached its server (ack >= 1) or failed (-1).

    WAHA answers 201 even when WhatsApp later rejects the message (e.g. the
    account was removed from the group), so the HTTP status alone is not proof.
    On NOWEB a group message is confirmed only when a member's phone got it, which
    can take longer than a server ack, hence about half a minute of patience.
    Returns the last ack seen (None when it could not be read).
    """
    if not msg_id:
        return None
    ack = None
    for i in range(attempts):
        if i:
            await asyncio.sleep(delay_s)
        try:
            ack = await delivery_ack(chat_id, msg_id)
        except Exception:
            logger.warning("whatsapp ack lookup failed for %s", msg_id, exc_info=True)
            continue
        if ack is not None and (ack >= 1 or ack < 0):
            return ack
    return ack


RLM = "‏"

# WhatsApp poll limits (the app rejects or truncates beyond these).
POLL_MAX_OPTIONS = 12
POLL_MIN_OPTIONS = 2
POLL_OPTION_MAX_CHARS = 100
POLL_QUESTION_MAX_CHARS = 255


def rtl_text(text: str) -> str:
    """Lay out Hebrew text right-to-left in WhatsApp.

    Each non-empty line is wrapped in right-to-left marks, and the message ends
    with an invisible RLM-only line: WhatsApp renders a message's final line LTR
    beside the timestamp, so that line takes the flip instead of real content
    (verified visually in the Botty test group, 2026-10-09).
    """
    def mark(line: str) -> str:
        # WhatsApp takes a mark touching a link as part of the address, and the link
        # then opens a dead page (event form links, 2026-11-24).
        if not line.strip() or re.fullmatch(r"\s*https?://\S+\s*", line):
            return line.strip()
        return f"{RLM}{line}" if re.search(r"https?://\S+$", line) else f"{RLM}{line}{RLM}"

    lines = [mark(line) for line in str(text or "").split("\n")]
    return "\n".join(lines) + f"\n{RLM}"


def poll_problem(question: str, options: list[str]) -> str | None:
    """Why WhatsApp would reject this poll, or None when it fits."""
    if len(options) < POLL_MIN_OPTIONS:
        return f"WhatsApp polls need at least {POLL_MIN_OPTIONS} options"
    if len(options) > POLL_MAX_OPTIONS:
        return f"WhatsApp polls allow at most {POLL_MAX_OPTIONS} options"
    if len(set(options)) != len(options):
        return "WhatsApp poll options must be unique"
    if any(len(o) > POLL_OPTION_MAX_CHARS for o in options):
        return f"WhatsApp poll options are limited to {POLL_OPTION_MAX_CHARS} characters"
    if len(question or "") > POLL_QUESTION_MAX_CHARS:
        return f"WhatsApp poll questions are limited to {POLL_QUESTION_MAX_CHARS} characters"
    return None


def row_problem(target: str, message_type: str, *, text: str = "", poll_options=None, cover_path: str | None = None) -> str | None:
    """Why a calendar row can't go to this WhatsApp target, checked at create/edit
    time so the operator hears it immediately instead of at send time."""
    if message_type not in SUPPORTED_TYPES:
        return f"'{message_type}' is not available on WhatsApp yet (supported: {sorted(SUPPORTED_TYPES)})"
    if cover_path:
        return "images are not sent to WhatsApp yet; remove the image or post to Telegram"
    try:
        resolve_chat_id(target)
    except WhatsAppNotConfigured:
        return f"WhatsApp target '{target}' is not set up yet"
    if message_type == "poll":
        opts = poll_options if isinstance(poll_options, list) else []
        if not opts and isinstance(poll_options, str):
            import json

            try:
                parsed = json.loads(poll_options)
                opts = parsed if isinstance(parsed, list) else []
            except ValueError:
                opts = []
        opts = [str(o).strip() for o in opts if str(o).strip()]
        return poll_problem(text, opts)
    return None


async def send_text(chat_id: str, text: str, *, link_preview: bool = True) -> str | None:
    payload = {"chatId": chat_id, "text": rtl_text(text)}
    if not link_preview:  # a private line with a form link: no preview card above it
        payload["linkPreview"] = False
    return await _post("/api/sendText", payload)


async def send_image(chat_id: str, image_url: str, caption: str) -> str | None:
    """A picture with the text under it, sent from its public link."""
    ext = image_url.rsplit(".", 1)[-1].lower()
    mime = {"png": "image/png", "webp": "image/webp"}.get(ext, "image/jpeg")
    return await _post("/api/sendImage", {"chatId": chat_id, "caption": rtl_text(caption),
                                          "file": {"mimetype": mime, "url": image_url}})


async def send_image_data(chat_id: str, data: bytes, mime: str, filename: str, caption: str) -> str | None:
    """A picture made here (not on a public link), with the text under it."""
    import base64

    return await _post("/api/sendImage", {"chatId": chat_id, "caption": rtl_text(caption),
                                          "file": {"mimetype": mime, "filename": filename,
                                                   "data": base64.b64encode(data).decode("ascii")}})


async def send_poll(chat_id: str, question: str, options: list[str], *, multiple: bool = False) -> str | None:
    """multiple=True lets people pick several answers (the event ideas poll)."""
    problem = poll_problem(question, options)
    if problem:
        raise ValueError(problem)
    return await _post(
        "/api/sendPoll",
        {"chatId": chat_id, "poll": {"name": question, "options": options, "multipleAnswers": bool(multiple)}},
    )


async def _message_action(chat_id: str, msg_id: str, action: str, payload: dict | None = None) -> None:
    """POST /api/{session}/chats/{chat}/messages/{message}/{action}. The message id goes into the
    path URL-escaped (its "@" must be %40). Raises when WhatsApp does not confirm success."""
    from urllib.parse import quote

    base, key, session = _config()
    url = f"{pin_base() or base}/api/{session}/chats/{chat_id}/messages/{quote(str(msg_id), safe='')}/{action}"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(url, json=payload or {}, headers={"X-Api-Key": key})
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not (isinstance(data, dict) and data.get("success") is True):
        raise RuntimeError(f"WhatsApp did not confirm the {action}: {str(data)[:120]}")


async def pin_message(chat_id: str, msg_id: str, duration_s: int) -> None:
    """Pin a message for duration_s seconds (WhatsApp takes only 24 hours, 7 days or 30 days)."""
    await _message_action(chat_id, msg_id, "pin", {"duration": int(duration_s)})


async def unpin_message(chat_id: str, msg_id: str) -> None:
    await _message_action(chat_id, msg_id, "unpin")
