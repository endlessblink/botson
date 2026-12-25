"""Tell the operator when Botty is really down, once, and when it is back.

Botty's own health check only posts to a Discord channel, and dies with Botty.
This job watches from Botson and says it by phone notification and by Telegram
DM. Neither needs WhatsApp to work. It notices:

- the WhatsApp login dropped, or the WhatsApp service does not answer;
- the login says "working" while its connection to WhatsApp is closed;
- another account than Botty's is logged in (24.12.2026: a scan with the wrong
  phone was announced as "Botty is back");
- Botty's own app does not answer.

Rules against noise: nothing is said before `alert_after_minutes` of trouble, so
a reconnect or a release passes in silence; "back" needs two good checks in a
row; a reminder comes once in `repeat_hours`. Quiet groups, nights and Shabbat
play no part: the watch never looks at whether messages arrive.

An announced outage is kept in a file, so a Botson restart in the middle neither
repeats the alert nor loses the "back" notice.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time

import httpx
from telegram.ext import ContextTypes

from ..utils import config
from ..utils.config import get_settings
from ..utils.copy import load_copy
from ..utils.whatsapp_sender import WhatsAppNotConfigured, restart_session, session_info

logger = logging.getLogger(__name__)

STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "whatsapp_watch.json")
GOOD_CHECKS = 2  # good checks in a row before trouble counts as over

# What is said about each kind of trouble: Telegram key, phone title, phone body.
_TEXTS = {
    "down": ("down", "push_botti_title", "push_botti_down"),
    "down_scan": ("down_scan", "push_botti_title", "push_botti_down"),
    "wrong_account": ("wrong_account", "push_botti_wrong_title", "push_botti_wrong"),
    "app_down": ("app_down", "push_botti_app_title", "push_botti_app"),
}


def _fresh() -> dict:
    return {"bad": 0, "good": 0, "down_since": 0.0, "restarted": False, "alerted_at": 0.0, "told": [], "account": ""}


_state: dict | None = None


def watch_cfg() -> dict:
    return (get_settings() or {}).get("whatsapp_watch") or {}


def connect_url() -> str:
    return f"{config.PUBLIC_DASHBOARD_URL}/whatsapp"


def _load() -> dict:
    """The remembered account always; an outage only when it was already announced."""
    state = _fresh()
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        state["account"] = str(saved.get("account") or "")
        if saved.get("alerted_at"):
            state.update(alerted_at=float(saved["alerted_at"]), down_since=float(saved["down_since"]),
                         told=list(saved.get("told") or []), restarted=True)
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.warning("whatsapp_watch: saved state unreadable, starting fresh: %s", exc)
    return state


def _save(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = f"{STATE_PATH}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: state[k] for k in ("account", "alerted_at", "down_since", "told")}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.warning("whatsapp_watch: could not save the state: %s", exc)


async def _dm_admins(bot, text: str) -> None:
    for admin_id in config.ADMIN_IDS:
        try:
            await bot.send_message(chat_id=admin_id, text=text, disable_web_page_preview=True)
        except Exception as exc:
            logger.error("whatsapp_watch: could not DM admin %s: %s", admin_id, exc)


async def _push(context, title_key: str, body_key: str) -> None:
    """The same news as a phone notification (one slot on the phone, so "back" replaces "down")."""
    from ..utils import web_push

    db = (getattr(context, "bot_data", None) or {}).get("db")
    if db is not None:
        await web_push.notify(db, load_copy("phone_events", title_key), load_copy("phone_events", body_key),
                              "/questions#more")


async def _app_answers(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            return (await client.get(url)).status_code == 200
    except Exception as exc:  # noqa: BLE001
        logger.warning("whatsapp_watch: Botty's app does not answer: %s", exc)
        return False


async def _look(cfg: dict, state: dict) -> tuple[str, str]:
    """(kind of trouble or "", WhatsApp status). Raises WhatsAppNotConfigured."""
    try:
        info = await session_info()
        status = str(info.get("status") or "UNKNOWN")
    except WhatsAppNotConfigured:
        raise
    except Exception as exc:
        logger.warning("whatsapp_watch: WAHA not reachable: %s", exc)
        return "down", "UNREACHABLE"
    if status != "WORKING":
        return ("down_scan" if status == "SCAN_QR_CODE" else "down"), status
    if ((info.get("engine") or {}).get("gows") or {}).get("connected") is False:
        return "down", "DISCONNECTED"
    # The first account seen working is Botty's. To move Botty to another number
    # on purpose, delete STATE_PATH and restart Botson.
    account = re.split(r"[:@]", str((info.get("me") or {}).get("id") or ""))[0]
    if account and not state["account"]:
        state["account"] = account
        _save(state)
    if account and account != state["account"]:
        return "wrong_account", status
    url = str(cfg.get("app_health_url") or "")
    if url and not await _app_answers(url):
        return "app_down", status
    return "", status


async def check_whatsapp_session(context: ContextTypes.DEFAULT_TYPE) -> None:
    global _state
    cfg = watch_cfg()
    if not cfg.get("enabled"):
        return
    if _state is None:
        _state = _load()
    state = _state
    try:
        kind, status = await _look(cfg, state)
    except WhatsAppNotConfigured:
        return
    now = time.time()

    if not kind:
        state["good"] += 1
        if state["good"] < GOOD_CHECKS or not (state["bad"] or state["alerted_at"]):
            return
        announced, down_since = state["alerted_at"], state["down_since"]
        state.update(_fresh(), account=state["account"], good=state["good"])
        if announced:
            _save(state)
            minutes = max(1, int((now - down_since) / 60))
            await _dm_admins(context.bot, load_copy("whatsapp_watch", "recovered", minutes=minutes))
            await _push(context, "push_botti_back_title", "push_botti_back")
        return

    state["good"] = 0
    state["bad"] += 1
    state["down_since"] = state["down_since"] or now
    if state["bad"] < int(cfg.get("bad_checks", 2)):
        return
    # One automatic restart per outage: it fixes a crashed engine, and a
    # logged-out phone simply turns into "waiting for a QR scan".
    if not state["restarted"] and status in {"FAILED", "STOPPED", "UNREACHABLE"}:
        state["restarted"] = True
        try:
            await restart_session()
            logger.info("whatsapp_watch: restarted the WhatsApp session (was %s)", status)
            return
        except Exception as exc:
            logger.warning("whatsapp_watch: restart failed: %s", exc)
    if now - state["down_since"] < float(cfg.get("alert_after_minutes", 10)) * 60:
        return
    # "Down" that turns into "waiting for a scan" is the same news.
    news = "down" if kind == "down_scan" else kind
    if news in state["told"] and now - state["alerted_at"] < float(cfg.get("repeat_hours", 24)) * 3600:
        return
    state["alerted_at"] = now
    state["told"] = sorted({*state["told"], news})
    _save(state)
    key, title, body = _TEXTS[kind]
    logger.info("whatsapp_watch: telling the operator: %s (%s)", kind, status)
    await _dm_admins(context.bot, load_copy("whatsapp_watch", key, status=status, url=connect_url()))
    await _push(context, title, body)
