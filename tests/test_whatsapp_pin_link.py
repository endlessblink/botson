"""WhatsApp pins go through their own connection, which the operator links once from the phone app.

Noam 2026-12-11: "אירועים שמתפרסמים בפייסבוק לא ננעצים אוטומטית בהתאם לתאריך שלהם", then
"בווטזץסאפ לא בפייס". Botty's main connection answers every pin with 501 (its engine has no pins).
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from bot.utils import event_pins as ep
from bot.utils import whatsapp_sender as ws
from dashboard import app as dash
from tests.test_event_pins_whatsapp import env, event, msg, run  # noqa: F401

PINS = "http://pins.test"


class TwoConnections:
    """The main WAHA cannot pin; the pin one can once it is linked."""

    def __init__(self):
        self.calls, self.states = [], ["SCAN_QR_CODE"]

    def handler(self, request):
        host, path = request.url.host, request.url.path
        self.calls.append((host, request.method, path))

        def answer(code, body):
            return httpx.Response(code, json=body, request=request)

        if host == "waha.test":
            if path == "/api/sessions/default":
                return answer(200, {"status": "WORKING", "me": {"id": "972500000000@c.us"}})
            return answer(501, {"message": "not implemented by 'GOWS' engine"})
        if path.endswith(("/restart", "/logout")):
            return answer(201, {"status": "STARTING"})
        if path.endswith("/auth/request-code"):
            return answer(201, {"code": "ABCD-1234"})
        if path == "/api/sessions/default":
            return answer(200, {"status": self.states.pop(0) if len(self.states) > 1 else self.states[0]})
        return answer(200, {"success": True})


@pytest.fixture
def two(monkeypatch):
    fake = TwoConnections()
    real = httpx.AsyncClient
    monkeypatch.setattr(ws.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake.handler), **kw))
    monkeypatch.setattr(ws.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(ep, "_wa_unsupported", set())
    monkeypatch.setenv("WHATSAPP_PIN_WAHA_URL", PINS + "/")
    return fake


def request(signed_in=True):
    return SimpleNamespace(session={"authenticated": signed_in})


def test_without_its_own_connection_the_event_is_never_pinned(tmp_path, two, monkeypatch):
    """The bug as it was live: the only connection refuses, and nothing is pinned."""
    monkeypatch.delenv("WHATSAPP_PIN_WAHA_URL")

    async def body(db):
        await event(db, 4, wa=msg(1))
        assert (await ep.sync_whatsapp(db))["pinned"] == []
        assert await ws.pin_link_status() == "OFF"

    run(tmp_path, body)


def test_an_event_is_pinned_and_unpinned_through_the_pin_connection(tmp_path, two):
    async def body(db):
        eid = await event(db, 4, wa=msg(1))
        assert (await ep.sync_whatsapp(db))["pinned"] == [eid]
        await db.update_event(eid, active=0)
        assert (await ep.sync_whatsapp(db))["unpinned"] == [eid]

    run(tmp_path, body)
    assert [(h, p.rsplit("/", 1)[1]) for h, _, p in two.calls] == [("pins.test", "pin"), ("pins.test", "unpin")]


def test_the_link_code_is_asked_for_bottys_own_number(two):
    answer = asyncio.run(dash.whatsapp_pins_code(request()))
    assert b"ABCD-1234" in answer.body and answer.headers["cache-control"] == "no-store"
    assert two.calls[-1] == ("pins.test", "POST", "/api/default/auth/request-code")


def test_after_a_code_expired_unused_the_old_attempt_is_cleared_first(two):
    """Seen live 2026-12-11: without the logout, every code after the first expired one failed."""
    two.states = ["FAILED", "STARTING", "SCAN_QR_CODE"]
    assert asyncio.run(ws.pin_link_code()) == "ABCD-1234"
    assert [p.rsplit("/", 1)[1] for h, m, p in two.calls if h == "pins.test" and m == "POST"] == [
        "logout", "restart", "request-code"]


def test_a_linked_connection_that_is_starting_is_never_reset(two):
    two.states = ["STARTING", "STARTING", "WORKING"]
    assert asyncio.run(ws.pin_link_code()) is None
    assert not any(m == "POST" for _, m, _ in two.calls)


def test_no_code_once_linked_or_signed_out(two):
    two.states = ["WORKING"]
    assert asyncio.run(dash.whatsapp_pins_status(request())) == {"status": "WORKING"}
    for who, code in ((request(), 503), (request(False), 401)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(dash.whatsapp_pins_code(who))
        assert e.value.status_code == code
    with pytest.raises(HTTPException):
        asyncio.run(dash.whatsapp_pins_status(request(False)))
    assert not any(p.endswith("request-code") for _, _, p in two.calls)
