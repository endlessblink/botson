"""Question bank: learning signal, generation pipeline, and the no-model approval path."""

import os
import random
import re
import tempfile
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from bot.database.db import Database
from bot.handlers import question_bank as handler
from bot.utils import question_bank as qb

HEB = "מה הסרט שראיתם הכי הרבה פעמים?"


class PureLogicTests(unittest.TestCase):
    def test_topic_scores_count_distinct_repliers(self):
        history = [
            {"topic_id": 54, "repliers": 3}, {"topic_id": 54, "repliers": 0}, {"topic_id": 7, "repliers": 1},
        ]
        scores = {s.category_key: s for s in qb.topic_scores(history, {"movies": 54, "vegan": 7, "art": 347})}
        self.assertEqual((scores["movies"].posts, scores["movies"].replied), (2, 1))
        self.assertEqual(scores["movies"].rate, 0.5)
        self.assertEqual(scores["art"].posts, 0)

    def test_plan_covers_count_from_known_topics(self):
        scores = qb.topic_scores([], {"movies": 54, "vegan": 7, "art": 347})
        plan = qb.plan_topics(scores, 9, explore_share=0.2, min_posts=3, rng=random.Random(1))
        self.assertEqual(len(plan), 9)
        self.assertTrue({p.category_key for p in plan} <= {"movies", "vegan", "art"})

    def test_weak_topic_is_picked_less_but_not_starved(self):
        scores = qb.topic_scores(
            [{"topic_id": 54, "repliers": 2}] * 10 + [{"topic_id": 7, "repliers": 0}] * 10
            + [{"topic_id": 347, "repliers": 0}] * 10,
            {"movies": 54, "vegan": 7, "art": 347},
        )
        plan = qb.plan_topics(scores, 600, explore_share=0.2, min_posts=3, rng=random.Random(2))
        count = {k: sum(1 for p in plan if p.category_key == k) for k in ("movies", "vegan", "art")}
        # Back-to-back repeats are never allowed, so with three topics the strong one
        # can be at most about half of the plan; it must still lead.
        self.assertGreater(count["movies"], count["vegan"])
        self.assertGreater(count["movies"], count["art"])
        self.assertGreater(count["vegan"], 0)

    def test_parse_candidates_drops_unknown_topics_and_non_hebrew(self):
        raw = ('noise {"questions": [{"topic": "movies", "hook": "h", "text": "' + HEB + '"},'
               '{"topic": "nope", "text": "' + HEB + '"}, {"topic": "movies", "text": "English only?"}]}')
        out = qb.parse_candidates(raw, {"movies"})
        self.assertEqual([c["text"] for c in out], [HEB])
        self.assertEqual(qb.parse_candidates("not json", {"movies"}), [])

    def test_filter_drops_hard_rejections_and_repeats(self):
        cands = [{"text": "a", "category_key": "m"}, {"text": "b", "category_key": "m"},
                 {"text": "c", "category_key": "m"}]
        kept, dropped = qb.filter_candidates(
            cands, avoid=["c"],
            rejection_for=lambda t: "banned" if t == "a" else None,
            near_duplicate=lambda t, seen: t if t in seen else None,
        )
        self.assertEqual([c["text"] for c in kept], ["b"])
        self.assertEqual(len(dropped), 2)

    def test_assign_slots_gives_one_proposed_and_backups_matching_topic(self):
        scores = qb.topic_scores([], {"movies": 54, "vegan": 7})
        plan = [next(p for p in scores if p.category_key == "vegan"),
                next(p for p in scores if p.category_key == "movies")]
        cands = [{"text": f"q{i}", "category_key": k} for i, k in enumerate(["movies", "vegan", "movies", "vegan"])]
        rows = qb.assign_slots(cands, [("2026-12-13", "18:00"), ("2026-12-15", "18:00")], plan, 1)
        first = [r for r in rows if r["slot_date"] == "2026-12-13"]
        self.assertEqual([r["status"] for r in first], ["proposed", "backup"])
        self.assertTrue(all(r["category_key"] == "vegan" for r in first))

    def test_week_slots_are_next_sunday_to_saturday(self):
        cfg = {"slots": [{"day": 0, "time": "18:00"}, {"day": 4, "time": "18:00"}]}
        # Thursday 2026-12-10 -> next week starts Sunday 2026-12-13.
        self.assertEqual(qb.week_slots(cfg, date(2026, 12, 10)),
                         [("2026-12-13", "18:00"), ("2026-12-17", "18:00")])

    def test_writer_prompt_template_fills(self):
        template = handler._c("writer_prompt")
        self.assertNotIn("[copy missing]", template)
        plan = qb.topic_scores([], {"movies": 54})
        prompt = qb.build_prompt(template=template, community_context="ctx", rules_block="rules", plan=plan,
                                 topic_names={54: "סרטים"}, best=[{"repliers": 4, "text": HEB}], misses=[],
                                 rejections=[{"original_text": "x", "reason": "too generic"}], avoid=[],
                                 chat_lines=[], count=5, week_label="w")
        self.assertIn(HEB, prompt)
        self.assertIn("too generic", prompt)
        self.assertIn('"questions"', prompt)


class GenerateBatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_review_verdicts_decide_what_passes(self):
        raw = ('{"questions": [{"topic": "movies", "text": "' + HEB + '"},'
               ' {"topic": "movies", "text": "מה השיר שלכם?"}]}')

        async def gen(_p):
            return raw

        async def review(batch):
            return {0: (True, "ok"), 1: (False, "generic")}

        passed, log = await qb.generate_batch(None, generate=gen, review=review, prompt="p",
                                              allowed_keys={"movies"}, avoid=[], rejection_for=lambda t: None,
                                              near_duplicate=lambda t, s: None)
        self.assertEqual([p["text"] for p in passed], [HEB])
        self.assertTrue(any("generic" in line for line in log))


class _Query:
    def __init__(self, data, user_id):
        self.data = data
        self.answers = []
        self.edits = []
        self.message = SimpleNamespace(chat_id=user_id, message_id=500)

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))


class _Bot:
    def __init__(self):
        self.sent = []
        self.edit_message_text = mock.AsyncMock()

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=900 + len(self.sent))


class ApprovalPathTests(unittest.IsolatedAsyncioTestCase):
    admin = 111

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.tmp.name, "t.db"))
        await self.db.init()
        await qb.ensure_schema(self.db)
        day = (date.today() + timedelta(days=7)).isoformat()  # still ahead: a passed hour is not approved as it is
        rows = [
            {"text": HEB, "category_key": "movies", "slot_date": day, "slot_time": "18:00",
             "status": "proposed"},
            {"text": "איזו סדרה הייתם מוחקים מהזיכרון כדי לראות שוב?", "category_key": "movies",
             "slot_date": day, "slot_time": "18:00", "status": "backup"},
            {"text": "מה המנה הטבעונית שהכי הפתיעה אתכם?", "category_key": "vegan", "slot_date": None,
             "slot_time": None, "status": "backup"},
        ]
        self.ids = await qb.insert_rows(self.db, "b1", rows, {"movies": 54, "vegan": 7})
        self.bot = _Bot()
        self.ctx = SimpleNamespace(bot=self.bot, bot_data={"db": self.db},
                                   application=SimpleNamespace(create_task=lambda coro: coro.close()))
        self.patches = [
            mock.patch.object(qb, "config", return_value={"enabled": True, "reviewer_ids": [self.admin],
                                                          "target_group": "test"}),
            mock.patch.object(handler, "_topic_names", mock.AsyncMock(return_value={54: "סרטים"})),
            # The approval path must never reach a model.
            mock.patch("bot.scheduler.materializer._generate_with_claude",
                       mock.AsyncMock(side_effect=AssertionError("model called in approval path"))),
        ]
        for p in self.patches:
            p.start()

    async def asyncTearDown(self):
        for p in self.patches:
            p.stop()
        await self.db.close()
        self.tmp.cleanup()

    def _update(self, data, user=None):
        query = _Query(data, user or self.admin)
        return SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=user or self.admin)), query

    async def _scheduled(self):
        async with self.db._db.execute("SELECT * FROM scheduled_messages") as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def test_approve_schedules_row_the_dispatcher_accepts(self):
        update, query = self._update(f"qb:a:{self.ids[0]}")
        await handler.on_button(update, self.ctx)
        rows = await self._scheduled()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["text"], rows[0]["created_by"], rows[0]["target_group"], rows[0]["status"]),
                         (HEB, qb.SOURCE, "test", "scheduled"))
        from bot.handlers.calendar import _scheduler_authored_conversation
        self.assertTrue(_scheduler_authored_conversation(rows[0]))
        self.assertEqual((await qb.get(self.db, self.ids[0]))["status"], "approved")
        self.assertTrue(query.edits)

    async def test_undo_cancels_the_scheduled_row(self):
        await handler.on_button(self._update(f"qb:a:{self.ids[0]}")[0], self.ctx)
        await handler.on_button(self._update(f"qb:u:{self.ids[0]}")[0], self.ctx)
        self.assertEqual((await self._scheduled())[0]["status"], "cancelled")
        self.assertEqual((await qb.get(self.db, self.ids[0]))["status"], "proposed")

    async def test_swap_puts_same_slot_backup_on_the_card(self):
        update, query = self._update(f"qb:s:{self.ids[0]}")
        await handler.on_button(update, self.ctx)
        self.assertEqual((await qb.get(self.db, self.ids[0]))["status"], "replaced")
        self.assertEqual((await qb.get(self.db, self.ids[1]))["status"], "proposed")
        self.assertIn("סדרה", query.edits[-1][0])

    async def test_whatsapp_moves_question_to_botty_pool(self):
        await handler.on_button(self._update(f"qb:w:{self.ids[0]}")[0], self.ctx)
        picked = await qb.whatsapp_pick(self.db)
        self.assertEqual(picked["text"], HEB)
        self.assertEqual(await self._scheduled(), [])

    async def test_spare_to_whatsapp_from_spares_message(self):
        await handler.on_button(self._update(f"qb:w:{self.ids[2]}")[0], self.ctx)
        self.assertEqual((await qb.get(self.db, self.ids[2]))["status"], "whatsapp")

    async def test_non_reviewer_tap_does_nothing(self):
        await handler.on_button(self._update(f"qb:a:{self.ids[0]}", user=999)[0], self.ctx)
        self.assertEqual(await self._scheduled(), [])

    async def test_edit_reply_saves_operator_text_and_approves(self):
        await handler.on_button(self._update(f"qb:e:{self.ids[0]}")[0], self.ctx)
        prompt_id = next(iter(self.ctx.bot_data["qb_edit"]))
        replies = []

        async def reply_text(text):
            replies.append(text)

        message = SimpleNamespace(text="  מה הסרט  שגרם לכם לבכות?  ",
                                  reply_to_message=SimpleNamespace(message_id=prompt_id), reply_text=reply_text)
        update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=self.admin))
        await handler.on_edit_reply(update, self.ctx)
        rows = await self._scheduled()
        self.assertEqual(rows[0]["text"], "מה הסרט שגרם לכם לבכות?")
        self.assertEqual(replies, [handler._c("edit_saved")])


class CopyTests(unittest.TestCase):
    def test_every_copy_key_used_by_the_handler_exists(self):
        source = open(handler.__file__, encoding="utf-8").read()
        keys = set(re.findall(r'_c\("([a-z_]+)"', source)) | set(re.findall(r'"(card_state_[a-z]+)"', source))
        fmt = dict(day="d", time="t", topic="x", text="y", hook="h", week="w", count=1, untouched_rule="r",
                   start="s", end="e", reason="r")
        for key in keys:
            self.assertNotIn("[copy missing]", handler._c(key, **fmt), key)


if __name__ == "__main__":
    unittest.main()


class ProviderOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_writer_uses_next_provider_when_first_gives_nothing(self):
        with mock.patch("bot.utils.codex_cli.run_codex", mock.AsyncMock(return_value=None)) as codex, \
                mock.patch("bot.scheduler.materializer._generate_with_claude",
                           mock.AsyncMock(return_value="answer")) as claude:
            out = await handler._writer("p", {"providers": ["codex", "claude"], "writer_timeout_s": 5})
        self.assertEqual(out, "answer")
        codex.assert_awaited_once()
        claude.assert_awaited_once()

    async def test_writer_stops_at_first_answer(self):
        with mock.patch("bot.utils.codex_cli.run_codex", mock.AsyncMock(return_value="from codex")), \
                mock.patch("bot.scheduler.materializer._generate_with_claude", mock.AsyncMock()) as claude:
            out = await handler._writer("p", {"providers": ["codex", "claude"]})
        self.assertEqual(out, "from codex")
        claude.assert_not_awaited()
