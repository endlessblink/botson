"""Phone app: members' event requests, published events, Botti's trivia and WhatsApp state.

Noam 2026-12-11: "מישהו אבל השאיר, כאילו הגיש הצעה לאיבנט, ואני לא רואה את זה באפליקציה, למה?"
"""

import asyncio
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient

from bot.scheduler import whatsapp_watch
from bot.utils import event_pins, phone_events, web_push, whatsapp_sender
from bot.utils.copy import load_copy
from dashboard import app as dash
from tests.test_member_events import FORM, env, req, run, submit, whatsapp_link  # noqa: F401

ROOT = Path(__file__).parent.parent
TODAY = date(2098, 12, 31)
NOW = datetime(2098, 12, 31, 12, 0)


async def submitted(db, form=None):
    """A member's request, sent through the real form."""
    link = await whatsapp_link(db)
    with patch.object(web_push, "notify", AsyncMock(return_value=1)) as push:
        await submit(db, link["url"].rsplit("/", 1)[1], form)
    return (await db.list_event_requests(status="submitted"))[0], push


async def published(db, **fields):
    event_id = await db.create_event("ערב משחקים", "", "2099-01-01", "20:00", "תל אביב", 0)
    await db.update_event(event_id, message_id=77, tg_chat_id=-100, wa_target="whatsapp", **fields)
    return event_id


def test_a_submitted_request_is_on_the_phone_page_and_notifies_the_phone(tmp_path, monkeypatch):
    async def body(db):
        row, push = await submitted(db)
        push.assert_awaited_once()
        title, text, url = push.await_args.args[1:]
        assert title == load_copy("phone_events", "push_title") and FORM["title"] in text
        assert url == f"/questions#waiting/r{row['id']}"
        return row["id"]

    request_id = run(tmp_path, body)
    monkeypatch.setattr(dash, "DB_PATH", str(tmp_path / "m.db"))
    monkeypatch.setenv("DASHBOARD_PASSWORD", "x")
    with patch.dict(dash.app.dependency_overrides), TestClient(dash.app) as client:
        page = phone_page(client)
    assert f'data-ref="r{request_id}"' in page and FORM["title"] in page
    assert f'href="#waiting/r{request_id}"' in page and "[copy missing]" not in page


def phone_page(client):
    """The page as the signed-in operator sees it."""
    with patch.object(dash, "DASHBOARD_PASSWORD", "x", create=True):
        client.post("/login", data={"password": "x"})
        response = client.get("/questions")
    assert response.url.path == "/questions", response.url
    return response.text


def test_a_trusted_members_published_event_sends_no_waiting_notification(tmp_path):
    async def body(db):
        with patch("bot.utils.shared_events.can_publish_directly", AsyncMock(return_value=True)), \
                patch("bot.utils.shared_events.approve_request", AsyncMock(return_value={"status": "ok"})):
            _, push = await submitted(db)
        push.assert_not_awaited()

    run(tmp_path, body)


def test_requests_whose_day_passed_are_left_out(tmp_path):
    async def body(db):
        row, _ = await submitted(db)
        assert [r["id"] for r in (await phone_events.build(db, NOW))["requests"]] == [row["id"]]
        assert (await phone_events.build(db, datetime(2099, 1, 2)))["requests"] == []

    run(tmp_path, body)


def test_an_event_leaves_the_published_list_when_its_hour_comes(tmp_path):
    """Noam 2026-12-11 at 16:25, about that day's 10:00 event: "הזה של היום כבר קרה לפי השעה"."""
    async def body(db):
        event_id = await published(db)  # 2099-01-01 20:00

        async def shown(hour, minute=0):
            return [e["id"] for e in (await phone_events.build(db, datetime(2099, 1, 1, hour, minute)))["published"]]

        assert await shown(19, 59) == [event_id]
        assert await shown(20) == [] and await shown(23, 59) == []
        await db.update_event(event_id, event_time="")  # no hour known: it stays for its whole day
        assert await shown(23, 59) == [event_id]

    run(tmp_path, body)


def test_a_request_leaves_the_waiting_list_when_its_hour_comes(tmp_path):
    async def body(db):
        row, _ = await submitted(db)
        start = datetime.fromisoformat(f"{row['event_date']}T{row['event_time']}")
        before = await phone_events.build(db, start - timedelta(minutes=1))
        assert [r["id"] for r in before["requests"]] == [row["id"]]
        assert (await phone_events.build(db, start))["requests"] == []

    run(tmp_path, body)


def test_editing_changes_the_waiting_request_without_publishing(tmp_path):
    async def body(db):
        row, _ = await submitted(db)
        rid = row["id"]
        answer = await dash.decide_member_event(rid, "edit", req({"title": "ערב קלפים", "event_time": "21:15"}, session=True), db)
        assert answer == {"status": "ok"}
        after = await db.get_event_request(request_id=rid)
        assert (after["title"], after["event_time"], after["status"]) == ("ערב קלפים", "21:15", "submitted")
        assert (after["location"], after["description"], after["cover_path"]) == (
            row["location"], row["description"], row["cover_path"])

        bad = await dash.decide_member_event(rid, "edit", req({"title": "", "event_time": "99:99"}, session=True), db)
        assert bad.status_code == 422 and (await db.get_event_request(request_id=rid))["title"] == "ערב קלפים"

        await db.update_event_request(rid, status="rejected")
        late = await dash.decide_member_event(rid, "edit", req({"title": "אחר"}, session=True), db)
        assert late == {"status": "already_decided"}
        with pytest.raises(HTTPException) as e:
            await dash.decide_member_event(rid, "edit", req({"title": "אחר"}), db)
        assert e.value.status_code == 401

    run(tmp_path, body)


@pytest.mark.parametrize("tell", [True, False])
def test_cancelling_a_published_event(tmp_path, tell):
    async def body(db):
        await db.upsert_verified_forum_topic(341, "עדכונים", "welcome", "test")
        event_id = await published(db, topic_id=341)
        await db.update_event_rsvp(event_id, 5, "yes")
        shown = (await phone_events.build(db, NOW))["published"]
        assert [(e["id"], e["yes"], e["maybe"], e["day"]) for e in shown] == [(event_id, 1, 0, load_copy("phone_events", "tomorrow"))]

        bot = MagicMock(send_message=AsyncMock(), edit_message_reply_markup=AsyncMock())
        with patch("telegram.Bot", return_value=bot), patch.object(event_pins, "sync_all", AsyncMock()) as pins, \
                patch.object(whatsapp_sender, "send_text", AsyncMock()) as wa:
            answer = await dash.cancel_published_event(event_id, req({"tell": tell}, session=True), db)
            again = await dash.cancel_published_event(event_id, req({"tell": tell}, session=True), db)
        assert answer["status"] == "ok" and again == {"status": "not_found"}
        assert (await phone_events.build(db, NOW))["published"] == []
        bot.edit_message_reply_markup.assert_awaited_once()
        assert pins.await_count == 2
        assert bot.send_message.await_count == wa.await_count == (1 if tell else 0)
        if tell:
            assert "ערב משחקים" in wa.await_args.args[1] and wa.await_args.args[0] == "111@g.us"

    run(tmp_path, body)


def test_a_failed_cancel_notice_is_reported(tmp_path):
    async def body(db):
        event_id = await published(db)
        bot = MagicMock(send_message=AsyncMock(side_effect=RuntimeError), edit_message_reply_markup=AsyncMock())
        with patch.object(whatsapp_sender, "send_text", AsyncMock(side_effect=RuntimeError)):
            answer = await phone_events.cancel_event(bot, db, event_id, tell=True, today=TODAY)
        assert answer == {"status": "partial", "failed": ["telegram", "whatsapp"]}

    run(tmp_path, body)


def test_trivia_answers_never_reach_the_phone(monkeypatch):
    import httpx

    seen = {}

    def botty(request):
        seen.update(url=str(request.url), key=request.headers["x-api-key"], body=request.content)
        return httpx.Response(200, json={"status": "pending", "gameDate": "2026-12-11", "when": "שישי 20:30", "secret": 1,
                                         "questions": [{"question": "q", "options": ["a", "b"], "answer": 1}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(botty), **kw))
    monkeypatch.setenv("WHATSAPP_THROTTLE_REPORT_URL", "http://127.0.0.1:3049/api/whatsapp/throttle-report")
    got = asyncio.run(dash.botti_trivia(req(session=True)))
    assert got == {"status": "pending", "gameDate": "2026-12-11", "when": "שישי 20:30",
                   "questions": [{"question": "q", "options": ["a", "b"]}]}
    assert seen["url"] == "http://127.0.0.1:3049/api/whatsapp/trivia/draft" and seen["key"] == "k"
    asyncio.run(dash.botti_trivia_decide(req({"approve": True, "gameDate": "2026-12-11"}, session=True)))
    assert seen["url"].endswith("/trivia/decision") and b"2026-12-11" in seen["body"]
    for bad, code in ((req(), 401), (req({"approve": "yes"}, session=True), 400)):
        with pytest.raises(HTTPException) as e:
            asyncio.run(dash.botti_trivia_decide(bad))
        assert e.value.status_code == code


def test_the_phone_hears_when_botti_drops_and_returns(monkeypatch):
    monkeypatch.setattr(whatsapp_watch, "watch_cfg", lambda: {"enabled": True, "bad_checks": 1})
    monkeypatch.setattr(whatsapp_watch, "_state", {"bad": 0, "alerted_at": 0.0, "restarted": False, "down_since": 0.0})
    status = {"status": "SCAN_QR_CODE"}
    monkeypatch.setattr(whatsapp_watch, "session_info", AsyncMock(side_effect=lambda: status))
    context = SimpleNamespace(bot=MagicMock(send_message=AsyncMock()), bot_data={"db": object()})
    with patch.object(web_push, "notify", AsyncMock(return_value=1)) as push:
        asyncio.run(whatsapp_watch.check_whatsapp_session(context))
        status["status"] = "WORKING"
        asyncio.run(whatsapp_watch.check_whatsapp_session(context))
    assert [c.args[1] for c in push.await_args_list] == [
        load_copy("phone_events", "push_botti_title"), load_copy("phone_events", "push_botti_back_title")]


def test_every_word_on_the_new_screens_exists_in_the_copy_file():
    copy = yaml.safe_load((ROOT / "config/copy/phone_events.yaml").read_text(encoding="utf-8"))
    used = set()
    for name in ("questions", "_phone_events", "_phone_event_cards", "_phone_botti"):
        text = (ROOT / f"dashboard/templates/{name}.html").read_text(encoding="utf-8")
        used |= set(re.findall(r"\bev\.([a-z_]+)", text)) | set(re.findall(r"EV_COPY\.([a-z_]+)", text))
    code = (ROOT / "bot/utils/phone_events.py").read_text(encoding="utf-8")
    used |= set(re.findall(r'load_copy\(COPY, "([a-z_]+)"', code))
    assert used - set(copy) == set()
    assert set(copy) - used == {"done_approve", "done_reject", "push_botti_down", "push_botti_back_title", "push_botti_back"}


def test_day_labels():
    assert phone_events.day_label(TODAY.isoformat(), TODAY) == load_copy("phone_events", "today")
    sunday = date(2026, 12, 13)
    assert phone_events.day_label(sunday.isoformat(), sunday - timedelta(days=5)).endswith("13.12")
    assert phone_events.day_label(sunday.isoformat(), sunday - timedelta(days=5)).startswith(
        load_copy("phone_events", "day_names")[0])
