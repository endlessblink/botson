"""Dashboard review page for the question bank (the only review surface)."""

import asyncio
import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient

import dashboard.app as dashboard_app
from bot.database.db import Database
from bot.utils import question_bank as qb

HEB = "מה הסרט שראיתם הכי הרבה פעמים?"


class QuestionBankPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        slot = (date.today() + timedelta(days=3)).isoformat()
        self.ids = asyncio.run(self._seed(slot))
        self.patches = [
            patch.object(dashboard_app, "DB_PATH", self.db_path),
            patch.object(qb, "config", return_value={"enabled": True, "target_group": "test"}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    async def _seed(self, slot):
        db = Database(self.db_path)
        await db.init()
        await qb.ensure_schema(db)
        ids = await qb.insert_rows(db, "b", [
            {"text": HEB, "category_key": "movies", "slot_date": slot, "slot_time": "18:00", "status": "proposed"},
            {"text": "איזו סדרה הייתם רואים שוב מההתחלה?", "category_key": "movies", "slot_date": slot,
             "slot_time": "18:00", "status": "backup"},
        ], {"movies": 54})
        await db.close()
        return ids

    async def _rows(self, sql):
        db = Database(self.db_path)
        await db.init()
        try:
            async with db._db.execute(sql) as cur:
                return [dict(r) for r in await cur.fetchall()]
        finally:
            await db.close()

    def _client(self):
        client = TestClient(dashboard_app.app)
        client.__enter__()
        r = client.post("/login", data={"password": dashboard_app.DASHBOARD_PASSWORD}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        return client

    def test_page_needs_login_and_shows_the_question(self):
        with TestClient(dashboard_app.app) as anon:
            r = anon.get("/questions", follow_redirects=False)
            self.assertEqual(r.status_code, 303)
        client = self._client()
        page = client.get("/questions")
        self.assertEqual(page.status_code, 200)
        self.assertIn(HEB, page.text)
        self.assertNotIn("[copy missing]", page.text)
        self.assertEqual(client.get("/questions/manifest.webmanifest").json()["start_url"], "/questions")
        client.__exit__(None, None, None)

    def test_edit_schedules_the_operator_text(self):
        client = self._client()
        r = client.post("/api/question-bank/action", json={"id": self.ids[0], "action": "edit",
                                                           "text": "  מה הסרט  שבכיתם בו? "})
        self.assertEqual(r.status_code, 200, r.text)
        rows = asyncio.run(self._rows("SELECT text, created_by, target_group FROM scheduled_messages"))
        self.assertEqual(rows, [{"text": "מה הסרט שבכיתם בו?", "created_by": qb.SOURCE, "target_group": "test"}])
        client.__exit__(None, None, None)

    def test_swap_then_unknown_action(self):
        client = self._client()
        self.assertEqual(client.post("/api/question-bank/action",
                                     json={"id": self.ids[0], "action": "swap"}).status_code, 200)
        states = asyncio.run(self._rows("SELECT id, status FROM question_bank ORDER BY id"))
        self.assertEqual([s["status"] for s in states], ["replaced", "proposed"])
        self.assertEqual(client.post("/api/question-bank/action",
                                     json={"id": self.ids[0], "action": "nuke"}).status_code, 400)
        client.__exit__(None, None, None)

    def test_action_requires_login(self):
        with TestClient(dashboard_app.app) as anon:
            r = anon.post("/api/question-bank/action", json={"id": self.ids[0], "action": "approve"})
            self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
