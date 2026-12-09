"""Question quality: only live topics as hooks, an interest pass, and every removal is a lesson."""

import asyncio
import os
import tempfile
import unittest

from bot.database.db import Database
from bot.utils import question_bank as qb
from bot.utils.copy import load_copy


class LiveThreadTests(unittest.TestCase):
    def test_one_person_mention_is_not_a_hook(self):
        rows = [{"thread_id": 54, "sender_name": "a", "text": "הרצאה על דיוויד בואי ואופנה"},
                {"thread_id": 1517, "sender_name": "a", "text": "מי משחק קטאן?"},
                {"thread_id": 1517, "sender_name": "b", "text": "אני!"},
                {"thread_id": 1517, "sender_name": "c", "text": "רק עם הרחבה"}]
        out = qb.live_threads(rows, min_speakers=3, per_thread=5, topic_names={1517: "גיימינג"})
        self.assertEqual(out[0], "[גיימינג] (3 / 3)")
        self.assertFalse(any("בואי" in line for line in out))


class InterestFilterTests(unittest.TestCase):
    def test_low_scores_are_dropped_and_failure_keeps_all(self):
        cands = [{"text": "שאלה טובה?"}, {"text": "שאלה נצמדת?"}]
        tmpl = load_copy("question_bank", "interest_prompt")
        seen = {}

        async def gen(prompt):
            seen["prompt"] = prompt
            return '{"scores": [{"id": 0, "score": 5, "why": "ok"}, {"id": 1, "score": 2, "why": "פרט צדדי"}]}'

        kept, log = asyncio.run(qb.interest_filter(cands, generate=gen, template=tmpl, community_context="קהילה",
                                                   approved=["מאושרת?"], rejections=[], min_score=4))
        self.assertEqual([c["text"] for c in kept], ["שאלה טובה?"])
        self.assertIn("מאושרת?", seen["prompt"])
        self.assertIn("פרט צדדי", log[0])

        async def broken(prompt):
            return None

        kept, _ = asyncio.run(qb.interest_filter(cands, generate=broken, template=tmpl, community_context="",
                                                 approved=[], rejections=[], min_score=4))
        self.assertEqual(len(kept), 2)


class RemovalIsALessonTests(unittest.TestCase):
    def test_remove_and_swap_store_a_reason_the_writer_reads(self):
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "t.db")

        async def run():
            db = Database(path)
            await db.init()
            await qb.ensure_schema(db)
            ids = await qb.insert_rows(db, "b", [
                {"text": "שאלה שהורדה?", "category_key": "movies", "slot_date": "2030-01-01", "slot_time": "18:00",
                 "status": "proposed"},
                {"text": "שאלה שהוחלפה?", "category_key": "movies", "slot_date": "2030-01-02", "slot_time": "18:00",
                 "status": "proposed"},
            ], {"movies": 54})
            await qb.act(db, ids[0], "skip", {})
            await qb.act(db, ids[1], "swap", {})
            rejections = await qb.recent_rejections(db, 10)
            await db.close()
            return rejections

        rejections = asyncio.run(run())
        tmp.cleanup()
        self.assertEqual({r["original_text"] for r in rejections}, {"שאלה שהורדה?", "שאלה שהוחלפה?"})
        self.assertTrue(all(r["reason"] for r in rejections))


if __name__ == "__main__":
    unittest.main()


class RemovedNeverReturnsTests(unittest.TestCase):
    """Operator 2026-12-09: 'if I rejected a suggestion it must not come back!!!'
    Production case: after he removed a question about clothes giving an edge in games,
    the swap offered a spare asking which game he enjoyed picking clothes in."""

    REMOVED = "במשחק שבו בגדים נותנים יתרון, איזה יתרון היה גורם לכם לוותר על המראה של הדמות?"
    TWIN = "באיזה משחק נהניתם במיוחד לבחור בגדים לדמות שלכם?"
    OTHER = "איזה שיר הייתם שמים ברגע שהאימון מתחיל להיות קשה?"

    def test_same_subject_is_caught_other_subjects_are_not(self):
        cfg = qb.config()
        self.assertTrue(qb.same_theme(self.TWIN, self.REMOVED, cfg))
        self.assertFalse(qb.same_theme(self.OTHER, self.REMOVED, cfg))

    def test_swap_and_fill_never_offer_a_removed_subject(self):
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "t.db")
        cfg = qb.config()

        async def run():
            db = Database(path)
            await db.init()
            await qb.ensure_schema(db)
            ids = await qb.insert_rows(db, "b", [
                {"text": self.REMOVED, "category_key": "movies", "slot_date": "2030-01-01", "slot_time": "18:00",
                 "status": "proposed"},
                {"text": self.TWIN, "category_key": "movies", "slot_date": "2030-01-01", "slot_time": "18:00",
                 "status": "backup"},
                {"text": self.OTHER, "category_key": "movies", "slot_date": None, "slot_time": None,
                 "status": "backup"},
            ], {"movies": 54})
            result = await qb.act(db, ids[0], "swap", cfg)
            twin = await qb.get(db, ids[1])
            await db.close()
            return result, twin

        result, twin = asyncio.run(run())
        tmp.cleanup()
        self.assertEqual(twin["status"], "rejected")
        self.assertEqual(result["replacement"]["text"], self.OTHER)
