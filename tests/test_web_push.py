"""Phone notifications for question review (replace the Telegram DMs)."""

import asyncio
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import dashboard.app as dashboard_app
from bot.database.db import Database
from bot.utils import web_push

SUB = {"endpoint": "https://push.example/abc", "keys": {"p256dh": "BPkey", "auth": "authkey"}}


class WebPushTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "t.db")
        self.key = os.path.join(self.tmp.name, "vapid.pem")
        self.patches = [patch.object(dashboard_app, "DB_PATH", self.db_path),
                        patch.object(web_push, "KEY_PATH", self.key)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    async def _with_db(self, fn):
        db = Database(self.db_path)
        await db.init()
        try:
            return await fn(db)
        finally:
            await db.close()

    def test_key_is_created_once_and_stable(self):
        first = web_push.public_key()
        self.assertTrue(os.path.exists(self.key))
        self.assertEqual(first, web_push.public_key())
        self.assertEqual(len(first), 87)  # 65-byte uncompressed P-256 point, base64url

    def test_notify_sends_and_drops_gone_phones(self):
        from pywebpush import WebPushException

        async def run(db):
            await web_push.subscribe(db, SUB)
            await web_push.subscribe(db, {**SUB, "endpoint": "https://push.example/gone"})
            calls = []

            def fake(info, payload, **kw):
                calls.append((info["endpoint"], payload))
                if info["endpoint"].endswith("gone"):
                    raise WebPushException("gone", response=MagicMock(status_code=410))

            with patch("pywebpush.webpush", fake):
                sent = await web_push.notify(db, "כותרת", "גוף")
            async with db._db.execute("SELECT endpoint FROM web_push_subscriptions") as cur:
                left = [r[0] for r in await cur.fetchall()]
            return sent, calls, left

        sent, calls, left = asyncio.run(self._with_db(run))
        self.assertEqual(sent, 1)
        self.assertEqual(len(calls), 2)
        self.assertIn("גוף", calls[0][1])
        self.assertEqual(left, [SUB["endpoint"]])

    def test_notify_without_phones_is_quiet(self):
        self.assertEqual(asyncio.run(self._with_db(lambda db: web_push.notify(db, "a", "b"))), 0)

    def test_bad_subscription_rejected(self):
        ok = asyncio.run(self._with_db(lambda db: web_push.subscribe(db, {"endpoint": "http://x", "keys": {}})))
        self.assertFalse(ok)

    def test_routes(self):
        with TestClient(dashboard_app.app) as client:
            sw = client.get("/questions-sw.js")
            self.assertEqual(sw.status_code, 200)
            self.assertIn("showNotification", sw.text)
            self.assertEqual(client.get("/api/push/key").status_code, 401)
            self.assertEqual(client.post("/api/push/subscribe", json=SUB).status_code, 401)
            client.post("/login", data={"password": dashboard_app.DASHBOARD_PASSWORD})
            self.assertEqual(len(client.get("/api/push/key").json()["key"]), 87)
            self.assertEqual(client.post("/api/push/subscribe", json=SUB).status_code, 200)
            self.assertEqual(client.post("/api/push/subscribe", json={"endpoint": "x"}).status_code, 400)
            with patch("pywebpush.webpush", lambda *a, **k: None):
                self.assertEqual(client.post("/api/push/test").json(), {"ok": True, "sent": 1})


if __name__ == "__main__":
    unittest.main()
