"""The interest check's own form, and a screenshot that starts one. Every AI call and send is fake."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from bot.handlers import event_requests
from bot.utils import event_ideas, idea_chat, idea_form, idea_post, shared_events, whatsapp_sender
from bot.utils.copy import load_copy
from dashboard import app as dash
from dashboard import event_picture as ep
from tests.test_event_ideas import MAIN, TEST, env, fakes, run  # noqa: F401
from tests.test_event_picture import GOOD, ai  # noqa: F401

OP = "1@lid"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32 + b"IEND\xaeB`\x82"
THREE = "סקר עניין: הליכה בגורדון, ערב משחקי קופסה, טיול לירושלים"


@pytest.fixture(autouse=True)
def media(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.setattr(dash, "MEDIA_DIR", tmp_path / "media")
    monkeypatch.setattr(whatsapp_sender, "group_member_ids", AsyncMock(return_value=["5@lid"]))
    monkeypatch.setattr(whatsapp_sender, "phone_for_lid", AsyncMock(return_value=None))
    monkeypatch.setattr(whatsapp_sender, "lid_for_phone", AsyncMock(return_value=None))
    dash._EVENT_PICTURE_JOBS.clear()
    return tmp_path / "media"


@pytest.fixture
def image(monkeypatch):
    send = AsyncMock(return_value="true_111@g.us_IMG_me")
    monkeypatch.setattr(whatsapp_sender, "send_image", send)
    return send


async def say(db, text, user=OP, platform="whatsapp"):
    return await idea_chat.handle(db, platform=platform, user_id=user, text=text, bot_factory=lambda: object())


def token_of(text):
    return text.rsplit("/p/", 1)[1].split()[0]


async def form_get(db, token):
    req = Request({"type": "http", "method": "GET", "path": f"/p/{token}", "headers": [], "query_string": b"", "app": dash.app})
    return (await dash.idea_form_page(token, req, db)).body.decode()


async def form_post(db, token, fields: dict):
    from urllib.parse import urlencode

    raw = urlencode(fields).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    req = Request({"type": "http", "method": "POST", "path": f"/p/{token}", "query_string": b"", "app": dash.app,
                   "headers": [(b"content-type", b"application/x-www-form-urlencoded")]}, receive)
    return (await dash.idea_form_submit(token, req, db)).body.decode()


def agent(payload):
    async def j():
        return payload
    return SimpleNamespace(headers={"authorization": "Bearer tok"}, json=j, session={}, state=SimpleNamespace())


async def picture(db, who=OP, *, operator=True, caption=""):
    r = await dash.agent_event_picture(agent({"chat_id": who, "requester": who, "name": "נועם", "operator": operator,
                                              "image": base64.b64encode(PNG).decode(), "mime": "image/png",
                                              **({"caption": caption} if caption else {})}), db)
    if r.get("status") != "pending":
        return r
    await dash._EVENT_PICTURE_JOBS[r["job_id"]]["task"]
    return {**(await dash.agent_event_picture_result(r["job_id"], agent({})))["result"], "_working": r.get("working")}


# ── the form only when he asks for a poll ──

def test_a_poll_request_gives_the_preview_and_a_form_link(tmp_path, monkeypatch):
    fakes(monkeypatch)

    async def body(db):
        r = await say(db, THREE)
        assert "📅 הליכה בגורדון" in r["text"] and "/p/" in r["text"]
        html = await form_get(db, token_of(r["text"]))
        assert 'value="הליכה בגורדון"' in html and 'value="טיול לירושלים"' in html and 'name="title_3"' in html
    run(tmp_path, body)


def test_an_event_text_never_gets_the_poll_form(tmp_path, monkeypatch):
    fakes(monkeypatch)

    async def body(db):
        assert await say(db, "ערב משחקים אצלי ביום חמישי ב-20:30, מביאים חטיפים") == idea_chat.NOT_OURS
        async with db._db.execute("SELECT COUNT(*) FROM idea_forms") as cur:
            assert (await cur.fetchone())[0] == 0
    run(tmp_path, body)


# ── submitting the form is his approval ──

@pytest.mark.parametrize("mode,chat", [("test", TEST), ("real", MAIN)])
def test_the_form_sends_where_he_chose_once(tmp_path, monkeypatch, mode, chat):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        token = token_of((await say(db, THREE))["text"])
        page = await form_post(db, token, {"count": 2, "title_0": "ערב קריוקי", "city_0": "חיפה", "title_1": "פיקניק",
                                           "description_1": "מביאים שמיכות", "mode": mode})
        assert load_copy("event_ideas", "chat_published", n=2,
                         where=load_copy("event_ideas", f"chat_where_{mode}"))[:6] in page
        assert sent[0][1]["chat_id"] == chat and poll.await_args.args[2] == ["ערב קריוקי", "פיקניק"]
        assert "http" not in text.await_args.args[1] and "מביאים שמיכות" in text.await_args.args[1]
        assert await db.get_idea_chat_pending(platform="whatsapp", user_id=OP) is None  # the chat preview is closed
        assert await say(db, "בדיקה") == idea_chat.NOT_OURS
        again = await form_post(db, token, {"count": 1, "title_0": "שוב", "mode": mode})
        assert load_copy("idea_form", "closed") in again and len(sent) == 2  # two cards, and never twice
    run(tmp_path, body)


def test_the_form_can_schedule_and_rejects_a_past_time(tmp_path, monkeypatch):
    sent, *_ = fakes(monkeypatch)

    async def body(db):
        token = token_of((await say(db, THREE))["text"])
        bad = await form_post(db, token, {"count": 1, "title_0": "ערב קריוקי", "mode": "test", "at": "2020-01-01T10:00"})
        assert load_copy("event_ideas", "chat_when_past") in bad and sent == []
        later = (idea_chat._now().replace(second=0, microsecond=0) + __import__("datetime").timedelta(days=1))
        await form_post(db, token, {"count": 1, "title_0": "ערב קריוקי", "mode": "real", "at": later.strftime("%Y-%m-%dT%H:%M")})
        (row,) = await db.list_scheduled_by_type("idea_check")
        assert row["status"] == "scheduled" and row["target_group"] == "main" and sent == []
    run(tmp_path, body)


def test_answering_in_chat_closes_the_form(tmp_path, monkeypatch):
    sent, *_ = fakes(monkeypatch)

    async def body(db):
        token = token_of((await say(db, THREE))["text"])
        await say(db, "בדיקה")
        assert len(sent) == 3 and load_copy("idea_form", "closed") in await form_get(db, token)
        await form_post(db, token, {"count": 1, "title_0": "x", "mode": "test"})
        assert len(sent) == 3
    run(tmp_path, body)


# ── a screenshot ──

def _sent_to(mock, chat):
    return [c for c in mock.await_args_list if c.args[0] == chat]


def test_a_picture_with_a_poll_caption_becomes_the_event_card_with_its_picture(tmp_path, monkeypatch, ai, image, media):
    sent, text, poll = fakes(monkeypatch)
    ai.codex = json.dumps({**GOOD, "description": "סקר על זה: Bring a record 1.1"})

    async def body(db):
        r = await picture(db, caption="סקר על זה")
        assert r["status"] == "sent" and r["_working"] == load_copy("idea_form", "picture_working")
        data = json.loads((await db.get_idea_chat_pending(platform="whatsapp", user_id=OP))["data"])
        (idea,) = data["ideas"]
        assert idea["cover_path"].startswith("covers/") and (media / idea["cover_path"]).read_bytes() == PNG
        assert (idea["title"], idea["event_date"], idea["event_time"]) == ("Vinyl night", "2099-01-01", "20:30")
        assert idea["description"] == "Bring a record"  # his request words and the repeated date taken out
        # In his private chat: the picture with the card, the real poll, then one line without a link preview.
        (img,) = _sent_to(image, OP)
        assert img.args[1].startswith("https://botson.example/media/covers/") and img.args[2] == idea_post.whatsapp_card(idea)
        assert _sent_to(poll, OP)[0].args[2] == shared_events.poll_options()
        (line,) = _sent_to(text, OP)
        assert line.kwargs == {"link_preview": False} and "/p/" in line.args[1]
        assert sent == [] and await db.list_event_requests(platform="whatsapp", requester_id=OP, since="2000") == []
    run(tmp_path, body)


def test_a_named_subject_in_the_caption_is_the_title(tmp_path, monkeypatch, ai, image):
    fakes(monkeypatch)
    ai.codex = json.dumps(GOOD)

    async def body(db):
        await picture(db, caption="סקר על פאב קוויז")
        assert _sent_to(image, OP)[0].args[2].startswith("📅 פאב קוויז")
    run(tmp_path, body)


def test_a_picture_right_after_a_waiting_poll_request(tmp_path, monkeypatch, ai, image):
    fakes(monkeypatch)
    ai.codex = json.dumps(GOOD)

    async def body(db):
        assert (await say(db, "סקר עניין"))["text"] == load_copy("event_ideas", "chat_ask_ideas")
        assert (await picture(db))["status"] == "sent"
        assert _sent_to(image, OP)[0].args[2].startswith("📅 Vinyl night")
    run(tmp_path, body)


def test_a_picture_alone_stays_an_event_form(tmp_path, monkeypatch, ai):
    fakes(monkeypatch)
    ai.codex = json.dumps(GOOD)

    async def body(db):
        r = await picture(db)
        assert r["status"] == "ok" and "/e/" in r["url"]
        assert await db.get_idea_chat_pending(platform="whatsapp", user_id=OP) is None
    run(tmp_path, body)


def test_a_member_never_gets_the_poll_flow(tmp_path, monkeypatch, ai):
    fakes(monkeypatch)
    ai.codex = json.dumps(GOOD)

    async def body(db):
        r = await picture(db, who="5@lid", operator=False, caption="סקר על זה")
        assert r["status"] == "ok" and "/e/" in r["url"]
        assert await db.get_idea_chat_pending(platform="whatsapp", user_id="5@lid") is None
    run(tmp_path, body)


# ── the group post with a cover, the event way ──

def test_the_group_gets_the_picture_with_the_card_then_the_poll(tmp_path, monkeypatch, ai, image):
    sent, text, poll = fakes(monkeypatch)
    ai.codex = json.dumps(GOOD)

    async def body(db):
        await picture(db, caption="סקר על זה")
        image.reset_mock()
        await say(db, "בדיקה")
        (idea,) = await db.list_event_ideas()
        method, kw = sent[0]
        assert method == "send_photo" and kw["caption"] == idea_post.telegram_card(idea)[0] and "http" not in kw["caption"]
        assert kw["reply_markup"].inline_keyboard[0][0].callback_data == f"idea_{idea['id']}"
        chat, url, caption = image.await_args.args
        assert chat == "222@g.us" and url.startswith("https://botson.example/media/covers/")
        assert caption == idea_post.whatsapp_card(idea) and "http" not in caption
        assert not _sent_to(text, "222@g.us")  # the card is the picture's caption
        assert poll.await_args.args[0] == "222@g.us" and poll.await_args.args[2] == shared_events.poll_options()
    run(tmp_path, body)


def test_a_long_card_goes_as_the_picture_then_the_text_like_an_event(tmp_path, monkeypatch, ai, image):
    sent, text, poll = fakes(monkeypatch)
    ai.codex = json.dumps({**GOOD, "description": "מילים " * 150})
    import bot.handlers.calendar as cal

    monkeypatch.setattr(cal, "caption_fits", lambda t: len(t) <= 100)

    async def body(db):
        await picture(db, caption="סקר על זה")
        image.reset_mock()
        await say(db, "בדיקה")
        assert [m for m, _ in sent] == ["send_photo", "send_message"] and "caption" not in sent[0][1]
        assert image.await_args.args[2] == "" and _sent_to(text, "222@g.us")[0].args[1].startswith("📅 Vinyl night")
    run(tmp_path, body)


# ── Telegram ──

def test_telegram_admin_picture_with_a_poll_caption(tmp_path, monkeypatch, ai):
    sent, *_ = fakes(monkeypatch)
    ai.codex = json.dumps(GOOD)
    monkeypatch.setattr(event_requests, "ADMIN_IDS", [999])
    file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(PNG)))

    def update(user):
        msg = SimpleNamespace(photo=[SimpleNamespace(get_file=AsyncMock(return_value=file))], caption="סקר על זה",
                              reply_text=AsyncMock())
        return SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=user),
                               effective_chat=SimpleNamespace(type="private", id=user)), msg

    async def body(db):
        bot = SimpleNamespace(send_message=AsyncMock())
        u, msg = update(999)
        await event_requests.handle_private_photo(u, SimpleNamespace(bot_data={"db": db}, bot=bot))
        method, kw = sent[0]
        assert method == "send_photo" and kw["chat_id"] == 999 and kw["caption"].startswith("📅 Vinyl night")
        assert "/p/" in bot.send_message.await_args.kwargs["text"]
        sent.clear()
        u2, msg2 = update(5)
        await event_requests.handle_private_photo(u2, SimpleNamespace(bot_data={"db": db}, bot=bot))
        msg2.reply_text.assert_not_awaited() and not sent
    run(tmp_path, body)
    assert ep  # the picture reader the tests fake
