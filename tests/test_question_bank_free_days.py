"""Free days: the page shows them, a tap fills them, and the system fills them by itself."""

import asyncio
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

import dashboard.app as dashboard_app
from bot.database.db import Database
from bot.utils import question_bank as qb

TODAY = datetime.now(ZoneInfo("Asia/Jerusalem")).date()
CFG = {"enabled": True, "target_group": "test", "fill_ahead_days": 3,
       "slots": [{"day": d, "time": "18:00"} for d in range(7)]}


def d(n):
    return (TODAY + timedelta(days=n)).isoformat()


class FreeDayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        asyncio.run(self._seed())
        self.patches = [patch.object(dashboard_app, "DB_PATH", self.path),
                        patch.object(qb, "config", return_value=CFG),
                        patch.object(dashboard_app, "_question_bank_topics", return_value={"movies": 54})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    async def _db(self):
        db = Database(self.path)
        await db.init()
        await qb.ensure_schema(db)
        return db

    async def _seed(self):
        db = await self._db()
        await qb.insert_rows(db, "b", [
            {"text": "שאלה קיימת ליום השני?", "category_key": "movies", "slot_date": d(2), "slot_time": "18:00",
             "status": "proposed"},
            {"text": "שאלה מוכנה ראשונה?", "category_key": "movies", "slot_date": None, "slot_time": None,
             "status": "backup"},
        ], {"movies": 54})
        await db.close()

    def _rows(self, sql):
        async def run():
            db = await self._db()
            try:
                async with db._db.execute(sql) as cur:
                    return [dict(r) for r in await cur.fetchall()]
            finally:
                await db.close()
        return asyncio.run(run())

    def _client(self):
        client = TestClient(dashboard_app.app)
        client.__enter__()
        client.post("/login", data={"password": dashboard_app.DASHBOARD_PASSWORD})
        return client

    def test_free_days_skip_taken_days(self):
        async def run():
            db = await self._db()
            try:
                return await qb.free_days(db, CFG, TODAY, 4)
            finally:
                await db.close()
        self.assertEqual([x for x, _ in asyncio.run(run())], [d(1), d(3), d(4)])

    def test_page_shows_free_days_with_their_actions(self):
        client = self._client()
        page = client.get("/questions").text
        self.assertIn(f"openItem('d{d(1)}')", page)
        self.assertNotIn(f"openItem('d{d(2)}')", page)
        self.assertIn("יום פנוי", page)
        self.assertNotIn("[copy missing]", page)
        client.__exit__(None, None, None)

    def test_suggest_takes_a_spare_then_reports_none_left(self):
        client = self._client()
        self.assertEqual(client.post("/api/question-bank/day", json={"date": d(1), "action": "suggest"}).status_code, 200)
        row = self._rows(f"SELECT status, text FROM question_bank WHERE slot_date = '{d(1)}'")
        self.assertEqual(row, [{"status": "proposed", "text": "שאלה מוכנה ראשונה?"}])
        r = client.post("/api/question-bank/day", json={"date": d(3), "action": "suggest"})
        self.assertEqual((r.status_code, r.json()["detail"]), (409, "no_spare"))
        client.__exit__(None, None, None)

    def test_own_question_is_scheduled_at_once(self):
        client = self._client()
        r = client.post("/api/question-bank/day", json={"date": d(3), "action": "own", "text": " מה  שלכם? ",
                                                        "topic": "movies"})
        self.assertEqual(r.status_code, 200, r.text)
        msgs = self._rows("SELECT text, scheduled_date, scheduled_time, target_group FROM scheduled_messages")
        self.assertEqual(msgs, [{"text": "מה שלכם?", "scheduled_date": d(3), "scheduled_time": "18:00",
                                 "target_group": "test"}])
        bad = client.post("/api/question-bank/day", json={"date": d(4), "action": "own", "text": "", "topic": "movies"})
        self.assertEqual(bad.status_code, 409)
        taken = client.post("/api/question-bank/day", json={"date": d(2), "action": "own", "text": "x?", "topic": "movies"})
        self.assertEqual(taken.status_code, 409)  # the day already has a question
        client.__exit__(None, None, None)

    def test_autofill_fills_coming_days_until_spares_run_out(self):
        async def run():
            db = await self._db()
            try:
                await qb.insert_rows(db, "c", [{"text": "שאלה מוכנה שנייה?", "category_key": "movies",
                                                "slot_date": None, "slot_time": None, "status": "backup"}],
                                     {"movies": 54})
                filled = await qb.autofill(db, CFG, TODAY)
                return [r["slot_date"] for r in filled], await qb.spare_count(db)
            finally:
                await db.close()
        days, left = asyncio.run(run())
        self.assertEqual(days, [d(1), d(3)])
        self.assertEqual(left, 0)

    def test_requested_questions_reach_the_page_when_every_free_day_was_skipped(self):
        """Noam 2026-12-10: the page had nothing waiting, and the counter could not fill it,
        because the only empty days were ones whose question he had removed."""
        from bot.handlers import question_bank as handler

        async def run():
            db = await self._db()
            try:
                for day in (d(1), d(3)):
                    await qb.insert_rows(db, "r", [{"text": f"הוסרה {day}?", "category_key": "movies", "slot_date": day,
                                                    "slot_time": "18:00", "status": "rejected"}], {"movies": 54})

                async def write(db_, *_args, **_kw):
                    return await qb.insert_rows(db_, "n", [
                        {"text": t, "category_key": "movies", "slot_date": None, "slot_time": None, "status": "backup"}
                        for t in ("חדשה ראשונה?", "חדשה שנייה?")], {"movies": 54})

                async def quiet(*_args, **_kw):
                    return None

                automatic = await qb.autofill(db, CFG, TODAY)
                with patch.object(handler, "_build_rows", write), patch.object(handler, "_send_spares", quiet), \
                        patch.object(handler, "_push", quiet):
                    await handler._refill(None, db, 2)
                return automatic, [r["slot_date"] for r in await qb.rows_for_slots(db, ["proposed"], d(1))]
            finally:
                await db.close()
        automatic, waiting = asyncio.run(run())
        self.assertEqual(automatic, [])  # the automatic fill still respects a skipped day
        self.assertIn(d(1), waiting)
        self.assertIn(d(3), waiting)

    def test_a_skipped_day_can_get_a_new_question(self):
        async def skip():
            db = await self._db()
            try:
                await db._db.execute(f"UPDATE question_bank SET status = 'rejected' WHERE slot_date = '{d(2)}'")
                await db._db.commit()
                auto = [x for x, _ in await qb.free_days(db, CFG, TODAY, 4)]
                manual = [x for x, _ in await qb.free_days(db, CFG, TODAY, 4, include_skipped=True)]
                return auto, manual
            finally:
                await db.close()
        auto, manual = asyncio.run(skip())
        self.assertNotIn(d(2), auto)  # the automatic fill respects the skip
        self.assertIn(d(2), manual)
        client = self._client()
        self.assertIn(f"openItem('d{d(2)}')", client.get("/questions").text)
        r = client.post("/api/question-bank/day", json={"date": d(2), "action": "own", "text": "שאלה חדשה?", "topic": "movies"})
        self.assertEqual(r.status_code, 200, r.text)
        client.__exit__(None, None, None)


if __name__ == "__main__":
    unittest.main()
