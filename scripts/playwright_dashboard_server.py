"""Start a disposable dashboard server for Playwright tests."""

import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import uvicorn

from bot.database.db import Database
from bot.utils import question_bank


async def _prepare_db(db_path: str) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            candidate.unlink()

    db = Database(str(path))
    await db.init()
    try:
        await db.upsert_forum_topic(4037, "הפינה של בוטסון")
        await db.upsert_forum_topic(341, "עדכונים")
        await db.upsert_verified_forum_topic(4037, "הפינה של בוטסון", "botson_corner", "playwright")
        await db.upsert_verified_forum_topic(341, "עדכונים", "welcome", "playwright")
        await db.set_handler_routing("trivia_round", 4037, [])
        await db.set_handler_routing("trivia_warmup", 4037, [])
        await db.set_handler_routing("emoji_puzzle", 4037, [])

        marker = "warmup-rsvp:playwright-dashboard"
        await db.create_scheduled_message(
            text="חימום משחק בדיקה — לחצו כדי לקבל תזכורת",
            message_type="trivia_warmup_rsvp",
            channel_topic_id=4037,
            target_group="main",
            scheduled_date="2099-01-01",
            scheduled_time="20:00",
            poll_options=json.dumps({
                "min_ready_players": 2,
                "game_time": "21:00",
                "theme_label": "בדיקה",
                "activity_label": "טריוויה בדיקה",
                "warmup_marker": marker,
            }, ensure_ascii=False),
            status="scheduled",
        )
        await db.create_scheduled_message(
            text="",
            message_type="trivia_round",
            channel_topic_id=4037,
            target_group="main",
            scheduled_date="2099-01-01",
            scheduled_time="21:00",
            poll_options=json.dumps({
                "theme_label": "בדיקה",
                "categories": [],
                "question_count": 5,
                "min_ready_players": 2,
                "activity_label": "טריוויה בדיקה",
                "warmup_marker": marker,
            }, ensure_ascii=False),
            status="scheduled",
        )
        await _seed_questions(db)
        await _seed_events(db)
    finally:
        await db.close()


async def _seed_questions(db: Database) -> None:
    """The phone page (/questions): two waiting questions, spares to swap in, a post that is set."""
    await question_bank.ensure_schema(db)
    today = datetime.now(ZoneInfo("Asia/Jerusalem")).date()

    def day(n: int) -> str:
        return (today + timedelta(days=n)).isoformat()

    await question_bank.insert_rows(db, "playwright", [
        {"text": "איזו תלבושת מסרט או מסדרה נשארה לכם בזיכרון?", "category_key": "movies",
         "slot_date": day(1), "slot_time": "18:00", "status": "proposed"},
        {"text": "איזה מאכל אתם מכינים רק כשבאים אורחים?", "category_key": "movies",
         "slot_date": None, "slot_time": None, "status": "backup"},
        {"text": "איזה שיר קיבל אצלכם חיים חדשים דווקא בהופעה חיה?", "category_key": "movies",
         "slot_date": day(3), "slot_time": "18:00", "status": "proposed"},
        {"text": "באיזה משחק נהניתם לבחור בגדים לדמות?", "category_key": "movies",
         "slot_date": None, "slot_time": None, "status": "whatsapp"},
    ], {"movies": 54})
    await db.create_scheduled_message(
        text="בוקר טוב! איך נפתח השבוע אצלכם?", message_type="morning", channel_topic_id=4037,
        target_group="main", scheduled_date=day(2), scheduled_time="08:30", status="scheduled")
    # Written by an agent for WhatsApp: a draft that waits for the operator.
    await db.create_scheduled_message(
        text="איזה ריח מחזיר אתכם ישר לילדות?", message_type="discussion", channel_topic_id=None,
        target_group="whatsapp", scheduled_date=day(5), scheduled_time="17:00", status="draft")


async def _seed_events(db: Database) -> None:
    """Two member requests that wait, one whose day passed, and one published event with sign-ups."""
    now = datetime.now(ZoneInfo("Asia/Jerusalem"))

    def day(n: int) -> str:
        return (now.date() + timedelta(days=n)).isoformat()

    async def request(title: str, when: str, **fields) -> None:
        rid = await db.create_event_request(
            token=title, platform="telegram", requester_id="5", requester_name="דנה",
            created_at=now.isoformat(), expires_at=now.isoformat())
        await db.update_event_request(rid, status="submitted", title=title, event_date=when, event_time="19:30",
                                      place_type="in_person", submitted_at=now.isoformat(), **fields)

    await request("מפגש חברתי ואולי משחקי קופסא", day(4), location="פאב בתל אביב", organizer="יואב",
                  cover_path="covers/playwright-event.png", link="https://example.com/event",
                  description="מי שרוצה מביא משחק.\nיושבים בקומה השנייה, ליד החלון.")
    await request("ערב סרט", day(6), location="חיפה")
    await request("אירוע שכבר עבר", day(-2), location="חיפה")
    event_id = await db.create_event("טיול בוקר בפארק", "", day(8), "09:00", "פארק הירקון", 0)
    await db.update_event(event_id, message_id=77, tg_chat_id=int(os.environ.get("GROUP_ID", "0")))
    await db.update_event_rsvp(event_id, 5, "yes")
    await db.update_event_rsvp(event_id, 6, "maybe")


if __name__ == "__main__":
    db_path = os.environ.get("DB_PATH", "./data/playwright-dashboard.db")
    asyncio.run(_prepare_db(db_path))
    uvicorn.run(
        "dashboard.app:app",
        host="127.0.0.1",
        port=int(os.environ.get("DASHBOARD_PORT", "3978")),
        reload=False,
    )
