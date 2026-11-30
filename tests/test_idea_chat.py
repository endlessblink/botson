"""The operator starts an interest check by chatting with a bot in private. Every send is fake."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from bot.handlers import event_requests
from bot.utils import event_ideas, idea_chat, idea_post, shared_events
from bot.utils.copy import load_copy
from dashboard import app as dash
from tests.test_event_ideas import MAIN, TEST, WA_MAIN, WA_TEST, answer, env, fakes, run  # noqa: F401

NOAM = "סקר עניין: הליכה בגורדון ביום שישי, ערב משחקי קופסה, טיול לירושלים"
OP = "1@lid"


async def say(db, text, user="op"):
    return await idea_chat.handle(db, platform="whatsapp", user_id=user, text=text, bot_factory=lambda: object())


# ── recognising and splitting ──

@pytest.mark.parametrize("text", [
    NOAM, "סקר עניין\nהליכה בגורדון\nערב משחקים", "רוצה לבדוק עניין: ערב קריוקי, פיקניק",
    "בדיקת עניין - סדנת קרמיקה, ערב סרטים", "סקר עניין",
])
def test_requests_are_recognised(text):
    assert idea_chat.asks_to_start(text)


@pytest.mark.parametrize("text", [
    "ערב משחקים ביום חמישי ב-20:00, מי בא?", "מעניין לבדוק את המסעדה החדשה", "איך מוסיפים מורשה?",
    "תוצאות המשחק אתמול", "היי בוטי",
])
def test_near_misses_are_not(text):
    assert not idea_chat.asks_to_start(text)
    assert not idea_chat.asks_for_results(text)


def test_noams_message_is_split_into_titles_with_when_and_city():
    ideas = idea_chat.ideas_in_request(NOAM)
    assert [i["title"] for i in ideas] == ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לירושלים"]
    assert ideas[0]["when_text"] == "ביום שישי" and ideas[2]["city"] is None  # "to Jerusalem" is not where it is
    lines = idea_chat.ideas_in_request("סקר עניין\n1. ערב סרטים בתל אביב\n2) פיקניק, חיפה\n- סדנה 12/1")
    assert [(i["title"], i["city"], i["when_text"]) for i in lines] == [
        ("ערב סרטים", "תל אביב", None), ("פיקניק", "חיפה", None), ("סדנה", None, "12/1")]


def test_titles_keep_the_configured_length():
    long = "סקר עניין: " + "א" * 200
    assert len(idea_chat.ideas_in_request(long)[0]["title"]) == event_ideas.cfg()["title_max_chars"]


# ── the conversation ──

def test_the_preview_is_exactly_the_post_and_nothing_is_saved_before_the_answer(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        r = await say(db, NOAM)
        ideas = idea_chat.ideas_in_request(NOAM)
        assert r["status"] == "preview" and all(idea_post.whatsapp_card(i) in r["text"] for i in ideas)
        assert "📅 הליכה בגורדון" in r["text"] and "📅 טיול לירושלים" in r["text"]
        assert [a for _, a in r["buttons"]] == ["test", "real", "cancel"]
        assert await db.list_event_ideas() == [] and sent == [] and not poll.await_count
    run(tmp_path, body)


@pytest.mark.parametrize("word,where,tg_chat,wa_chat", [("בדיקה", "test", TEST, WA_TEST), ("אמיתי", "real", MAIN, WA_MAIN)])
def test_test_and_real_publish_only_these_ideas_where_asked(tmp_path, monkeypatch, word, where, tg_chat, wa_chat):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        old = await db.create_event_idea(title="רעיון ישן")  # already open from the dashboard: not in this post
        await say(db, NOAM)
        r = await say(db, word)
        assert r["text"].startswith(load_copy("event_ideas", "chat_published", n=3,
                                              where=load_copy("event_ideas", f"chat_where_{where}")))
        assert "https://botson.example/events#ideas-card" in r["text"]
        assert sent[0][1]["chat_id"] == tg_chat and poll.await_args.args[0] == wa_chat
        assert poll.await_args.args[2] == ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לירושלים"]
        assert "רעיון ישן" not in sent[0][1]["text"]
        titles = {i["title"]: i["status"] for i in await db.list_event_ideas()}
        assert titles == {"רעיון ישן": "open", "הליכה בגורדון": "open", "ערב משחקי קופסה": "open", "טיול לירושלים": "open"}
        assert old
        assert (await say(db, word)) == idea_chat.NOT_OURS  # answered once: a second "yes" posts nothing
        assert len(sent) == 3  # one card per idea
    run(tmp_path, body)


def test_cancel_saves_and_sends_nothing(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await say(db, NOAM)
        assert (await say(db, "ביטול"))["text"] == load_copy("event_ideas", "chat_cancelled")
        assert await db.list_event_ideas() == [] and sent == [] and not poll.await_count
    run(tmp_path, body)


def test_an_unclear_short_reply_gets_a_reminder_and_a_long_one_passes_by(tmp_path, monkeypatch):
    sent, *_ = fakes(monkeypatch)

    async def body(db):
        await say(db, NOAM)
        assert (await say(db, "כן"))["text"] == load_copy("event_ideas", "chat_answer_hint")
        assert await say(db, "ערב משחקים ביום חמישי ב-20:00 אצלי בבית, מביאים נשנושים") == idea_chat.NOT_OURS
        assert (await say(db, "בדיקה"))["text"].startswith(load_copy("event_ideas", "chat_published", n=3,
                                                                     where=load_copy("event_ideas", "chat_where_test")))
    run(tmp_path, body)


def test_the_preview_expires(tmp_path, monkeypatch):
    sent, *_ = fakes(monkeypatch)

    async def body(db):
        await say(db, NOAM)
        later = idea_chat._now() + timedelta(minutes=int(idea_chat.chat_cfg()["expire_minutes"]) + 1)
        monkeypatch.setattr(idea_chat, "_now", lambda: later)
        assert (await say(db, "אמיתי"))["text"] == load_copy("event_ideas", "chat_expired")
        assert sent == [] and await db.list_event_ideas() == []
    run(tmp_path, body)


def test_no_ideas_in_the_message_asks_once(tmp_path, monkeypatch):
    fakes(monkeypatch)

    async def body(db):
        assert (await say(db, "סקר עניין"))["text"] == load_copy("event_ideas", "chat_ask_ideas")
        r = await say(db, "ערב קריוקי\nפיקניק בפארק")
        assert "📅 ערב קריוקי" in r["text"] and "📅 פיקניק בפארק" in r["text"]
        assert (await say(db, "סקר עניין"))["text"] == load_copy("event_ideas", "chat_ask_ideas")
        assert (await say(db, "   "))["text"] == load_copy("event_ideas", "chat_no_ideas")  # once, then it stops
        assert await say(db, "סתם הודעה") == idea_chat.NOT_OURS
    run(tmp_path, body)


def test_too_many_ideas_are_cut_to_the_limit_and_said(tmp_path, monkeypatch):
    fakes(monkeypatch)
    limit = idea_chat._max()

    async def body(db):
        r = await say(db, "סקר עניין: " + ", ".join(f"רעיון {i}" for i in range(limit + 2)))
        assert load_copy("event_ideas", "chat_too_many", n=limit, dropped=2) in r["text"]
        assert f"📅 רעיון {limit - 1}" in r["text"] and f"📅 רעיון {limit}" not in r["text"]
    run(tmp_path, body)


def test_results_come_from_the_events_page_data(tmp_path, monkeypatch):
    fakes(monkeypatch)

    async def body(db):
        assert (await say(db, "מה יצא בסקר?"))["text"] == load_copy("event_ideas", "chat_results_none")
        iid = await db.create_event_idea(title="ערב קריוקי", city="חיפה")
        await answer(db, iid, "רון")
        await event_ideas.toggle_from_telegram(db, iid, 77, "דנה")
        r = await say(db, "תוצאות הסקר")
        assert "ערב קריוקי" in r["text"] and "רון" in r["text"] and "דנה" in r["text"]
        assert ": 2 · " in r["text"] and "https://botson.example/events#ideas-card" in r["text"]
    run(tmp_path, body)


def test_each_person_has_their_own_question(tmp_path, monkeypatch):
    sent, *_ = fakes(monkeypatch)

    async def body(db):
        await say(db, NOAM, user="op")
        assert await say(db, "אמיתי", user="someone-else") == idea_chat.NOT_OURS
        assert sent == []
    run(tmp_path, body)


# ── WhatsApp, through Botty ──

def _req(payload, agent=True):
    async def j():
        return payload
    return SimpleNamespace(headers={"authorization": "Bearer tok"} if agent else {}, json=j, session={},
                           state=SimpleNamespace())


def test_botty_endpoint_is_for_the_operator_in_private_only(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        r = await dash.agent_idea_chat(_req({"chat_id": OP, "requester": OP, "operator": True, "text": NOAM}), db)
        assert r == {"status": "sent"}  # sent to his chat as the group will get it; Botty sends nothing
        assert [c.args[0] for c in text.await_args_list] == [OP] * 4 and poll.await_args.args[0] == OP
        plain = await dash.agent_idea_chat(_req({"chat_id": "2@lid", "requester": "2@lid", "operator": True, "text": "היי"}), db)
        assert plain == idea_chat.NOT_OURS
        for payload, code in (({"chat_id": "5@lid", "requester": "5@lid", "operator": False, "text": NOAM}, 403),
                              ({"chat_id": WA_MAIN, "requester": OP, "operator": True, "text": NOAM}, 403)):
            with pytest.raises(HTTPException) as e:
                await dash.agent_idea_chat(_req(payload), db)
            assert e.value.status_code == code
        with pytest.raises(HTTPException) as e:
            await dash.agent_idea_chat(_req({"chat_id": OP, "requester": OP, "operator": True, "text": NOAM}, agent=False), db)
        assert e.value.status_code == 401
    run(tmp_path, body)


# ── Telegram, a private chat with Botson ──

def update(text, *, user=999, kind="private", chat=999):
    message = SimpleNamespace(text=text, reply_text=AsyncMock(), message_thread_id=None, message_id=5, set_reaction=AsyncMock())
    return SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=user, is_bot=False, first_name="x",
                                                                                   last_name=None, username=None),
                           effective_chat=SimpleNamespace(id=chat, type=kind))


def ctx(db):
    return SimpleNamespace(bot_data={"db": db}, bot=SimpleNamespace(id=1, username="b", send_message=AsyncMock()))


def test_telegram_admin_gets_the_preview_with_buttons_and_a_button_publishes(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)
    monkeypatch.setattr(event_requests, "ADMIN_IDS", [999])

    async def body(db):
        u, c = update(NOAM), ctx(db)
        await event_requests.handle_event_request(u, c)
        # the cards, as the group gets them, to his private chat; then the line with the answer buttons
        assert [kw["chat_id"] for _, kw in sent] == [999] * 3 and sent[0][1]["text"].startswith("📅 הליכה בגורדון")
        kw = c.bot.send_message.await_args.kwargs
        assert kw["chat_id"] == 999 and kw["disable_web_page_preview"] is True
        assert [b[0].callback_data for b in kw["reply_markup"].inline_keyboard] == ["ideachat_test", "ideachat_real", "ideachat_cancel"]
        sent.clear()
        msg = SimpleNamespace(chat=SimpleNamespace(type="private"), reply_text=AsyncMock())
        q = SimpleNamespace(data="ideachat_test", message=msg, answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
        stranger = SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=5))
        await event_requests.handle_idea_chat_button(stranger, ctx(db))
        assert sent == [] and not msg.reply_text.await_count  # someone else's tap does nothing
        await event_requests.handle_idea_chat_button(SimpleNamespace(callback_query=q, effective_user=SimpleNamespace(id=999)), ctx(db))
        assert sent[0][1]["chat_id"] == TEST and "events#ideas-card" in msg.reply_text.await_args.args[0]
    run(tmp_path, body)


def test_telegram_members_and_groups_get_what_they_got_before(tmp_path, monkeypatch):
    sent, *_ = fakes(monkeypatch)
    monkeypatch.setattr(event_requests, "ADMIN_IDS", [999])
    monkeypatch.setattr(event_requests, "GROUP_ID", MAIN)

    async def body(db):
        member = update(NOAM, user=5, chat=5)
        await event_requests.handle_event_request(member, ctx(db))
        member.effective_message.reply_text.assert_not_awaited()
        group = update("@b " + NOAM, kind="supergroup", chat=MAIN)
        await event_requests.handle_event_request(group, ctx(db))
        group.effective_message.reply_text.assert_not_awaited()
        assert await db.get_idea_chat_pending(platform="telegram", user_id="5") is None
    run(tmp_path, body)


def test_telegram_trusted_link_still_works_for_the_admin(tmp_path, monkeypatch):
    monkeypatch.setattr(event_requests, "ADMIN_IDS", [999])

    async def body(db):
        u = update("איך מוסיפים מורשה?")
        await event_requests.handle_event_request(u, ctx(db))
        assert "events#" in u.effective_message.reply_text.await_args.args[0]
    run(tmp_path, body)


# ── one described idea (Noam's first real try, 2026-11-30) ──

PUB = 'אני רוצה לעשות סקר על פאב קוויז: תחרות טריוויה בין קבוצות שנערכת בפאב באווירה מדהימה, בר גיורא בת"א. עולה 60 ש"ח, 15.12 עד 6 שחקנים'


def test_noams_pub_quiz_message_is_one_idea_with_its_details(tmp_path, monkeypatch):
    fakes(monkeypatch)
    assert idea_chat.asks_to_start(PUB)
    (idea,) = idea_chat.ideas_in_request(PUB)
    assert idea["title"] == "פאב קוויז" and idea["when_text"] == "15.12" and idea["city"] == "תל אביב"
    assert '60 ש"ח' in idea["description"] and "עד 6 שחקנים" in idea["description"]

    async def body(db):
        r = await say(db, PUB)
        assert "📅 פאב קוויז" in r["text"] and "עד 6 שחקנים" in r["text"]
        assert "1. " not in r["text"] and "/welcome" not in r["text"]
    run(tmp_path, body)


@pytest.mark.parametrize("text,title", [
    ("סקר על ערב קריוקי", "ערב קריוקי"),
    ("רוצה לעשות סקר על סדנת קרמיקה: בסטודיו בחיפה, 80 ש\"ח", "סדנת קרמיקה"),
    ("סקר לטיול זריחה במצדה", "טיול זריחה במצדה"),
    ("לבדוק אם יש עניין בערב סרטים בבית", "ערב סרטים בבית"),
    ("מי מתעניין בפיקניק בפארק הירקון?", "פיקניק בפארק הירקון"),
])
def test_the_natural_ways_of_asking(text, title):
    assert idea_chat.asks_to_start(text), text
    assert [i["title"] for i in idea_chat.ideas_in_request(text)] == [title]


@pytest.mark.parametrize("text", [
    "ערב משחקי קופסה אצלי ביום חמישי ב-20:00, בסוף נעשה סקר על המשחק הבא",
    "מפגש בפארק ביום שישי, מביאים אוכל. מי שרוצה לעשות סקר על המקום הבא, דברו איתי",
    "הופעה בברבי ב-12.12, כרטיסים ב-80 ש\"ח, נבדוק בקבוצה מי מתעניין בהסעה",
])
def test_an_event_text_that_mentions_a_poll_in_passing_is_not_a_request(text):
    assert not idea_chat.asks_to_start(text), text


def test_clear_lists_still_split_and_a_sentence_does_not():
    assert len(idea_chat.ideas_in_request(NOAM)) == 3
    assert len(idea_chat.ideas_in_request("סקר עניין\n1. ערב סרטים\n2. פיקניק\n3. סדנה")) == 3
    assert len(idea_chat.ideas_in_request("סקר עניין: ערב קריוקי, פיקניק בפארק")) == 2
    (one,) = idea_chat.ideas_in_request("סקר עניין: ערב טריוויה בפאב עם פרסים לקבוצה המנצחת, מתחילים בשמונה. מביאים חברים")
    assert one["title"] == "ערב טריוויה בפאב עם פרסים לקבוצה" and "מביאים חברים" in one["description"]


def test_the_description_goes_out_with_the_post(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await say(db, PUB)
        await say(db, "בדיקה")
        assert "עד 6 שחקנים" in sent[0][1]["text"] and "עד 6 שחקנים" in text.await_args.args[1]
        assert poll.await_args.args[2] == shared_events.poll_options()
        (saved,) = await db.list_event_ideas()
        assert saved["city"] == "תל אביב" and saved["when_text"] == "15.12" and "60" in saved["description"]
    run(tmp_path, body)


# ── the same card, picture and separate poll as an event (Noam, 2026-11-30) ──

def test_the_card_is_the_event_card_for_the_same_fields(tmp_path, monkeypatch):
    (idea,) = idea_chat.ideas_in_request(PUB)
    fields = idea_post.card_fields(idea)
    assert idea_post.whatsapp_card(idea) == shared_events.format_card(**fields)
    card = idea_post.whatsapp_card(idea).split("\n")
    assert card[0] == "📅 פאב קוויז" and card[1].startswith("🕒 יום ") and "15.12" in card[1]
    assert card[2] == shared_events.load_copy("member_events", "card_where", location="בר גיורא, תל אביב")
    assert "15.12" not in idea["description"] and "אני רוצה" not in idea["description"]


def test_the_group_gets_the_card_then_the_poll_as_its_own_message(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await say(db, PUB)
        await say(db, "בדיקה")
        (card_tg,) = sent
        (idea,) = await db.list_event_ideas()
        assert card_tg[1]["text"] == idea_post.telegram_card(idea)[0] and "http" not in card_tg[1]["text"]
        assert text.await_args.args[1] == idea_post.whatsapp_card(idea) and "http" not in text.await_args.args[1]
        assert poll.await_args.args[1] == load_copy("event_ideas", "wa_poll_question_one")
        assert poll.await_args.args[2] == shared_events.poll_options() and poll.await_args.kwargs == {"multiple": False}
    run(tmp_path, body)


def test_three_ideas_are_three_cards_then_one_multi_answer_poll(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        await say(db, NOAM)
        await say(db, "אמיתי")
        assert [c.args[1].split("\n")[0] for c in text.await_args_list] == ["📅 הליכה בגורדון", "📅 ערב משחקי קופסה", "📅 טיול לירושלים"]
        assert poll.await_args.args[2] == ["הליכה בגורדון", "ערב משחקי קופסה", "טיול לירושלים"]
        assert poll.await_args.kwargs == {"multiple": True} and all("http" not in kw["text"] for _, kw in sent)
    run(tmp_path, body)


def test_the_private_preview_is_sent_the_same_way_with_one_line_and_no_link_card(tmp_path, monkeypatch):
    sent, text, poll = fakes(monkeypatch)

    async def body(db):
        r = await dash.agent_idea_chat(_req({"chat_id": OP, "requester": OP, "operator": True, "text": PUB}), db)
        assert r == {"status": "sent"}
        card, line = text.await_args_list
        assert card.args == (OP, idea_post.whatsapp_card(idea_chat.ideas_in_request(PUB)[0]))
        assert poll.await_args.args[0] == OP and poll.await_args.args[2] == shared_events.poll_options()
        assert line.args[0] == OP and line.kwargs == {"link_preview": False} and "/p/" in line.args[1]
        for word in ("chat_preview_intro", "chat_preview_poll"):
            assert load_copy("event_ideas", word) not in line.args[1]
        assert sent == []  # nothing in the groups
    run(tmp_path, body)


def test_one_idea_votes_count_in_and_maybe_apart_and_no_removes(tmp_path, monkeypatch):
    fakes(monkeypatch)

    async def body(db):
        await say(db, PUB)
        await say(db, "בדיקה")
        post = await db.get_idea_post(poll_stanza="POLL9")
        yes, maybe, no = shared_events.poll_options()
        (iid,) = [i["id"] for i in await db.list_event_ideas()]
        assert await event_ideas.whatsapp_vote(db, post, "a@lid", [yes], "דנה") == [iid]
        await event_ideas.whatsapp_vote(db, post, "b@lid", [maybe], "רון")
        await event_ideas.whatsapp_vote(db, post, "c@lid", [no], "גל")
        (row,) = await event_ideas.summary(db)
        assert row["names"]["whatsapp"] == ["דנה"] and row["maybe"] == ["רון"] and row["total"] == 1
    run(tmp_path, body)


def test_several_idea_votes_still_land_per_idea(tmp_path, monkeypatch):
    fakes(monkeypatch)

    async def body(db):
        await say(db, NOAM)
        await say(db, "בדיקה")
        post = await db.get_idea_post(poll_stanza="POLL9")
        ids = [i["id"] for i in await db.list_event_ideas()]
        assert await event_ideas.whatsapp_vote(db, post, "a@lid", ["הליכה בגורדון", "טיול לירושלים"], "דנה") == [ids[0], ids[2]]
        assert (await db.idea_interest_counts()) == {ids[0]: 1, ids[2]: 1}
    run(tmp_path, body)


def test_noams_pub_quiz_card_exactly(tmp_path, monkeypatch):
    monkeypatch.setattr(idea_chat, "_now", lambda: __import__("datetime").datetime(2026, 11, 30, 10, 0))
    (idea,) = idea_chat.ideas_in_request(PUB)
    assert idea_post.whatsapp_card(idea) == "\n".join([
        "📅 פאב קוויז",
        "🕒 יום שלישי, 15.12",
        "📍 בר גיורא, תל אביב",
        "",
        'תחרות טריוויה בין קבוצות שנערכת בפאב באווירה מדהימה. עולה 60 ש"ח, עד 6 שחקנים',
    ])
    assert "בר גיורא" not in idea["description"]


def test_an_event_card_without_a_time_has_no_dangling_separator_and_with_one_is_unchanged():
    base = dict(title="ערב", description=None, event_date="2026-12-15", location=None, link=None, by=None)
    assert shared_events.format_card(**base, event_time=None).split("\n")[1] == load_copy(
        "member_events", "card_when_no_time", day="שלישי", date="15.12")
    assert not shared_events.format_card(**base, event_time=None).split("\n")[1].endswith("· ")
    assert shared_events.format_card(**base, event_time="20:00").split("\n")[1] == load_copy(
        "member_events", "card_when", day="שלישי", date="15.12", time="20:00")


def test_a_long_clause_with_the_city_is_not_taken_for_a_venue():
    place, rest = idea_chat.place_clause("נפגשים בפארק הגדול ליד האגם הכחול בתל אביב, מביאים אוכל", "תל אביב")
    assert place is None and "בתל אביב" in rest
