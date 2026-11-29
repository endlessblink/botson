"""The operator asks a bot where to add a member who publishes without approval and gets the
link to that list, which is now the first block on the Events page."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from bot.database.db import Database
from bot.handlers import event_requests
from bot.utils import config, shared_events
from bot.utils.copy import load_copy
from dashboard import app as dash

TOKEN = "agent-secret-value"
OP = "1@lid"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("BOTSON_AGENT_API_TOKEN", TOKEN)
    monkeypatch.setattr(config, "PUBLIC_DASHBOARD_URL", "https://botson.example")
    monkeypatch.setattr(event_requests, "ADMIN_IDS", [999])


async def _v(value):
    return value


def req(payload, *, agent=True):
    return SimpleNamespace(headers={"authorization": f"Bearer {TOKEN}"} if agent else {},
                           json=lambda: _v(payload), session={}, state=SimpleNamespace())


def run(tmp_path, body):
    async def scenario():
        db = Database(str(tmp_path / "t.db"))
        await db.init()
        try:
            return await body(db)
        finally:
            await db.close()
    return asyncio.run(scenario())


LINK = "https://botson.example/events#" + shared_events.TRUSTED_ANCHOR


def test_the_words_come_from_config_and_are_generous():
    words = shared_events.member_cfg()["trusted_link_words"]
    for text in ("איך מוסיפים מורשה?", "תן לי את הלינק למורשים", "להוסיף מפרסם קבוע", "שיפרסם בלי אישור שלי"):
        assert shared_events.asks_for_trusted_link(text), text
    assert not shared_events.asks_for_trusted_link("ערב משחקים ביום חמישי")
    assert "מורשים" in words


# ── WhatsApp, through Botty ──

def test_the_operator_gets_the_link_to_the_list():
    r = asyncio.run(dash.agent_trusted_link(req({"chat_id": OP, "requester": OP, "operator": True})))
    assert r == {"status": "ok", "url": LINK, "text": load_copy("member_events", "trusted_link_reply")}


@pytest.mark.parametrize("payload,code", [
    ({"chat_id": "5@lid", "requester": "5@lid", "operator": False}, 403),      # not the operator
    ({"chat_id": "5@lid", "requester": "5@lid", "operator": "true"}, 403),     # only a real true
    ({"chat_id": "111@g.us", "requester": OP, "operator": True}, 403),         # a group
    ({"chat_id": OP, "requester": "2@lid", "operator": True}, 403),            # someone else's chat
])
def test_nobody_else_and_no_group_gets_it(payload, code):
    with pytest.raises(HTTPException) as e:
        asyncio.run(dash.agent_trusted_link(req(payload)))
    assert e.value.status_code == code


def test_the_agent_token_is_required():
    with pytest.raises(HTTPException) as e:
        asyncio.run(dash.agent_trusted_link(req({"chat_id": OP, "requester": OP, "operator": True}, agent=False)))
    assert e.value.status_code == 401


def test_no_dashboard_address_means_no_made_up_link(monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_DASHBOARD_URL", "")
    with pytest.raises(HTTPException) as e:
        asyncio.run(dash.agent_trusted_link(req({"chat_id": OP, "requester": OP, "operator": True})))
    assert e.value.status_code == 503


# ── Telegram, a private chat with Botson ──

def update(text, *, user=999, kind="private", chat=999):
    message = SimpleNamespace(text=text, reply_text=AsyncMock(), message_thread_id=None, message_id=5,
                              set_reaction=AsyncMock())
    return SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=user, is_bot=False, first_name="x",
                                                                                   last_name=None, username=None),
                           effective_chat=SimpleNamespace(id=chat, type=kind))


def ctx(db):
    return SimpleNamespace(bot_data={"db": db}, bot=SimpleNamespace(id=1, username="b"))


def test_an_admin_in_private_gets_the_link(tmp_path):
    async def body(db):
        u = update("איך מוסיפים מורשה?")
        await event_requests.handle_event_request(u, ctx(db))
        u.effective_message.reply_text.assert_awaited_once_with(
            f"{load_copy('member_events', 'trusted_link_reply')}\n{LINK}")
    run(tmp_path, body)


def test_a_member_writing_the_same_words_gets_what_they_got_before(tmp_path, monkeypatch):
    link = AsyncMock(return_value={"status": "ok", "url": "https://botson.example/e/x", "text": "t", "button": "b"})
    monkeypatch.setattr(event_requests, "create_request_link", link)

    async def body(db):
        u = update("איך מוסיפים מורשה?", user=5, chat=5)
        await event_requests.handle_event_request(u, ctx(db))
        u.effective_message.reply_text.assert_not_awaited()
        link.assert_not_awaited()  # no event word: nothing, as before
    run(tmp_path, body)


def test_a_group_message_never_gets_it(tmp_path, monkeypatch):
    monkeypatch.setattr(event_requests, "GROUP_ID", -100)

    async def body(db):
        u = update("@b איך מוסיפים מורשה?", kind="supergroup", chat=-100)
        await event_requests.handle_event_request(u, ctx(db))
        u.effective_message.reply_text.assert_not_awaited()
    run(tmp_path, body)


# ── the Events page ──

def test_the_list_is_the_first_block_and_has_its_anchor(tmp_path):
    async def body(db):
        request = Request({"type": "http", "method": "GET", "path": "/events", "headers": [], "query_string": b"",
                           "session": {"authenticated": True}, "app": dash.app})
        html = (await dash.events_page(request, db)).body.decode()
        anchor = html.index(f'id="{shared_events.TRUSTED_ANCHOR}"')
        title = html.index("</h1>")
        assert title < anchor < html.index('id="preview-body"')
        assert anchor < html.index("events-calendar") and html.count(f'id="{shared_events.TRUSTED_ANCHOR}"') == 1
        assert html.index('onclick="addTrusted()"') > anchor  # the add form is inside it
    run(tmp_path, body)


def test_logging_in_from_the_link_comes_back_to_the_events_page(tmp_path):
    async def body(db):
        session = {}
        request = Request({"type": "http", "method": "GET", "path": "/events", "headers": [], "query_string": b"",
                           "session": session, "app": dash.app})
        r = await dash.events_page(request, db)
        assert r.status_code == 303 and session["after_login"] == "/events"
    run(tmp_path, body)
