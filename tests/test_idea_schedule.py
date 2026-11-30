"""An interest check started in chat can be scheduled for later. Every send is fake."""

import asyncio
import json
import re
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from starlette.requests import Request

import bot.handlers.calendar as calendar_handler
from bot.database.db import Database
from bot.utils import idea_chat, idea_schedule
from bot.utils.copy import load_copy
from dashboard import app as dash
from tests.test_event_ideas import MAIN, TEST, TOPIC, WA_MAIN, admin, env, fakes  # noqa: F401

IL = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 11, 29, 10, 0, tzinfo=IL)  # a Sunday
IDEAS = "הליכה בגורדון, ערב משחקי קופסה"


def run(tmp_path, body, name="s.db"):
    async def scenario():
        db = Database(str(tmp_path / name))
        await db.init()
        await db.upsert_verified_forum_topic(TOPIC, "עדכונים", "welcome", "test")
        await db.set_handler_routing("events_publish", TOPIC)
        try:
            return await body(db)
        finally:
            await db.close()
    return asyncio.run(scenario())


@pytest.fixture
def clock(monkeypatch):
    box = SimpleNamespace(now=NOW)
    monkeypatch.setattr(idea_chat, "_now", lambda: box.now)
    return box


async def say(db, text, user="op", platform="whatsapp"):
    return await idea_chat.handle(db, platform=platform, user_id=user, text=text, bot_factory=lambda: object())


# ── reading the time ──

@pytest.mark.parametrize("text,want", [
    ("מחר ב12", datetime(2026, 11, 30, 12, 0, tzinfo=IL)),
    ("ביום שישי ב-10:00", datetime(2026, 12, 4, 10, 0, tzinfo=IL)),
    ("היום ב20:30", datetime(2026, 11, 29, 20, 30, tzinfo=IL)),
    ("בעוד שעתיים", datetime(2026, 11, 29, 12, 0, tzinfo=IL)),
    ("3.12 ב-12", datetime(2026, 12, 3, 12, 0, tzinfo=IL)),
    ("בעוד 3 שעות", datetime(2026, 11, 29, 13, 0, tzinfo=IL)),
    ("בעוד 20 דקות", datetime(2026, 11, 29, 10, 20, tzinfo=IL)),
    ("בשבת בשעה 9", datetime(2026, 12, 5, 9, 0, tzinfo=IL)),
    ("ביום ראשון ב-9", datetime(2026, 12, 6, 9, 0, tzinfo=IL)),  # today is Sunday but 9:00 has passed
])
def test_time_phrases(text, want):
    assert idea_schedule.parse(text, NOW) == {"at": want}


@pytest.mark.parametrize("text,error", [
    ("היום ב9", "chat_when_past"), ("בעוד דקה", None), ("20.12 ב-12", "chat_when_too_far"),
    ("מחר", "chat_when_need_hour"), ("31.2 ב12", "chat_when_bad"),
])
def test_past_too_far_and_unclear_times_get_a_correction(text, error):
    r = idea_schedule.parse(text, NOW)
    if error is None:
        assert r is None or "error" in r  # "a minute" is not a configured unit: never guessed
    else:
        assert r["error"] == error
        assert idea_schedule.error_text(r)


def test_no_time_at_all_is_none():
    assert idea_schedule.parse("סקר עניין", NOW) is None
    assert idea_schedule.parse("", NOW) is None


# ── the conversation ──

def test_a_time_in_the_request_shows_in_the_preview_and_his_answer_schedules_it(tmp_path, monkeypatch, clock):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        r = await say(db, f"סקר עניין מחר ב12: {IDEAS}")
        when = idea_schedule.when_text(datetime(2026, 11, 30, 12, 0, tzinfo=IL))
        assert load_copy("event_ideas", "chat_line_at", when=when) in r["text"]
        assert "📅 הליכה בגורדון" in r["text"] and when.endswith("12:00") and "30.11" in when
        done = await say(db, "אמיתי")
        assert done["text"] == load_copy("event_ideas", "chat_scheduled", n=2, when=when,
                                         where=load_copy("event_ideas", "chat_where_real"))
        rows = await db.list_scheduled_by_type("idea_check")
        assert [(r["scheduled_date"], r["scheduled_time"], r["target_group"], r["status"]) for r in rows] == [
            ("2026-11-30", "12:00", "main", "scheduled")]
        assert sent == [] and not poll.await_count and await db.list_event_ideas() == []  # nothing before the time
    run(tmp_path, body)


def test_the_time_can_come_with_the_answer_or_on_its_own(tmp_path, monkeypatch, clock):
    fakes(monkeypatch)

    async def body(db):
        await say(db, f"סקר עניין: {IDEAS}")
        r = await say(db, "בדיקה ביום שישי ב-10:00")
        assert "2026-12-04" == (await db.list_scheduled_by_type("idea_check"))[0]["scheduled_date"]
        assert r["text"].startswith(load_copy("event_ideas", "chat_scheduled", n=2,
                                              when=idea_schedule.when_text(datetime(2026, 12, 4, 10, 0, tzinfo=IL)),
                                              where=load_copy("event_ideas", "chat_where_test"))[:8])
        await say(db, f"סקר עניין: {IDEAS}", user="op2")
        again = await say(db, "היום ב20:30", user="op2")  # just a time: the same preview, now with the hour
        assert "20:30" in again["text"] and "📅 הליכה בגורדון" in again["text"]
        assert len(await db.list_scheduled_by_type("idea_check")) == 1  # still waiting for his answer
    run(tmp_path, body)


def test_a_past_time_in_the_answer_is_corrected_and_nothing_is_scheduled(tmp_path, monkeypatch, clock):
    fakes(monkeypatch)

    async def body(db):
        await say(db, f"סקר עניין: {IDEAS}")
        assert (await say(db, "אמיתי היום ב9"))["text"] == load_copy("event_ideas", "chat_when_past")
        assert await db.list_scheduled_by_type("idea_check") == []
        assert (await say(db, "ביטול"))["text"] == load_copy("event_ideas", "chat_cancelled")  # preview still waited
        assert (await say(db, f"סקר עניין היום ב9: {IDEAS}"))["text"] == load_copy("event_ideas", "chat_when_past")
    run(tmp_path, body)


def test_no_time_still_posts_right_after_his_answer(tmp_path, monkeypatch, clock):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        r = await say(db, f"סקר עניין: {IDEAS}")
        assert load_copy("event_ideas", "chat_line_now") in r["text"]
        await say(db, "בדיקה")
        assert sent[0][1]["chat_id"] == TEST and await db.list_scheduled_by_type("idea_check") == []
    run(tmp_path, body)


def test_not_yes_is_not_cancel():
    assert idea_chat.answer_and_rest("לא יודע עדיין") == ("cancel", "יודע עדיין")
    assert idea_chat.answer_of("לא יודע עדיין") is None


# ── at the time ──

def _due_now():
    real = datetime.now(IL) - timedelta(minutes=1)
    return real.strftime("%Y-%m-%d"), real.strftime("%H:%M")


async def _scheduled(db, *, platform="telegram", mode="test", when=None):
    rid = await idea_schedule.schedule(db, ideas=[{"title": "ערב קריוקי", "when_text": None, "city": None,
                                                   "place_type": "in_person"}],
                                       mode=mode, at=NOW, platform=platform, user_id="999")
    d, t = when or _due_now()
    await db.update_scheduled_message(rid, scheduled_date=d, scheduled_time=t)
    return rid


def ctx(db):
    return SimpleNamespace(bot_data={"db": db}, bot=SimpleNamespace(send_message=AsyncMock()))


def test_it_posts_once_at_the_time_and_he_is_told(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        future = (datetime.now(IL) + timedelta(minutes=10))
        rid = await _scheduled(db, when=(future.strftime("%Y-%m-%d"), future.strftime("%H:%M")))
        c = ctx(db)
        await calendar_handler.check_and_send_due_messages(c)
        assert sent == [] and (await db.get_scheduled_message(rid))["status"] == "scheduled"  # not early
        d, t = _due_now()
        await db.update_scheduled_message(rid, scheduled_date=d, scheduled_time=t)
        await calendar_handler.check_and_send_due_messages(c)
        await calendar_handler.check_and_send_due_messages(c)
        assert len(sent) == 1 and sent[0][1]["chat_id"] == TEST and poll.await_count == 1
        assert (await db.get_scheduled_message(rid))["status"] == "sent"
        told = c.bot.send_message.await_args.kwargs
        assert told["chat_id"] == 999 and "events#ideas-card" in told["text"]
        assert [i["title"] for i in await db.list_event_ideas()] == ["ערב קריוקי"]
    run(tmp_path, body)


def test_a_restart_before_the_time_still_sends_it(tmp_path, monkeypatch):
    sent, *_ = fakes(monkeypatch)

    async def before(db):
        await _scheduled(db, platform="whatsapp", mode="real")
    run(tmp_path, before, name="r.db")

    async def after(db):  # a fresh process: only the database is left
        await calendar_handler.check_and_send_due_messages(ctx(db))
        assert sent[0][1]["chat_id"] == MAIN
    run(tmp_path, after, name="r.db")


def test_too_late_after_downtime_is_not_sent_and_he_hears_why(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        old = datetime.now(IL) - timedelta(minutes=int(idea_schedule.cfg()["late_minutes"]) + 5)
        rid = await _scheduled(db, when=(old.strftime("%Y-%m-%d"), old.strftime("%H:%M")))
        c = ctx(db)
        await calendar_handler.check_and_send_due_messages(c)
        assert sent == [] and (await db.get_scheduled_message(rid))["status"] == "failed"
        assert "לא נשלח" in c.bot.send_message.await_args.kwargs["text"]
    run(tmp_path, body)


def test_a_failed_post_is_reported(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr("bot.utils.topic_guard.safe_send", boom)
    monkeypatch.setattr("bot.handlers.calendar.safe_send", boom)
    poll.side_effect = RuntimeError("down")

    async def body(db):
        rid = await _scheduled(db)
        c = ctx(db)
        await calendar_handler.check_and_send_due_messages(c)
        assert (await db.get_scheduled_message(rid))["status"] == "failed"
        assert c.bot.send_message.await_args.kwargs["text"].startswith(load_copy(
            "event_ideas", "chat_scheduled_failed", when="x")[:10])
    run(tmp_path, body)


# ── listing and cancelling ──

def test_he_can_list_and_cancel_from_chat(tmp_path, monkeypatch, clock):
    sent, *_ = fakes(monkeypatch)

    async def body(db):
        assert (await say(db, "מה מתוזמן?"))["text"] == load_copy("event_ideas", "chat_scheduled_none")
        await say(db, f"סקר עניין מחר ב12: {IDEAS}")
        await say(db, "אמיתי")
        listed = (await say(db, "מה מתוזמן?"))["text"]
        assert "הליכה בגורדון" in listed and "12:00" in listed
        r = await say(db, "לבטל את הסקר")
        assert r["text"].startswith(load_copy("event_ideas", "chat_scheduled_cancelled", when="x")[:5])
        assert (await db.list_scheduled_by_type("idea_check"))[0]["status"] == "cancelled"
        d, t = _due_now()
        rid = (await db.list_scheduled_by_type("idea_check"))[0]["id"]
        await db.update_scheduled_message(rid, scheduled_date=d, scheduled_time=t)
        await calendar_handler.check_and_send_due_messages(ctx(db))
        assert sent == []
    run(tmp_path, body)


def test_the_events_page_shows_it_and_can_cancel_it(tmp_path, monkeypatch, clock):
    fakes(monkeypatch)

    async def body(db):
        await say(db, f"סקר עניין מחר ב12: {IDEAS}")
        await say(db, "בדיקה")
        request = Request({"type": "http", "method": "GET", "path": "/events", "headers": [], "query_string": b"",
                           "session": {"authenticated": True}, "app": dash.app})
        html = (await dash.events_page(request, db)).body.decode()
        assert 'id="idea-checks"' in html and "12:00" in html and "cancelIdeaCheck(" in html
        rid = (await db.list_scheduled_by_type("idea_check"))[0]["id"]
        assert (await dash.event_ideas_scheduled_cancel(rid, admin({}), db)) == {"status": "ok"}
        assert (await db.get_scheduled_message(rid))["status"] == "cancelled"
        with pytest.raises(Exception):
            await dash.event_ideas_scheduled_cancel(rid, SimpleNamespace(session={}), db)
    run(tmp_path, body)


# ── who ──

def test_operator_only_rules_are_unchanged(tmp_path, monkeypatch, clock):
    from bot.handlers import event_requests

    fakes(monkeypatch)
    monkeypatch.setattr(event_requests, "ADMIN_IDS", [999])

    async def body(db):
        message = SimpleNamespace(text=f"סקר עניין מחר ב12: {IDEAS}", reply_text=AsyncMock(), message_thread_id=None,
                                  message_id=5, set_reaction=AsyncMock())
        u = SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=5, type="private"),
                            effective_user=SimpleNamespace(id=5, is_bot=False, first_name="x", last_name=None, username=None))
        await event_requests.handle_event_request(u, SimpleNamespace(bot_data={"db": db}, bot=SimpleNamespace(id=1, username="b")))
        message.reply_text.assert_not_awaited()
        assert await db.get_idea_chat_pending(platform="telegram", user_id="5") is None
    run(tmp_path, body)
    assert json  # (imported for readers of the payload)


# ── fixing it before it goes out ──

THREE = "סקר עניין מחר ב12: הליכה בגורדון, ערב משחקי קופסה, טיול לירושלים"


def titles(text):
    """The idea titles of a preview: each card's first line (the event card's 📅 line)."""
    return re.findall(r"^📅 (.+)$", text, re.M)


@pytest.mark.parametrize("fix,want_titles,want_time", [
    ("תשנה ל-14", ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לירושלים"], "30.11 בשעה 14:00"),
    ("תעביר למחר ב-10", ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לירושלים"], "30.11 בשעה 10:00"),
    ("תוריד את 2", ["הליכה בגורדון", "טיול לירושלים"], "30.11 בשעה 12:00"),
    ("תוסיף: ערב קריוקי", ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לירושלים", "ערב קריוקי"], "12:00"),
    ("3 במקום: טיול לצפון", ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לצפון"], "12:00"),
    ("רשימה חדשה: סדנת קרמיקה, ערב סרטים", ["סדנת קרמיקה", "ערב סרטים"], "12:00"),
])
def test_each_fix_to_the_preview_shows_the_new_preview(tmp_path, monkeypatch, clock, fix, want_titles, want_time):
    sent, *_ = fakes(monkeypatch)

    async def body(db):
        await say(db, THREE)
        r = await say(db, fix)
        assert titles(r["text"]) == want_titles and want_time in r["text"]
        assert [a for _, a in r["buttons"]] == ["test", "real", "cancel"]
        await say(db, "בדיקה")
        row = (await db.list_scheduled_by_type("idea_check"))[0]
        assert [i["title"] for i in json.loads(row["poll_options"])["ideas"]] == want_titles
        assert sent == []
    run(tmp_path, body)


@pytest.mark.parametrize("fix,key", [("תוריד את 9", "chat_edit_help"), ("3 במקום:", "chat_edit_help"),
                                     ("תוריד את 1 ו-2 ו-3", "chat_edit_empty"), ("תוסיף:", "chat_edit_help")])
def test_a_fix_it_cannot_apply_gets_one_line_and_changes_nothing(tmp_path, monkeypatch, clock, fix, key):
    fakes(monkeypatch)

    async def body(db):
        await say(db, THREE)
        assert (await say(db, fix))["text"] == load_copy("event_ideas", key)
        assert titles((await say(db, "היום ב20:30"))["text"]) == ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לירושלים"]
    run(tmp_path, body)


def test_a_fix_to_an_approved_check_holds_it_until_approved_again(tmp_path, monkeypatch, clock):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await say(db, THREE)
        await say(db, "אמיתי")
        rid = (await db.list_scheduled_by_type("idea_check"))[0]["id"]
        r = await say(db, "תוריד את 1")
        assert load_copy("event_ideas", "chat_edit_reapprove") in r["line"]
        assert titles(r["text"]) == ["ערב משחקי קופסה", "טיול לירושלים"]
        assert (await db.get_scheduled_message(rid))["status"] == "draft"
        d, t = _due_now()
        await db.update_scheduled_message(rid, scheduled_date=d, scheduled_time=t)
        await calendar_handler.check_and_send_due_messages(ctx(db))
        assert sent == [] and not poll.await_count  # neither the old nor the unapproved content went out
        assert (await say(db, "אמיתי היום ב20:30"))["text"].startswith(load_copy("event_ideas", "chat_scheduled", n=2,
            when=idea_schedule.when_text(datetime(2026, 11, 29, 20, 30, tzinfo=IL)),
            where=load_copy("event_ideas", "chat_where_real"))[:6])
        row = await db.get_scheduled_message(rid)
        assert row["status"] == "scheduled" and (row["scheduled_date"], row["scheduled_time"]) == ("2026-11-29", "20:30")
        assert len(await db.list_scheduled_by_type("idea_check")) == 1  # the same check, not a second one
        await db.update_scheduled_message(rid, scheduled_date=d, scheduled_time=t)
        await calendar_handler.check_and_send_due_messages(ctx(db))
        assert poll.await_args.args[2] == ["ערב משחקי קופסה", "טיול לירושלים"]  # only the new content
        assert "הליכה בגורדון" not in sent[0][1]["text"]
    run(tmp_path, body)


def test_a_fixed_check_can_be_cancelled_and_a_time_fix_keeps_its_day(tmp_path, monkeypatch, clock):
    fakes(monkeypatch)

    async def body(db):
        await say(db, THREE)
        await say(db, "בדיקה")
        r = await say(db, "תשנה ל-14")
        assert "30.11 בשעה 14:00" in r["text"]
        assert (await say(db, "ביטול"))["text"] == load_copy("event_ideas", "chat_cancelled")
        assert (await db.list_scheduled_by_type("idea_check"))[0]["status"] == "cancelled"
    run(tmp_path, body)


def test_with_several_scheduled_a_fix_lists_them_instead_of_guessing(tmp_path, monkeypatch, clock):
    fakes(monkeypatch)

    async def body(db):
        for when in ("מחר ב12", "מחר ב13"):
            await say(db, f"סקר עניין {when}: {IDEAS}")
            await say(db, "בדיקה")
        r = await say(db, "תוריד את 1")
        assert r["text"].startswith(load_copy("event_ideas", "chat_scheduled_intro"))
        assert {x["status"] for x in await db.list_scheduled_by_type("idea_check")} == {"scheduled"}
    run(tmp_path, body)


def test_after_it_went_out_he_is_told_a_poll_cannot_change(tmp_path, monkeypatch, clock):
    fakes(monkeypatch)

    async def body(db):
        rid = await _scheduled(db)
        await db.mark_message_sent(rid, 0)
        assert (await say(db, "תוריד את 1"))["text"] == load_copy("event_ideas", "chat_edit_after_sent")
        assert await say(db, "היי") == idea_chat.NOT_OURS
    run(tmp_path, body)


def test_the_events_page_edits_and_saving_is_his_approval(tmp_path, monkeypatch, clock):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await say(db, THREE)
        await say(db, "בדיקה")
        await say(db, "תוריד את 3")  # held, waiting for approval
        rid = (await db.list_scheduled_by_type("idea_check"))[0]["id"]
        request = Request({"type": "http", "method": "GET", "path": "/events", "headers": [], "query_string": b"",
                           "session": {"authenticated": True}, "app": dash.app})
        html = (await dash.events_page(request, db)).body.decode()
        assert f'id="check-ideas-{rid}"' in html and load_copy("event_ideas", "page_scheduled_held") in html
        assert "הליכה בגורדון ביום" not in html and 'value="2026-11-30T12:00"' in html
        r = await dash.event_ideas_scheduled_save(rid, admin({"ideas": "ערב קריוקי, חיפה\nפיקניק ביום שישי",
                                                              "at": "2026-12-01T18:00"}), db)
        assert r == {"status": "ok"}
        row = await db.get_scheduled_message(rid)
        ideas = json.loads(row["poll_options"])["ideas"]
        assert row["status"] == "scheduled" and (row["scheduled_date"], row["scheduled_time"]) == ("2026-12-01", "18:00")
        assert [(i["title"], i["city"], i["when_text"]) for i in ideas] == [("ערב קריוקי", "חיפה", None),
                                                                           ("פיקניק", None, "ביום שישי")]
        for bad in ({"ideas": "", "at": "2026-12-01T18:00"}, {"ideas": "x", "at": "2026-11-29T09:00"},
                    {"ideas": "x", "at": "2027-06-01T09:00"}, {"ideas": "x", "at": "nonsense"}):
            with pytest.raises(Exception):
                await dash.event_ideas_scheduled_save(rid, admin(bad), db)
        assert (await db.get_scheduled_message(rid))["scheduled_time"] == "18:00"
        with pytest.raises(Exception):
            await dash.event_ideas_scheduled_save(rid, SimpleNamespace(session={}), db)
        assert sent == []
    run(tmp_path, body)
