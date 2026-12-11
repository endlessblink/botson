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

    def test_android_app_opens_this_site(self):
        """Noam 2026-12-11: the app opened example.com. The launcher library reads its address as
        text (android:value); given android:resource it finds none and opens example.com."""
        import xml.etree.ElementTree as ET
        from pathlib import Path

        ns = "{http://schemas.android.com/apk/res/android}"
        manifest = Path(__file__).parent.parent / "android/app/src/main/AndroidManifest.xml"
        [url] = [m for m in ET.parse(manifest).iter("meta-data")
                 if m.get(ns + "name") == "android.support.customtabs.trusted.DEFAULT_URL"]
        self.assertEqual(url.get(ns + "value"), "@string/site_url")
        self.assertIsNone(url.get(ns + "resource"))

    def test_android_app_is_trusted_and_downloadable(self):
        android = {"package": "com.noam.botson", "sha256": "AA:BB"}
        with TestClient(dashboard_app.app) as anon:
            self.assertEqual(anon.get("/.well-known/assetlinks.json").status_code, 404)
            with patch.object(qb, "config", return_value={"android_app": android}):
                target = anon.get("/.well-known/assetlinks.json").json()[0]["target"]
            apk = anon.get("/static/botson.apk")
        self.assertEqual((target["package_name"], target["sha256_cert_fingerprints"]), ("com.noam.botson", ["AA:BB"]))
        self.assertTrue(apk.content.startswith(b"PK"))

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

    def _add_spare(self):
        async def run():
            db = Database(self.db_path)
            await db.init()
            ids = await qb.insert_rows(db, "c", [{"text": "איזה משחק לוח הייתם מביאים לערב עם זרים?",
                                                  "category_key": "movies", "slot_date": None,
                                                  "slot_time": None, "status": "backup"}], {"movies": 54})
            await db.close()
            return ids[0]
        return asyncio.run(run())

    def test_spare_goes_to_botson_on_a_free_day(self):
        spare = self._add_spare()
        taken = (date.today() + timedelta(days=3)).isoformat()
        cfg = {"enabled": True, "target_group": "test", "slots": [{"day": d, "time": "18:00"} for d in range(7)]}
        client = self._client()
        with patch.object(qb, "config", return_value=cfg):
            self.assertEqual(client.post("/api/question-bank/action", json={"id": spare, "action": "botson"}).status_code, 200)
        row = asyncio.run(self._rows(f"SELECT status, slot_date, slot_time FROM question_bank WHERE id = {spare}"))[0]
        self.assertEqual(row["status"], "proposed")
        self.assertEqual(row["slot_date"], (date.today() + timedelta(days=1)).isoformat())
        self.assertNotEqual(row["slot_date"], taken)
        self.assertEqual(row["slot_time"], "18:00")
        self.assertIn("openItem('b" + str(spare) + "')", client.get("/questions").text)
        client.__exit__(None, None, None)

    def test_no_free_day_is_reported(self):
        spare = self._add_spare()
        client = self._client()  # default config has no slots
        r = client.post("/api/question-bank/action", json={"id": spare, "action": "botson"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json()["detail"], "no_free_day")
        client.__exit__(None, None, None)

    def test_botti_item_can_be_taken_back(self):
        spare = self._add_spare()
        client = self._client()
        client.post("/api/question-bank/action", json={"id": spare, "action": "whatsapp"})
        self.assertEqual(asyncio.run(self._rows(f"SELECT status FROM question_bank WHERE id = {spare}"))[0]["status"], "whatsapp")
        self.assertEqual(client.post("/api/question-bank/action", json={"id": spare, "action": "undo"}).status_code, 200)
        row = asyncio.run(self._rows(f"SELECT status, slot_date FROM question_bank WHERE id = {spare}"))[0]
        self.assertEqual((row["status"], row["slot_date"]), ("backup", None))
        client.__exit__(None, None, None)

    def test_action_requires_login(self):
        with TestClient(dashboard_app.app) as anon:
            r = anon.post("/api/question-bank/action", json={"id": self.ids[0], "action": "approve"})
            self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
