"""Fresh text materializer for recurring content slots.

The schedule auto-fills morning/evening/discussion rows with freshly generated,
semantically reviewed text; otherwise the slot is skipped.
"""

from __future__ import annotations

import logging
import json
import os
import shutil
from datetime import date, timedelta

from ..database.db import Database
from ..utils.config import get_settings, is_auto_blocked_on, is_feature_enabled, load_yaml
from ..utils.copy import load_copy
from ..utils.conversation_quality import review_conversation
from ..utils.freshness import freshness_rejection
from ..utils.quality_rules import load_quality_rules_short
from ..utils.time_context import hebrew_day_name

logger = logging.getLogger(__name__)
_CLAUDE_CLI_TIMEOUT = 90


def _materializer_setting(key: str, default):
    """Read materializer-specific knobs from settings.materializer.*."""
    try:
        block = (get_settings().get("materializer") or {})
    except Exception:
        return default
    value = block.get(key)
    return value if value is not None else default


def _quality_gate_candidates() -> int:
    # T-135 default kept at 3; operator can raise via settings.materializer.retry_budget.
    return int(_materializer_setting("retry_budget", 3))


def _used_texts_window_days() -> int:
    # T-169: bound dedup history to a window so the LLM gets a complete
    # "do not repeat" list it can actually reason about, instead of the
    # legacy `list(set)[:25]` slice that dropped older repeats silently.
    return int(_materializer_setting("used_texts_window_days", 45))


def compute_week_previews(
    sunday_iso: str,
    committed_index: dict,
    used_discussion_texts: set[str] | None = None,
    skipped_slots: set[tuple[str, str, str]] | None = None,
) -> list[dict]:
    """Return no static previews in strict freshness mode."""
    _ = (sunday_iso, committed_index, used_discussion_texts, skipped_slots)
    return []


def _feature_for_type(message_type: str) -> str:
    return {
        "morning": "morning_prompt",
        "evening": "evening_prompt",
        "discussion": "discussions",
    }.get(message_type, message_type)


async def _active_discussion_categories(db: Database, settings: dict, discussions_pool: dict | None) -> list[dict]:
    topic_ids = ((settings.get("topics") or {}).get("discussions") or {})
    pool = discussions_pool or {}
    try:
        verified_rows = await db.get_verified_forum_topics()
    except Exception:
        verified_rows = []
    by_key = {
        str(row.get("category_key") or "").strip(): row
        for row in verified_rows
        if str(row.get("category_key") or "").strip()
    }
    by_id: dict[int, dict] = {}
    for row in verified_rows:
        try:
            by_id[int(row.get("topic_id"))] = row
        except (TypeError, ValueError):
            continue

    categories: list[dict] = []
    for category_key, topic_id in topic_ids.items():
        if not topic_id:
            continue
        key = str(category_key or "").strip()
        if not key:
            continue
        try:
            tid = int(topic_id)
        except (TypeError, ValueError):
            continue
        row = by_key.get(key) or by_id.get(tid) or {}
        name = (
            str(row.get("verified_name") or "").strip()
            or str(row.get("observed_name") or "").strip()
            or key
        )
        categories.append({
            "category_key": key,
            "topic_id": tid,
            "name": name,
            "has_pool": bool(pool.get(key)),
        })
    return categories


async def _build_committed_index(
    db: Database, date_from: str, date_to: str
) -> tuple[dict, set[tuple[str, str, str]], set[tuple[str, str]], set[tuple[str, str]]]:
    """Build the (date, HH:MM, type) -> row index from existing scheduled_messages.

    Returns (committed_index, skipped_slots, committed_times, skipped_times).

    Cancelled rows go into skipped_slots — they represent slots the user
    explicitly cleared (via skip-slot UI). The materializer must NOT refill
    them; otherwise the slot keeps coming back from the pool.

    Sent rows still count — we don't want to re-materialize an already-sent slot.
    """
    rows = await db.get_scheduled_messages(date_from, date_to, include_cancelled=True)
    index: dict = {}
    skipped: set[tuple[str, str, str]] = set()
    committed_times: set[tuple[str, str]] = set()
    skipped_times: set[tuple[str, str]] = set()
    for r in rows:
        time_key = (
            r.get("scheduled_date"),
            (r.get("scheduled_time") or "")[:5],
        )
        key = (
            time_key[0],
            time_key[1],
            r.get("message_type"),
        )
        if r.get("status") == "cancelled":
            skipped.add(key)
            skipped_times.add(time_key)
            continue
        index[key] = r
        committed_times.add(time_key)
    return index, skipped, committed_times, skipped_times


async def _used_texts_for_type(
    db: Database, message_type: str, *, window_days: int | None = None,
    sent_only: bool = False,
) -> list[str]:
    """Return distinct texts for `message_type`, most-recent-first.

    T-169: this used to return an unbounded `set[str]` from which callers
    sliced `[:25]` via non-deterministic set iteration — the slice silently
    dropped older repeats so the same questions cycled every 7 days. Now
    ordered by recency and bounded by `window_days` (default from
    `settings.materializer.used_texts_window_days`).
    """
    window = int(window_days if window_days is not None else _used_texts_window_days())
    if window <= 0:
        query = (
            "SELECT text, MAX(COALESCE(created_at, scheduled_date)) AS last_at "
            "FROM scheduled_messages "
            "WHERE message_type = ? AND text IS NOT NULL AND text != '' "
            "GROUP BY text ORDER BY last_at DESC"
        )
        params: tuple = (message_type,)
    else:
        cutoff = (date.today() - timedelta(days=window)).isoformat()
        query = (
            "SELECT text, MAX(COALESCE(created_at, scheduled_date)) AS last_at "
            "FROM scheduled_messages "
            "WHERE message_type = ? AND text IS NOT NULL AND text != '' "
            "AND COALESCE(scheduled_date, '') >= ? "
            "GROUP BY text ORDER BY last_at DESC"
        )
        params = (message_type, cutoff)
    if sent_only:
        query = query.replace("GROUP BY text", "AND status = 'sent' GROUP BY text")
    async with db._db.execute(query, params) as cursor:
        rows = await cursor.fetchall()
    seen: set[str] = set()
    ordered: list[str] = []
    for r in rows:
        text = r[0]
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)
    return ordered


def _extract_generated_text(raw: str) -> str | None:
    text = (raw or "").strip()
    try:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            parsed = json.loads(text[start:end + 1])
            if isinstance(parsed, dict):
                text = str(parsed.get("text") or "").strip()
    except Exception:
        pass
    text = text.replace('"', '').replace("'", "").strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    text = "\n".join(lines[:2])
    if len(text) > 220:
        text = text[:217].rstrip() + "..."
    return text if any(0x0590 <= ord(ch) <= 0x05FF for ch in text) else None


async def _generate_with_claude(prompt: str, *, allow_paid_fallback: bool = True,
                                model: str = "haiku", timeout: int | None = None,
                                context: str = "materializer") -> str | None:
    import asyncio

    import time as _time

    from bot.utils.cli_home import claude_cli_env, cli_timeout_seconds, log_cli_timing

    claude_bin = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
    if claude_bin and os.path.exists(claude_bin):
        try:
            env = claude_cli_env()
            if not allow_paid_fallback:
                # Participation uses only the already-installed subscription
                # login. Never let inherited API keys/provider routing bill it.
                for key in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
                            'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'):
                    env.pop(key, None)
            budget = timeout or cli_timeout_seconds("claude", _CLAUDE_CLI_TIMEOUT)
            started = _time.monotonic()
            participation_flags = ([] if allow_paid_fallback else [
                '--tools', '', '--disallowedTools', '*', '--no-session-persistence',
                '--setting-sources', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                '--disable-slash-commands',
            ])
            proc = await asyncio.create_subprocess_exec(
                claude_bin,
                "-p",
                prompt,
                "--model",
                model,
                *participation_flags,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            try:
                stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=budget)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                log_cli_timing("claude", "TIMEOUT", _time.monotonic() - started, context)
                logger.warning("[materializer] claude CLI timed out; trying API fallback")
            else:
                log_cli_timing(
                    "claude",
                    "ok" if proc.returncode == 0 else "error",
                    _time.monotonic() - started,
                    context,
                )
                if proc.returncode == 0 and stdout.decode(errors="ignore").strip():
                    return stdout.decode(errors="ignore")
                logger.warning("[materializer] claude CLI failed: %s", stderr.decode(errors="ignore")[:200])
        except Exception as e:
            logger.warning("[materializer] claude CLI generation failed: %s", e)

    if not allow_paid_fallback:
        return None
    api_key = os.getenv("ANTHROPIC_API_KEY", "")
    if not api_key:
        logger.warning("[materializer] no Claude CLI/API available; skipping fresh slot generation")
        return None
    try:
        from ..utils.config import get_anthropic_config
        api_url, model = get_anthropic_config()
        import httpx
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(
                api_url,
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": model,
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
            resp.raise_for_status()
            data = resp.json()
            return data["content"][0]["text"].strip()
    except Exception as e:
        logger.warning("[materializer] API generation failed: %s", e)
        return None


async def _generate_fresh_text(
    message_type: str,
    *,
    category: str | None,
    examples: list[str],
    used_texts: list[str] | set[str],
    scheduled_date: str,
    scheduled_time: str,
    attempts: int | None = None,
) -> str | None:
    default_category = load_copy("materializer", "discussion_default_category", default="discussion")
    kind_he = {
        "morning": load_copy("materializer", "kind_morning", default="morning"),
        "evening": load_copy("materializer", "kind_evening", default="evening"),
        "discussion": load_copy(
            "materializer", "kind_discussion", default="discussion {category}",
            category=category or default_category,
        ),
    }.get(message_type, message_type)
    # Legacy examples are only exclusion evidence, never positive inspiration.
    canonical_rules = load_quality_rules_short()
    canonical_block = f"\n\n{canonical_rules}" if canonical_rules else ""
    # Gap 3b: inject operator-curated anchor examples into the same
    # canonical block so the bulk-fill path (the one that actually feeds
    # the next-day group sends) sees ⭐/🚫 canonized drafts alongside the
    # hard rules. No-op when both sections are empty.
    from bot.utils.operator_anchors import render_anchor_block, render_learned_rules_block
    # 2026-07-25: the learned rules were missing from THIS path entirely.
    # The materializer writes the daily morning/evening/discussion rows —
    # most of what the group sees — so every rule extracted from an
    # operator rejection was being applied to the planner's one-off
    # generations and nowhere else. Rules first: they are directives, and
    # the anchors below are only illustrations of them.
    learned_rules = render_learned_rules_block()
    if learned_rules:
        canonical_block += "\n\n" + learned_rules
    anchors = render_anchor_block()
    if anchors:
        canonical_block += "\n\n" + anchors
    # Anchor the prompt on the actual Hebrew day-of-week so the model
    # doesn't hallucinate "Saturday" content on a Sunday row (regression
    # observed 2026-05-10 morning slot).
    day_he = hebrew_day_name(scheduled_date) or ""
    date_line = load_copy(
        "materializer", "date_with_day", default="date: {date} ({day})",
        date=scheduled_date, day=day_he,
    ) if day_he else load_copy(
        "materializer", "date_without_day", default="date: {date}", date=scheduled_date,
    )
    no_examples = load_copy("materializer", "no_examples", default="none")
    # T-169: the previous `list(set)[:25]` slice was the proximate cause of
    # 7-day cycling — set iteration order silently dropped older repeats so
    # the LLM never saw them in the "do not repeat" block. Pass the full
    # ordered window now (most-recent-first); the freshness gate already
    # protects against prompt bloat by running post-hoc.
    used_iter = list(used_texts) if used_texts else []
    used_block = chr(10).join(f"- {x}" for x in used_iter) if used_iter else f"- {no_examples}"
    prompt = load_copy(
        "materializer", "prompt", default="{kind}\n{date_line}\n{time}\n{examples}\n{used_texts}{canonical_block}",
        kind=kind_he,
        date_line=date_line,
        time=scheduled_time,
        day=day_he,
        examples="",
        used_texts=used_block,
        canonical_block=canonical_block,
    )
    avoid = {str(x).strip() for x in used_texts}
    sources = {str(x).strip() for x in examples}
    rejections: list[str] = []
    gate_candidates = attempts if attempts is not None else _quality_gate_candidates()
    for attempt in range(gate_candidates):
        raw = await _generate_with_claude(prompt)
        text = _extract_generated_text(raw or "")
        if not text:
            rejections.append(f"attempt {attempt + 1}: empty/invalid response")
            continue
        normalized = text.strip()
        rejection = freshness_rejection(
            normalized,
            avoid_texts=avoid | {r.split(": ", 1)[-1] for r in rejections if ": " in r},
            source_examples=sources,
            scheduled_date=scheduled_date,
        )
        if rejection:
            rejections.append(f"attempt {attempt + 1}: {rejection} (text={normalized[:80]!r})")
            continue
        accepted, reason = await review_conversation(
            normalized, category=category or message_type,
            recent_texts=used_iter, generate=_generate_with_claude,
        )
        if not accepted:
            rejections.append(f"attempt {attempt + 1}: semantic: {reason}")
            continue
        if attempt > 0:
            logger.info("[materializer] quality gate accepted candidate %d/%d", attempt + 1, gate_candidates)
        return normalized
    logger.warning(
        "[materializer] all %d candidates rejected for %s @ %s %s; %s",
        gate_candidates,
        message_type,
        scheduled_date,
        scheduled_time,
        " | ".join(rejections),
    )
    return None


async def regenerate_slot_text(
    db: Database,
    message_type: str,
    *,
    channel_topic_id: int | None = None,
    scheduled_date: str,
    scheduled_time: str,
) -> str | None:
    """Generate one fresh, gate-passing replacement for a single slot.

    Called by the calendar dispatcher when a stored row fails the send-time
    quality gate. Before this existed the row was marked ``skipped`` and the
    slot posted nothing — the operator saw eight consecutive morning/evening/
    discussion slots vanish (2026-09-16). Returns None only when every
    generated candidate is rejected, so the caller can escalate.
    """
    # Conversation questions are operator-authored only. A failed stored row
    # must be skipped, never replaced by another generated question.
    return None

    category: str | None = None
    if message_type == "discussion":
        try:
            discussions_pool = load_yaml("discussions.yaml") or {}
        except Exception:
            discussions_pool = {}
        categories = await _active_discussion_categories(db, get_settings(), discussions_pool)
        match = next(
            (c for c in categories if c.get("topic_id") == channel_topic_id), None
        )
        if match:
            key = str(match.get("category_key") or "")
            name = str(match.get("name") or "")
            category = f"{key} / {name}" if name and name != key else key or None
    used_texts = await _used_texts_for_type(db, message_type, sent_only=True)
    return await _generate_fresh_text(
        message_type,
        category=category,
        examples=[],
        used_texts=used_texts,
        scheduled_date=scheduled_date,
        scheduled_time=scheduled_time,
        # Send-time regeneration runs inside the per-minute dispatch loop, so
        # its work is bounded (default one candidate) instead of the 3-attempt
        # generation budget. A slow provider must not stall other due sends.
        attempts=int(_materializer_setting("send_gate_retry_budget", 1)),
    )


async def materialize_forward(db: Database, days_ahead: int = 14) -> int:
    """Keep recurring conversation slots empty until the operator schedules text."""
    return 0

    # Retained below for reference while migrating older callers; unreachable
    # by design because no generated conversation question is sendable.
    from datetime import datetime as _datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Asia/Jerusalem")
    now = _datetime.now(tz)
    today = now.date()
    current_hhmm = now.strftime("%H:%M")
    days_since_sunday = (today.weekday() + 1) % 7
    first_sunday = today - timedelta(days=days_since_sunday)
    end_date = today + timedelta(days=days_ahead)
    last_sunday = first_sunday
    while last_sunday + timedelta(days=7) <= end_date:
        last_sunday += timedelta(days=7)
    index_end = last_sunday + timedelta(days=6)

    committed_index, skipped_slots, committed_times, skipped_times = await _build_committed_index(
        db, first_sunday.isoformat(), index_end.isoformat()
    )
    settings = get_settings()
    schedule = settings.get("schedule", {}) or {}
    topics = settings.get("topics", {}) or {}
    goals_topic = topics.get("goals")
    topic_ids = topics.get("discussions", {}) or {}
    try:
        discussions_pool = load_yaml("discussions.yaml") or {}
    except Exception:
        discussions_pool = {}

    used_by_type = {
        "morning": await _used_texts_for_type(db, "morning"),
        "evening": await _used_texts_for_type(db, "evening"),
        "discussion": await db.get_used_discussion_texts(),
    }
    inserted = 0
    day = today
    while day <= end_date:
        day_iso = day.isoformat()
        day_idx = (day.weekday() + 1) % 7
        if is_auto_blocked_on(day_iso):
            day += timedelta(days=1)
            continue

        candidates: list[dict] = []
        if day_idx in (schedule.get("morning_prompt") or {}).get("days", []):
            candidates.append({
                "type": "morning",
                "time": str((schedule.get("morning_prompt") or {}).get("time") or "09:00")[:5],
                "topic": goals_topic,
                "examples": [],
                "category": None,
            })
        if day_idx in (schedule.get("evening_prompt") or {}).get("days", []):
            candidates.append({
                "type": "evening",
                "time": str((schedule.get("evening_prompt") or {}).get("time") or "21:00")[:5],
                "topic": goals_topic,
                "examples": [],
                "category": None,
            })
        if day_idx in (schedule.get("discussion_prompt") or {}).get("days", []):
            active_categories = await _active_discussion_categories(db, settings, discussions_pool)
            times = (schedule.get("discussion_prompt") or {}).get("times") or ["18:00"]
            for time_idx, time_s in enumerate(times):
                if not active_categories:
                    continue
                cat_info = active_categories[(day.toordinal() * 10 + time_idx) % len(active_categories)]
                cat = cat_info["category_key"]
                category_label = (
                    f"{cat} / {cat_info['name']}"
                    if cat_info.get("name") and cat_info.get("name") != cat
                    else cat
                )
                candidates.append({
                    "type": "discussion",
                    "time": str(time_s)[:5],
                    "topic": cat_info.get("topic_id"),
                    "examples": [],
                    "category": category_label,
                })

        for candidate in candidates:
            msg_type = candidate["type"]
            time_s = candidate["time"]
            key = (day_iso, time_s, msg_type)
            time_key = (day_iso, time_s)
            if key in committed_index or key in skipped_slots:
                continue
            if time_key in committed_times or time_key in skipped_times:
                continue
            if day == today and time_s <= current_hhmm:
                continue
            if not candidate.get("topic"):
                continue
            if not is_feature_enabled(_feature_for_type(msg_type)):
                continue
            text = await _generate_fresh_text(
                msg_type,
                category=candidate.get("category"),
                examples=candidate.get("examples") or [],
                used_texts=used_by_type[msg_type],
                scheduled_date=day_iso,
                scheduled_time=time_s,
            )
            if not text:
                continue
            msg_id = await db.create_scheduled_message(
                text=text,
                message_type=msg_type,
                channel_topic_id=candidate.get("topic"),
                target_group="main",
                scheduled_date=day_iso,
                scheduled_time=time_s,
                recurrence=None,
                recurrence_days=None,
                auto_pin=(msg_type == "morning"),
                created_by="auto",
            )
            committed_index[key] = {"id": msg_id}
            committed_times.add(time_key)
            # Prepend the freshly-inserted text so it appears most-recent-first
            # for the next slot in this same materialization pass.
            used_by_type[msg_type].insert(0, text)
            inserted += 1
        day += timedelta(days=1)

    logger.info("[materializer] generated %d fresh auto rows (today..+%d days)", inserted, days_ahead)
    return inserted


async def purge_future_auto_rows(db: Database) -> int:
    """Cancel future created_by='auto' scheduled rows.

    Called before re-materializing on config reload so stale rows (old times,
    days, or content) don't linger. User-committed rows (created_by='dashboard'
    or anything else) are left untouched.

    Uses status='cancelled' rather than DELETE so history is preserved and
    committed_index will correctly skip them on next materialize.
    """
    from datetime import date as _date
    today_iso = _date.today().isoformat()
    count = await db.cancel_future_auto_scheduled_messages(today_iso)
    logger.info("[materializer] purged %d future auto rows", count)
    return count
