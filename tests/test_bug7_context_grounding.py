"""BUG-7 regressions for scheduler context grounding and silent fallback."""

from __future__ import annotations

import json
import unittest
from unittest.mock import AsyncMock, patch

from bot.scheduler import materializer
from bot.utils import conversation_quality

# Since 2026-09-08 every candidate that passes the wording rules is also read by a reviewer, through the same generator.
REVIEW_PASS = json.dumps({"pass": True, "reason": "concrete", **{score: 5 for score in conversation_quality._SCORES}})


class BotsonContextGroundingReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_rejects_captured_generic_then_accepts_grounded_text(self):
        generate = AsyncMock(side_effect=[
            '{"text":"מה אתם לוקחים מהשבוע שעבר?"}',
            '{"text":"איזו החלטה קטנה סביב מעבר הדירה חסכה לכם כאב ראש השבוע?"}',
            REVIEW_PASS,
        ])
        with (
            patch.object(materializer, "_generate_with_claude", new=generate),
            patch.object(materializer, "_quality_gate_candidates", return_value=2),
        ):
            text = await materializer._generate_fresh_text(
                "discussion",
                category="general",
                examples=[],
                used_texts=[],
                scheduled_date="2099-01-01",
                scheduled_time="18:00",
            )

        self.assertEqual(text, "איזו החלטה קטנה סביב מעבר הדירה חסכה לכם כאב ראש השבוע?")
        # The generic one is refused by the rules alone; only the grounded one reaches the reviewer.
        self.assertEqual(generate.await_count, 3)
        self.assertIn(text, generate.await_args.args[0])

    async def test_scheduler_silently_skips_when_generation_is_unavailable(self):
        with patch.object(materializer, "_generate_with_claude", new=AsyncMock(return_value=None)):
            text = await materializer._generate_fresh_text(
                "discussion",
                category="general",
                examples=[],
                used_texts=[],
                scheduled_date="2099-01-01",
                scheduled_time="18:00",
            )

        self.assertIsNone(text)


if __name__ == "__main__":
    unittest.main()
