"""The WhatsApp question stock refills itself for approval and never runs out silently.

2026-12-25: the quiet-group job found nothing to send two days running. Spares only ever
went to Telegram days, and an empty stock ended in a log line.
"""

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from bot.database.db import Database
from bot.handlers import question_bank as handler
from bot.utils import publishing_view, web_push
from bot.utils import question_bank as qb
from bot.utils.copy import load_copy_block
from dashboard import app as dash

CFG = {"enabled": True, "whatsapp_source": True, "whatsapp_min_ready": 2, "theme_overlap": 0}
TEXTS = ["איזה סרט הייתם רואים שוב רק בשביל הפסקול?", "באיזו שורה אתם יושבים באולם ריק?",
         "איזה פינוק מהעבודה אתם זוכרים עד היום?"]


def run(tmp_path, body):
    async def scenario():
        db = Database(str(tmp_path / "q.db"))
        await db.init()
        await qb.ensure_schema(db)
        try:
            return await body(db)
        finally:
            await db.close()
    return asyncio.run(scenario())


async def spares(db, texts=TEXTS):
    return await qb.insert_rows(db, "b", [{"text": t, "category_key": "movies", "status": "backup"} for t in texts],
                                {"movies": 54})


def test_low_stock_offers_spares_and_nothing_reaches_botty_before_approval(tmp_path):
    async def body(db):
        ids = await spares(db)
        offered = await qb.fill_whatsapp(db, CFG, date.today())
        assert [r["id"] for r in offered] == ids[:2]
        assert await qb.whatsapp_pick(db) is None
        assert await qb.fill_whatsapp(db, CFG, date.today()) == []  # waiting ones count as stock
        assert (await qb.act(db, ids[0], "approve", CFG))["ok"]
        assert (await qb.whatsapp_pick(db))["id"] == ids[0]
        assert (await qb.get(db, ids[0]))["scheduled_msg_id"] is None  # not sent to Telegram
    run(tmp_path, body)


def test_edit_swap_and_remove(tmp_path):
    async def body(db):
        ids = await spares(db)
        await qb.fill_whatsapp(db, CFG, date.today())
        await qb.act(db, ids[0], "edit", CFG, text="  הנוסח   שלי ")
        assert (await qb.whatsapp_pick(db))["text"] == "הנוסח שלי"
        swapped = await qb.act(db, ids[1], "swap", CFG)
        assert swapped["row"]["status"] == "replaced"
        assert swapped["replacement"]["id"] == ids[2] and swapped["replacement"]["status"] == "wa_proposed"
        await qb.act(db, ids[2], "skip", CFG)
        assert (await qb.get(db, ids[2]))["status"] == "rejected"
    run(tmp_path, body)


def test_whatsapp_drafts_in_the_calendar_count_as_stock(tmp_path):
    async def body(db):
        await spares(db)
        for days, n in ((1, 0), (2, 1), (-1, 2)):
            await db.create_scheduled_message(TEXTS[n], "custom", None, "whatsapp",
                                              (date.today() + timedelta(days=days)).isoformat(), "17:00", status="draft")
        assert await qb.fill_whatsapp(db, CFG, date.today()) == []
    run(tmp_path, body)


def test_the_fill_job_notifies_the_phone(tmp_path, monkeypatch):
    pushed = []

    async def push(db, key, **fmt):
        pushed.append((key, fmt))

    monkeypatch.setattr(handler, "_push", push)

    async def body(db):
        await spares(db)
        await handler._autofill(db, CFG)
    run(tmp_path, body)
    assert ("push_whatsapp", {"count": 2}) in pushed


def test_the_page_shows_the_offer_with_whatsapp_actions():
    copy = load_copy_block("question_bank", default={})
    view = publishing_view.build(today=date.today(), messages=[], copy=copy, topic_names={54: "סרטים"}, bank=[
        {"id": 7, "text": TEXTS[0], "topic_id": 54, "status": "wa_proposed", "slot_date": None}])
    [item] = view["waiting"]
    assert item["where"] == copy["page_where_whatsapp"] and item["when"] == copy["page_when_botti"]
    assert [q["key"] for q in item["quick"]] == ["approve_botti", "swap", "skip_botti"]
    assert not any("missing" in q["label"] for q in item["quick"] + item["actions"])


def test_an_empty_stock_tells_the_operator(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTSON_AGENT_API_TOKEN", "t")
    monkeypatch.setattr(dash, "get_settings", lambda: {"whatsapp_quiet_question": {"enabled": True}})
    told = []

    async def notify(db, title, body, *a, **k):
        told.append(body)
        return 1

    monkeypatch.setattr(web_push, "notify", notify)

    async def payload():
        return {"target": "whatsapp"}

    request = SimpleNamespace(headers={"authorization": "Bearer t", "content-type": "application/json"},
                              query_params={}, json=payload, session={}, state=SimpleNamespace())

    async def body(db):
        with pytest.raises(HTTPException) as error:
            await dash.whatsapp_quiet_question(request, db)
        assert error.value.status_code == 404
    run(tmp_path, body)
    assert told == [load_copy_block("question_bank", default={})["push_whatsapp_empty"]]
