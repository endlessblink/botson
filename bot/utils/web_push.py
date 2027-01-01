"""Phone notifications for the operator (Web Push from the dashboard PWA).

The operator is leaving Telegram for admin work, so question-review nudges go to
the phone as notifications that open the /questions page. The key lives in data/
(gitignored, survives deploys) and is created on first use.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_DATA = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data")
KEY_PATH = os.path.join(_DATA, "web_push_vapid.pem")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS web_push_subscriptions (
        endpoint TEXT PRIMARY KEY,
        p256dh TEXT NOT NULL,
        auth TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""",
)


def _vapid(key_path: str | None = None):
    from py_vapid import Vapid

    path = key_path or KEY_PATH
    if os.path.exists(path):
        return Vapid.from_file(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    vapid = Vapid()
    vapid.generate_keys()
    vapid.save_key(path)
    os.chmod(path, 0o600)
    return vapid


def public_key(key_path: str | None = None) -> str:
    """The application server key the browser needs to subscribe (base64url, no padding)."""
    from cryptography.hazmat.primitives import serialization

    raw = _vapid(key_path).public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


async def ensure_schema(db) -> None:
    for statement in SCHEMA:
        await db._db.execute(statement)
    await db._db.commit()


async def subscribe(db, subscription: dict) -> bool:
    keys = subscription.get("keys") or {}
    endpoint = str(subscription.get("endpoint") or "")
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        return False
    await ensure_schema(db)
    await db._db.execute(
        "INSERT OR REPLACE INTO web_push_subscriptions (endpoint, p256dh, auth) VALUES (?, ?, ?)",
        (endpoint, str(keys["p256dh"]), str(keys["auth"])),
    )
    await db._db.commit()
    return True


def _silent_now(now: datetime | None = None) -> bool:
    """Night hours: questions are refilled around midnight, and that must not wake anyone."""
    from .config import get_settings

    cfg = (get_settings() or {}).get("phone_push") or {}
    start, end = str(cfg.get("silent_from") or ""), str(cfg.get("silent_until") or "")
    if not start or not end:
        return False
    clock = (now or datetime.now(ZoneInfo("Asia/Jerusalem"))).strftime("%H:%M")
    return start <= clock < end if start <= end else clock >= start or clock < end


def _contact() -> str:
    from .config import PUBLIC_DASHBOARD_URL

    return PUBLIC_DASHBOARD_URL or "https://localhost"


async def notify(db, title: str, body: str, url: str = "/questions", *, key_path: str | None = None) -> int:
    """Send one notification to every subscribed phone. Returns how many got it.

    Never raises: a failed nudge must not break question preparation.
    """
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        logger.warning("web push: pywebpush not installed")
        return 0
    try:
        await ensure_schema(db)
        async with db._db.execute("SELECT endpoint, p256dh, auth FROM web_push_subscriptions") as cur:
            subs = [tuple(r) for r in await cur.fetchall()]
        if not subs:
            logger.info("web push: no subscribed phone, nothing sent")
            return 0
        vapid = _vapid(key_path)
    except Exception as error:  # noqa: BLE001
        logger.warning("web push setup failed: %s", error)
        return 0
    payload = json.dumps({"title": title, "body": body, "url": url, "silent": _silent_now()}, ensure_ascii=False)
    sent, gone = 0, []
    for endpoint, p256dh, auth in subs:
        info = {"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}}
        try:
            await asyncio.to_thread(webpush, info, payload, vapid_private_key=vapid,
                                    vapid_claims={"sub": _contact()}, ttl=86400, timeout=20)
            sent += 1
        except WebPushException as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status in (404, 410):
                gone.append(endpoint)
            logger.warning("web push failed (%s): %s", status, str(error)[:200])
        except Exception as error:  # noqa: BLE001
            logger.warning("web push failed: %s", error)
    for endpoint in gone:
        await db._db.execute("DELETE FROM web_push_subscriptions WHERE endpoint = ?", (endpoint,))
    if gone:
        await db._db.commit()
    return sent
