"""Interest check for event ideas (bot/utils/event_ideas.py): the public section, the name prompt's
endpoint, the Events page, group posts on publish only, Telegram taps and WhatsApp multi-answer votes.
Every Telegram and WhatsApp call is faked; no AI calls."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from bot.database.db import Database
from bot.handlers import event_ideas as idea_handler
from bot.utils import config, event_ideas, events_calendar, shared_events, topic_guard, whatsapp_sender
from bot.utils.copy import load_copy
from dashboard import app as dash

MAIN, TEST, TOPIC = -1001, -1002, 341
WA_MAIN, WA_TEST = "111@g.us", "222@g.us"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    for k, v in {"GROUP_ID": str(MAIN), "TEST_GROUP_ID": str(TEST), "WHATSAPP_GROUP_ID": WA_MAIN,
                 "WHATSAPP_TEST_GROUP_ID": WA_TEST, "WHATSAPP_WAHA_URL": "http://127.0.0.1:1",
                 "WHATSAPP_WAHA_API_KEY": "k", "BOTSON_AGENT_API_TOKEN": "tok",
                 "BOTSON_COMMUNITY_PAGE_PATH": str(tmp_path / "community_page.json")}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(config, "PUBLIC_DASHBOARD_URL", "https://botson.example")
    monkeypatch.setattr(topic_guard, "GROUP_ID", MAIN)
    monkeypatch.setattr(topic_guard, "TEST_GROUP_ID", TEST)
    fixed = events_calendar.local_now().replace(year=2026, month=11, day=26, hour=12, minute=0)
    monkeypatch.setattr(events_calendar, "local_now", lambda: fixed)
    event_ideas._hits.clear()


def run(tmp_path, body):
    async def scenario():
        db = Database(str(tmp_path / "i.db"))
        await db.init()
        await db.upsert_verified_forum_topic(TOPIC, "עדכונים", "welcome", "test")
        await db.set_handler_routing("events_publish", TOPIC)
        try:
            return await body(db)
        finally:
            await db.close()
    return asyncio.run(scenario())


def get_request(path="/welcome", cookie=None, session=None, query=b""):
    headers = [(b"cookie", f"{event_ideas.COOKIE}={cookie}".encode())] if cookie else []
    scope = {"type": "http", "method": "GET", "path": path, "query_string": query, "headers": headers, "app": dash.app}
    if session is not None:
        scope["session"] = session
    return Request(scope)


def post_request(path, body, *, cookie=None, ip="1.2.3.4"):
    headers = [(b"content-type", b"application/json"), (b"x-forwarded-for", ip.encode())]
    if cookie:
        headers.append((b"cookie", f"{event_ideas.COOKIE}={cookie}".encode()))
    raw = json.dumps(body).encode()

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": headers,
                    "app": dash.app, "scheme": "https"}, receive)


def admin(body):
    return SimpleNamespace(session={"authenticated": True}, json=AsyncMock(return_value=body))


async def idea(db, title, **kw):
    fields, err = event_ideas.clean_idea({"title": title, **kw})
    assert not err
    return await db.create_event_idea(**fields)


async def page(db, cookie=None, query=b""):
    r = await dash.community_page(get_request(cookie=cookie, query=query), None, db)
    return r.body.decode()


async def answer(db, idea_id, name, *, cookie=None, ip="1.2.3.4"):
    r = await dash.community_idea_interest(idea_id, post_request(f"/welcome/ideas/{idea_id}/interest", {"name": name},
                                                                 cookie=cookie, ip=ip), db)
    return r, json.loads(r.body)


def cookie_of(resp):
    header = resp.headers.get("set-cookie") or ""
    return header.split(";")[0].split("=", 1)[1] if header.startswith(event_ideas.COOKIE) else None


# ── the public section ──

def test_no_section_without_open_ideas_and_it_shows_when_there_are(tmp_path):
    async def body(db):
        assert 'id="ideas"' not in await page(db)
        iid = await idea(db, "ערב בורקס", when_text="סוף דצמבר", city="תל אביב")
        html = await page(db)
        assert 'id="ideas"' in html and "ערב בורקס" in html and "סוף דצמבר" in html
        assert load_copy("event_ideas", "count_zero") in html and 'name="robots" content="noindex' in html
        await db.update_event_idea(iid, status="closed")
        assert 'id="ideas"' not in await page(db)
    run(tmp_path, body)


def test_the_public_page_shows_the_count_and_never_a_name(tmp_path):
    async def body(db):
        iid = await idea(db, "סדנת קרמיקה", city="חיפה")
        await answer(db, iid, "יעלי סודית")
        await event_ideas.toggle_from_telegram(db, iid, 77, "טלגרם סודי")
        html = await page(db)
        assert load_copy("event_ideas", "count", n=2) in html
        assert "יעלי סודית" not in html and "טלגרם סודי" not in html
    run(tmp_path, body)


def test_privacy_rules_hold_for_ideas(tmp_path):
    async def body(db):
        await idea(db, "ערב משחקים", city="רחוב הרצל 12, תל אביב",
                   description="מתקשרים 050-1234567 או מצטרפים https://chat.whatsapp.com/AbC",
                   link="https://chat.whatsapp.com/AbCdEf")
        await idea(db, "שיחת זום", place_type="online", link="https://us02web.zoom.us/j/123")
        html = await page(db)
        assert "הרצל 12" not in html and "050-1234567" not in html
        assert "chat.whatsapp.com" not in html and "zoom.us" not in html
        assert load_copy("event_ideas", "online") in html
    run(tmp_path, body)


# ── the name prompt's endpoint ──

def test_a_name_is_required_and_must_be_plain_text(tmp_path):
    async def body(db):
        iid = await idea(db, "ערב")
        for bad in ("", "   ", "<script>x</script>", "https://spam.example", "😀😀"):
            r, j = await answer(db, iid, bad)
            assert r.status_code == 400 and j["error"] == "err_name", bad
        r, j = await answer(db, iid, "  דנה   כהן  ")
        assert r.status_code == 200 and j["status"] == "ok" and j["count"] == 1
        rows = await db.list_idea_interest(iid)
        assert [x["name"] for x in rows] == ["דנה כהן"]
        long = "א" * 80
        r, _ = await answer(db, iid, long, ip="9.9.9.9")
        assert len((await db.list_idea_interest(iid))[-1]["name"]) == event_ideas.cfg()["name_max_chars"]
    run(tmp_path, body)


def test_one_answer_per_idea_per_browser_and_the_button_remembers(tmp_path):
    async def body(db):
        a, b = await idea(db, "ערב א"), await idea(db, "ערב ב")
        r, j = await answer(db, a, "דנה")
        token = cookie_of(r)
        assert token and "httponly" in r.headers["set-cookie"].lower()
        r2, j2 = await answer(db, a, "דנה שוב", cookie=token)
        assert j2["status"] == "already" and j2["count"] == 1 and cookie_of(r2) is None
        _, j3 = await answer(db, b, "דנה", cookie=token)
        assert j3["status"] == "ok"
        done = 'class="ibtn done">' + load_copy("event_ideas", "interested_done")
        html = await page(db, cookie=token)
        assert html.count(done) == 2 and 'action="/welcome/ideas/' not in html
        assert done not in await page(db)  # another browser still gets the button
    run(tmp_path, body)


def test_the_page_runs_no_script_its_form_posts_back_to_the_idea(tmp_path):
    async def body(db):
        iid = await idea(db, "ערב בורקס")
        html = await page(db)
        assert "<script" not in html
        assert f'<form class="sheet" method="post" action="/welcome/ideas/{iid}/interest">' in html
        assert load_copy("event_ideas", "name_title") in html and 'name="name"' in html and "required" in html
        raw = b"name=%D7%93%D7%A0%D7%94"

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        req = Request({"type": "http", "method": "POST", "path": f"/welcome/ideas/{iid}/interest", "query_string": b"",
                       "headers": [(b"content-type", b"application/x-www-form-urlencoded")], "app": dash.app,
                       "scheme": "https"}, receive)
        r = await dash.community_idea_interest(iid, req, db)
        assert r.status_code == 303 and r.headers["location"] == f"/welcome#idea-{iid}" and cookie_of(r)
        assert [x["name"] for x in await db.list_idea_interest(iid)] == ["דנה"]
        html = await page(db, query=f"idea_err=err_name&i={iid}".encode())
        assert load_copy("event_ideas", "err_name") in html and "<details class=\"ask\" open>" in html
        assert load_copy("event_ideas", "err_name") not in await page(db, query=b"idea_err=<b>&i=1")
    run(tmp_path, body)


def test_rate_limit_from_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(event_ideas, "cfg", lambda: {"site_rate_limit_per_hour": 2, "name_max_chars": 30})

    async def body(db):
        ids = [await idea(db, f"ערב {n}") for n in range(3)]
        assert (await answer(db, ids[0], "א", ip="5.5.5.5"))[0].status_code == 200
        assert (await answer(db, ids[1], "ב", ip="5.5.5.5"))[0].status_code == 200
        r, j = await answer(db, ids[2], "ג", ip="5.5.5.5")
        assert r.status_code == 429 and j["error"] == "err_rate"
        assert (await answer(db, ids[2], "ג", ip="6.6.6.6"))[0].status_code == 200
    run(tmp_path, body)


def test_a_closed_idea_takes_no_answers(tmp_path):
    async def body(db):
        iid = await idea(db, "ערב")
        await dash.event_idea_status(iid, admin({"status": "closed"}), db)
        r, j = await answer(db, iid, "דנה")
        assert r.status_code == 404 and j["error"] == "err_closed"
    run(tmp_path, body)


# ── Telegram ──

class FakeQuery:
    def __init__(self, data, user_id=77, chat_id=MAIN, message_id=900):
        self.data, self.answers = data, []
        self.message = SimpleNamespace(chat_id=chat_id, message_id=message_id)

    async def answer(self, text=None, **kw):
        self.answers.append(text)


def test_telegram_tap_toggles_and_redraws_the_counts(tmp_path):
    async def body(db):
        iid = await idea(db, "ערב בורקס")
        await db.save_idea_post(platform="telegram", target="main", chat_id=str(MAIN), message_id="900",
                                poll_stanza=None, ideas=json.dumps([[iid, "ערב בורקס"]]))
        bot = MagicMock(edit_message_reply_markup=AsyncMock())
        ctx = SimpleNamespace(bot=bot, bot_data={"db": db})
        q = FakeQuery(f"idea_{iid}")
        user = SimpleNamespace(id=77, first_name="דנה", last_name=None, username="dana")
        await idea_handler.handle_idea_tap(SimpleNamespace(callback_query=q, effective_user=user), ctx)
        assert q.answers == [load_copy("event_ideas", "tg_added")]
        rows = await db.list_idea_interest(iid)
        assert [(r["source"], r["person"]) for r in rows] == [("telegram", "77")]
        markup = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        assert markup.inline_keyboard[0][0].text == load_copy("event_ideas", "tg_button_count", title="ערב בורקס", n=1)
        await idea_handler.handle_idea_tap(SimpleNamespace(callback_query=q, effective_user=user), ctx)
        assert q.answers[-1] == load_copy("event_ideas", "tg_removed") and await db.list_idea_interest(iid) == []
        await db.update_event_idea(iid, status="closed")
        await idea_handler.handle_idea_tap(SimpleNamespace(callback_query=q, effective_user=user), ctx)
        assert q.answers[-1] == load_copy("event_ideas", "tg_closed") and await db.list_idea_interest(iid) == []
    run(tmp_path, body)


# ── WhatsApp ──

async def wa_vote(db, poll_id, voter, options=None, option=None, name=None):
    body = {"poll_id": poll_id, "voter": voter, **({"options": options} if options is not None else {}),
            **({"option": option} if option is not None else {}), **({"name": name} if name else {})}
    req = SimpleNamespace(headers={"authorization": "Bearer tok"}, json=AsyncMock(return_value=body),
                          session={}, state=SimpleNamespace())
    return await dash.whatsapp_event_vote(req, db)


def test_whatsapp_multi_answer_votes_map_to_ideas(tmp_path):
    async def body(db):
        a, b, c = await idea(db, "ערב א"), await idea(db, "ערב ב"), await idea(db, "ערב ג")
        opts = event_ideas.poll_options([await db.get_event_idea(i) for i in (a, b, c)])
        await db.save_idea_post(platform="whatsapp", target="whatsapp", chat_id=WA_MAIN,
                                message_id=f"true_{WA_MAIN}_POLLX_me", poll_stanza="POLLX", ideas=json.dumps(opts))
        r = await wa_vote(db, f"true_{WA_MAIN}_POLLX_me", "5@lid", options=["ערב א", "ערב ג"], name="רון")
        assert r["ideas"] == [a, c]
        counts = await db.idea_interest_counts()
        assert counts == {a: 1, c: 1}
        await wa_vote(db, f"true_{WA_MAIN}_POLLX_me", "5@lid", options=["ערב ב"])  # changed the choice
        assert await db.idea_interest_counts() == {b: 1}
        await wa_vote(db, f"true_{WA_MAIN}_POLLX_me", "5@lid", option="ערב ג")  # Botty's single-answer form still works
        assert await db.idea_interest_counts() == {c: 1}
        await wa_vote(db, f"true_{WA_MAIN}_POLLX_me", "5@lid", options=[])  # vote taken back
        assert await db.idea_interest_counts() == {}
        with pytest.raises(HTTPException) as e:  # any other poll: still 404 for Botty
            await wa_vote(db, f"true_{WA_MAIN}_OTHER_me", "5@lid", options=["x"])
        assert e.value.status_code == 404
    run(tmp_path, body)


def test_the_same_person_on_one_platform_counts_once(tmp_path):
    async def body(db):
        iid = await idea(db, "ערב א")
        for stanza in ("P1", "P2"):  # published twice: two polls, one person
            await db.save_idea_post(platform="whatsapp", target="whatsapp", chat_id=WA_MAIN, message_id=stanza,
                                    poll_stanza=stanza, ideas=json.dumps([[iid, "ערב א"]]))
            await wa_vote(db, f"true_{WA_MAIN}_{stanza}_me", "5@lid", options=["ערב א"])
        await event_ideas.toggle_from_telegram(db, iid, 77, "דנה")
        await answer(db, iid, "דנה")
        summary = {s["id"]: s for s in await event_ideas.summary(db)}[iid]
        assert summary["total"] == 3
        assert {k: len(v) for k, v in summary["names"].items()} == {"telegram": 1, "whatsapp": 1, "site": 1}
    run(tmp_path, body)


# ── publishing ──

def fakes(monkeypatch):
    sent = []

    async def fake_safe_send(bot, db, method, **kw):
        sent.append((method, kw))
        return SimpleNamespace(message_id=900)

    monkeypatch.setattr(topic_guard, "safe_send", fake_safe_send)
    import bot.handlers.calendar as _cal  # the event card's own sender (send_message_with_optional_cover)

    monkeypatch.setattr(_cal, "safe_send", fake_safe_send)
    text = AsyncMock(return_value=f"true_{WA_MAIN}_TXT_me")
    poll = AsyncMock(return_value=f"true_{WA_MAIN}_POLL9_me")
    monkeypatch.setattr(whatsapp_sender, "send_text", text)
    monkeypatch.setattr(whatsapp_sender, "send_poll", poll)
    return sent, text, poll


def test_nothing_is_sent_until_publish_and_then_both_groups_get_one_post(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await dash.event_idea_create(admin({"title": "ערב א", "when_text": "בינואר", "city": "חיפה"}), db)
        await dash.event_idea_create(admin({"title": "ערב ב", "place_type": "online"}), db)
        await answer(db, 1, "דנה")
        assert sent == [] and not text.await_count and not poll.await_count
        r = await dash.event_ideas_publish(admin({"mode": "real"}), db)
        assert r["status"] == "ok"
        # Each idea is the event card, with its own interest button; then one poll on WhatsApp.
        assert [m for m, _ in sent] == ["send_message", "send_message"]
        assert all(kw["chat_id"] == MAIN and kw["message_thread_id"] == TOPIC for _, kw in sent)
        assert sent[0][1]["text"].startswith("📅 ערב א") and "http" not in sent[0][1]["text"]
        assert [kw["reply_markup"].inline_keyboard[0][0].callback_data for _, kw in sent] == ["idea_1", "idea_2"]
        cards = [c.args[1] for c in text.await_args_list]
        assert [c.args[0] for c in text.await_args_list] == [WA_MAIN, WA_MAIN] and cards[0].startswith("📅 ערב א")
        assert all("http" not in c for c in cards)
        assert poll.await_args.args[0] == WA_MAIN and poll.await_args.args[2] == ["ערב א", "ערב ב"]
        assert poll.await_args.kwargs == {"multiple": True}
        assert (await db.get_idea_post(poll_stanza="POLL9"))["target"] == "whatsapp"
    run(tmp_path, body)


def test_test_mode_goes_to_the_test_groups(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await idea(db, "ערב א")
        await dash.event_ideas_publish(admin({"mode": "test"}), db)
        assert sent[0][1]["chat_id"] == TEST and sent[0][1]["message_thread_id"] is None
        assert text.await_args.args[0] == WA_TEST and poll.await_args.args[0] == WA_TEST
        with pytest.raises(HTTPException):
            await dash.event_ideas_publish(admin({"mode": "everywhere"}), db)
    run(tmp_path, body)


def test_publish_with_no_open_ideas_sends_nothing_and_one_side_failing_keeps_the_other(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        assert (await dash.event_ideas_publish(admin({"mode": "real"}), db))["status"] == "none"
        assert sent == [] and not poll.await_count
        await idea(db, "ערב א")
        poll.side_effect = RuntimeError("session down")
        r = await dash.event_ideas_publish(admin({"mode": "real"}), db)
        assert r["status"] == "partial" and r["telegram"] == "ok" and "session down" in r["whatsapp"]
    run(tmp_path, body)


def test_send_poll_allows_several_answers_only_when_asked(monkeypatch):
    posted = []

    async def fake_post(path, payload):
        posted.append(payload)
        return "id"

    monkeypatch.setattr(whatsapp_sender, "_post", fake_post)
    asyncio.run(whatsapp_sender.send_poll("1@g.us", "q", ["a", "b"]))
    asyncio.run(whatsapp_sender.send_poll("1@g.us", "q", ["a", "b"], multiple=True))
    assert [p["poll"]["multipleAnswers"] for p in posted] == [False, True]


# ── the Events page ──

def test_events_page_lists_who_is_interested_by_source(tmp_path):
    async def body(db):
        iid = await idea(db, "ערב א", city="חיפה")
        await event_ideas.toggle_from_telegram(db, iid, 77, "דנה מטלגרם")
        await answer(db, iid, "רון מהאתר")
        r = await dash.events_page(get_request("/events", session={"authenticated": True}), db)
        html = r.body.decode()
        assert "דנה מטלגרם" in html and "רון מהאתר" in html
        assert load_copy("event_ideas", "src_telegram") in html and load_copy("event_ideas", "src_site") in html
        assert load_copy("event_ideas", "total", n=2) in html
        with pytest.raises(HTTPException):
            await dash.event_idea_create(admin({"title": "  "}), db)
        with pytest.raises(HTTPException):
            await dash.event_idea_create(SimpleNamespace(session={}, json=AsyncMock(return_value={"title": "x"})), db)
    run(tmp_path, body)


def test_settings_and_copy_exist():
    from bot.utils.config import get_settings
    from bot.utils.copy import load_copy_block

    cfg = get_settings()["event_ideas"]
    for key in ("name_max_chars", "site_rate_limit_per_hour", "cookie_days", "max_published"):
        assert int(cfg[key]) > 0
    assert int(cfg["max_published"]) <= whatsapp_sender.POLL_MAX_OPTIONS
    copy = load_copy_block("event_ideas", default={})
    for key in ("section_title", "interested_button", "name_title", "tg_added", "wa_poll_question", "admin_title"):
        assert copy.get(key), key
    assert all("—" not in str(v) for v in copy.values())
