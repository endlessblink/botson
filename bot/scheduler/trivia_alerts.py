"""Tell the operator's phone that Botty's weekly trivia waits for approval.

Asked for 1.1.2027. Botty writes the questions the evening before the game, and
without approval no game goes out. Two notifications at most for one game: when
the questions start waiting, and once more a few hours before the game if they
still wait. Nothing once it is approved, cancelled or started.

A notification counts only when a phone got it, so turning notifications on
later in the week still brings the one that was missed. What was said is kept in
a file, so a restart repeats nothing.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from telegram.ext import ContextTypes

from ..utils import botty_api, web_push
from ..utils.config import get_settings
from ..utils.copy import load_copy

logger = logging.getLogger(__name__)

STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "trivia_alerts.json")
_TZ = ZoneInfo("Asia/Jerusalem")


def alerts_cfg() -> dict:
    return (get_settings() or {}).get("trivia_alerts") or {}


def _now() -> datetime:
    return datetime.now(_TZ)


def _told(game_date: str) -> list[str]:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            saved = json.load(f)
        return list(saved.get("told") or []) if saved.get("game_date") == game_date else []
    except FileNotFoundError:
        return []


def _save(game_date: str, told: list[str]) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = f"{STATE_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"game_date": game_date, "told": told}, f)
    os.replace(tmp, STATE_PATH)


def _kickoff(draft: dict) -> datetime | None:
    """The game's date and the clock time in Botty's own label ("... 20:30")."""
    clock = re.search(r"\b(\d{1,2}:\d{2})\b", str(draft.get("when") or ""))
    try:
        return datetime.strptime(f"{draft.get('gameDate')} {clock.group(1)}", "%Y-%m-%d %H:%M").replace(tzinfo=_TZ)
    except (AttributeError, ValueError):
        return None


async def check_trivia_approval(context: ContextTypes.DEFAULT_TYPE) -> None:
    cfg = alerts_cfg()
    if not cfg.get("enabled"):
        return
    try:
        draft = await botty_api.request("GET", "/api/whatsapp/trivia/draft")
    except botty_api.BottyNotConfigured:
        return
    except botty_api.BottyUnavailable as exc:
        logger.warning("trivia alert: could not ask Botty: %s", exc)
        return
    if draft.get("status") != "pending":
        return
    game_date, start, now = str(draft.get("gameDate") or ""), _kickoff(draft), _now()
    if start is None:
        logger.warning("trivia alert: no game time in Botty's answer")
        return
    if now >= start:
        return
    told = _told(game_date)
    close = now >= start - timedelta(hours=float(cfg["remind_hours_before"]))
    # Questions that only start waiting close to the game get the reminder alone, not two in a row.
    kind = "reminder" if close else "waiting"
    if kind in told:
        return
    body = load_copy("phone_events", "push_trivia_reminder" if close else "push_trivia", when=draft["when"])
    # The date in the address makes the tap load a fresh page, never one left open from before.
    sent = await web_push.notify(context.bot_data["db"], load_copy("phone_events", "push_trivia_title"), body,
                                 f"/questions?trivia={game_date}#more/trivia")
    if sent:
        _save(game_date, [*told, kind])
        logger.info("trivia alert: told %d phone(s): %s for %s", sent, kind, game_date)
