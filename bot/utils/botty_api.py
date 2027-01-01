"""Botty's own API, on the same address and key as its throttle report."""
from __future__ import annotations

import os
from urllib.parse import urljoin

import httpx


class BottyNotConfigured(RuntimeError):
    pass


class BottyUnavailable(RuntimeError):
    pass


async def request(method: str, path: str, body: dict | None = None) -> dict:
    base = os.getenv("WHATSAPP_THROTTLE_REPORT_URL", "").strip()
    key = os.getenv("WHATSAPP_WAHA_API_KEY", "").strip()
    if not base or not key:
        raise BottyNotConfigured("Botty not configured")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.request(method, urljoin(base, path), json=body, headers={"X-Api-Key": key})
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise BottyUnavailable(str(exc)) from exc
