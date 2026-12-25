"""The phone page says what really happened (phone flow check, 2026-12-25).

Found by walking through every flow: approving a question whose hour had passed said "approved" and the
post was then dropped as stale; swapping without a spare said "swapped"; taking back a post that had
already gone out marked it cancelled and put the question up for a second publication.
"""

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

import dashboard.app as dashboard_app
from bot.database.db import Database
from bot.utils import publishing_view
from bot.utils import question_bank as qb
from bot.utils.copy import load_copy_block

TZ = ZoneInfo("Asia/Jerusalem")
CFG = {"enabled": True, "target_group": "main",
       "slots": [{"day": d, "time": "18:00"} for d in range(7)]}
QUESTION = "מה הסרט שראיתם הכי הרבה פעמים?"


class HonestAnswerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.copy = load_copy_block("question_bank", default={}) or {}
        self.patches = [patch.object(dashboard_app, "DB_PATH", self.db_path),
                        patch.object(qb, "config", return_value=CFG),
                        patch.object(dashboard_app, "_question_bank_refill_if_low")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.client = TestClient(dashboard_app.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.client.post("/login", data={"password": dashboard_app.DASHBOARD_PASSWORD}, follow_redirects=False)

    def db(self, work):
        async def run():
            db = Database(self.db_path)
            await db.init()
            await qb.ensure_schema(db)
            try:
                return await work(db)
            finally:
                await db.close()
        return asyncio.run(run())

    def question(self, when):
        async def add(db):
            [row_id] = await qb.insert_rows(db, "b", [
                {"text": QUESTION, "category_key": "movies", "slot_date": when.date().isoformat(),
                 "slot_time": when.strftime("%H:%M"), "status": "proposed"}], {"movies": 54})
            return row_id
        return self.db(add)

    def act(self, row_id, action, **extra):
        return self.client.post("/api/question-bank/action", json={"id": row_id, "action": action, **extra})

    def row(self, row_id):
        return self.db(lambda db: qb.get(db, row_id))

    def messages(self):
        async def read(db):
            async with db._db.execute("SELECT * FROM scheduled_messages ORDER BY id") as cur:
                return [dict(r) for r in await cur.fetchall()]
        return self.db(read)

    def test_approving_after_its_hour_moves_the_question_and_says_so(self):
        row_id = self.question(datetime.now(TZ) - timedelta(hours=2))
        r = self.act(row_id, "edit", text="מה הסדרה שראיתם הכי הרבה פעמים?")
        self.assertEqual(r.status_code, 200)
        row = self.row(row_id)
        self.assertEqual(row["status"], "proposed")  # a new time was not approved by anyone
        self.assertGreater(row["slot_date"], datetime.now(TZ).date().isoformat())
        self.assertEqual(row["text"], "מה הסדרה שראיתם הכי הרבה פעמים?")
        self.assertEqual(self.messages(), [])
        self.assertIn("18:00", r.json()["note"])
        self.assertEqual(self.act(row_id, "approve").json(), {"ok": True})
        self.assertEqual(self.messages()[0]["status"], "scheduled")

    def test_swapping_without_a_spare_says_the_day_is_empty(self):
        r = self.act(self.question(datetime.now(TZ) + timedelta(days=2)), "swap")
        self.assertEqual(r.json()["note"], self.copy["page_swap_empty"])

    def test_a_post_that_went_out_cannot_be_taken_back(self):
        for action in ("undo", "skip"):
            row_id = self.question(datetime.now(TZ) + timedelta(days=2))
            self.act(row_id, "approve")
            msg_id = self.row(row_id)["scheduled_msg_id"]
            self.db(lambda db: db.update_scheduled_message(msg_id, status="sent"))
            r = self.act(row_id, action)
            self.assertEqual((r.status_code, r.json()["detail"]), (409, "already_sent"))
            self.assertEqual(self.row(row_id)["status"], "approved")
            self.assertEqual(next(m for m in self.messages() if m["id"] == msg_id)["status"], "sent")

    def test_the_phone_does_not_cancel_a_sent_calendar_post(self):
        day = (datetime.now(TZ) + timedelta(days=2)).date().isoformat()
        msg_id = self.db(lambda db: db.create_scheduled_message("בוקר טוב", "morning", 54, "main", day, "08:30"))
        self.db(lambda db: db.update_scheduled_message(msg_id, status="sent"))
        r = self.client.delete(f"/api/calendar/{msg_id}?unsent_only=1")
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "already_sent"))
        self.assertEqual(self.messages()[0]["status"], "sent")

    def test_a_waiting_draft_can_be_edited_and_moved_before_approval(self):
        today = datetime.now(TZ).date()
        view = publishing_view.build(today=today, bank=[], copy=self.copy, topic_names={}, messages=[
            {"id": 5, "status": "draft", "message_type": "discussion", "text": QUESTION, "target_group": "whatsapp",
             "scheduled_date": today.isoformat(), "scheduled_time": "17:00", "created_by": "agent"}])
        self.assertTrue(view["waiting"][0]["editable"])
        self.assertTrue(view["waiting"][0]["move"])

    def test_the_page_has_words_for_every_answer(self):
        page = self.client.get("/questions").text
        self.assertNotIn("[copy missing]", page)
        for key in ("page_past", "page_swap_empty", "page_slot_moved"):
            self.assertTrue(self.copy.get(key), key)


if __name__ == "__main__":
    unittest.main()
