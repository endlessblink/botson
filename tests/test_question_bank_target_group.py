"""Operator 2026-12-14: questions he approved in the app showed as scheduled but were
posted to the test group (Botsons Den), which he never reads. The shipped config must
send approved questions to the real group, each into its own topic."""

import os
import tempfile
import unittest

import yaml

from bot.database.db import Database
from bot.utils import question_bank as qb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def shipped_config() -> dict:
    with open(os.path.join(ROOT, "config", "question_bank.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


class ShippedTargetGroupTests(unittest.IsolatedAsyncioTestCase):
    def test_shipped_config_targets_main_group(self):
        self.assertEqual(shipped_config().get("target_group"), "main")

    async def test_approved_question_goes_to_its_topic_in_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(os.path.join(tmp, "t.db"))
            await db.init()
            try:
                await qb.ensure_schema(db)
                ids = await qb.insert_rows(db, "b1", [{
                    "text": "q", "category_key": "movies",
                    "slot_date": "2026-12-20", "slot_time": "18:00", "status": "proposed",
                }], {"movies": 54})
                msg_id = await qb.schedule(db, await qb.get(db, ids[0]), shipped_config())
                async with db._db.execute(
                    "SELECT target_group, channel_topic_id FROM scheduled_messages WHERE id=?", (msg_id,)
                ) as cur:
                    row = await cur.fetchone()
            finally:
                await db.close()
        self.assertEqual((row["target_group"], row["channel_topic_id"]), ("main", 54))


class SendableTopicsTests(unittest.TestCase):
    def test_a_topic_missing_from_the_verified_list_gets_no_questions(self):
        from bot.handlers.question_bank import sendable_topics
        got = sendable_topics({"movies": 54, "singles": 59}, {54: "movies"})
        self.assertEqual(got, {"movies": 54})

    def test_no_verified_list_keeps_every_topic(self):
        from bot.handlers.question_bank import sendable_topics
        self.assertEqual(sendable_topics({"movies": 54}, {}), {"movies": 54})


if __name__ == "__main__":
    unittest.main()
