"""Async database connection and query helpers."""

import json
import os
import logging
import re
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

from zoneinfo import ZoneInfo

import aiosqlite

from .models import SCHEMA

_IL_TZ = ZoneInfo("Asia/Jerusalem")


def _now_il() -> str:
    """Return current Israel time as ISO string."""
    return datetime.now(_IL_TZ).strftime("%Y-%m-%d %H:%M:%S")

logger = logging.getLogger(__name__)


class Database:
    """Async SQLite database wrapper."""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.getenv("DB_PATH", "./data/bot.db")
        self._db: aiosqlite.Connection | None = None

    async def init(self):
        """Initialize database connection and create tables."""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA busy_timeout=5000")
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.commit()
        logger.info("Database initialized at %s", self.db_path)

    async def _migrate(self):
        """Apply idempotent schema migrations for pre-existing DBs.

        Each migration catches OperationalError so re-runs are no-ops.
        """
        migrations = [
            "ALTER TABLE scheduled_messages ADD COLUMN cover_path TEXT",
            "ALTER TABLE scheduled_messages ADD COLUMN poll_options TEXT",
            "ALTER TABLE scheduled_messages ADD COLUMN poll_duration INTEGER",
            "ALTER TABLE recent_community_messages ADD COLUMN source TEXT NOT NULL DEFAULT 'member'",
            "ALTER TABLE events ADD COLUMN cover_path TEXT",
            "ALTER TABLE events ADD COLUMN auto_pin INTEGER DEFAULT 0",
            "ALTER TABLE events ADD COLUMN topic_id INTEGER",
            "ALTER TABLE events ADD COLUMN source_poll_message_id INTEGER",
            "ALTER TABLE events ADD COLUMN source_poll_option_key TEXT",
            # Shared events: the same event also posted to WhatsApp as a poll.
            "ALTER TABLE events ADD COLUMN wa_target TEXT",
            "ALTER TABLE events ADD COLUMN wa_poll_stanza TEXT",
            # The WhatsApp event post itself (picture or text card, not the poll), for pinning it.
            "ALTER TABLE events ADD COLUMN wa_message_id TEXT",
            "ALTER TABLE events ADD COLUMN tg_chat_id INTEGER",
            "ALTER TABLE events ADD COLUMN card_text TEXT",
            # Where the link sits in card_text (JSON), so every edit of the card keeps it.
            "ALTER TABLE events ADD COLUMN card_entities TEXT",
            # Member-created events: a personal form link, then operator approval.
            "CREATE TABLE IF NOT EXISTS event_requests ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE, "
            "platform TEXT NOT NULL, requester_id TEXT NOT NULL, requester_name TEXT, "
            "created_at TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', "
            "title TEXT, description TEXT, event_date TEXT, event_time TEXT, location TEXT, link TEXT, "
            "cover_path TEXT, submitted_at TEXT, decided_at TEXT, event_id INTEGER)",
            # Who is responsible for the event, when it is not the person who opened the form.
            "ALTER TABLE event_requests ADD COLUMN organizer TEXT",
            # Where: 'in_person' (location) or 'online' (online_link). Older rows stay in person.
            "ALTER TABLE event_requests ADD COLUMN place_type TEXT NOT NULL DEFAULT 'in_person'",
            "ALTER TABLE event_requests ADD COLUMN online_link TEXT",
            "ALTER TABLE events ADD COLUMN place_type TEXT NOT NULL DEFAULT 'in_person'",
            # Draft fields read from a picture (JSON): only fills the form, never published by itself.
            "ALTER TABLE event_requests ADD COLUMN prefill TEXT",
            # Long links in published event posts: /l/<code> redirects to the original.
            "CREATE TABLE IF NOT EXISTS event_short_links (code TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)",
            # 0 = made while a form is being filled: works for a while, for good once published.
            "ALTER TABLE event_short_links ADD COLUMN published INTEGER NOT NULL DEFAULT 1",
            "ALTER TABLE event_requests ADD COLUMN short_links INTEGER NOT NULL DEFAULT 0",
            # One row per picture a capped member had read, for the daily limit. No picture content.
            "CREATE TABLE IF NOT EXISTS event_picture_reads (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "platform TEXT NOT NULL, user_id TEXT NOT NULL, day TEXT NOT NULL)",
            # Same, for event text / link reads, which have their own daily limit.
            "CREATE TABLE IF NOT EXISTS event_text_reads (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "platform TEXT NOT NULL, user_id TEXT NOT NULL, day TEXT NOT NULL)",
            # The one question Botty asked about an event message, waiting for the answer (one per person).
            "CREATE TABLE IF NOT EXISTS event_text_pending (platform TEXT NOT NULL, user_id TEXT NOT NULL, "
            "data TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (platform, user_id))",
            # Month calendar shared in a chat: the last post per group (for "it is right there"),
            # and one row per private copy a capped member got (for the daily limit).
            "CREATE TABLE IF NOT EXISTS calendar_posts (platform TEXT NOT NULL, chat_id TEXT NOT NULL, "
            "message_id TEXT NOT NULL, thread_id INTEGER, month TEXT NOT NULL, version TEXT NOT NULL, "
            "posted_at TEXT NOT NULL, PRIMARY KEY (platform, chat_id))",
            "CREATE TABLE IF NOT EXISTS calendar_private_sends (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "platform TEXT NOT NULL, user_id TEXT NOT NULL, day TEXT NOT NULL)",
            # Event posts pinned in Telegram around their date (bot/utils/event_pins.py). Kept apart
            # from bot_pins, so the "replace the previous pin" rule never touches them.
            # manual: 'pin' / 'unpin' when the operator decided by hand, else NULL.
            "CREATE TABLE IF NOT EXISTS event_pins (event_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, "
            "message_id INTEGER NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, manual TEXT, updated_at TEXT)",
            # The same for the WhatsApp group, tracked apart so one side failing never touches the other.
            # expires_at: when WhatsApp drops the pin by itself (pins there always carry a duration).
            "CREATE TABLE IF NOT EXISTS event_wa_pins (event_id INTEGER PRIMARY KEY, chat_id TEXT NOT NULL, "
            "message_id TEXT NOT NULL, pinned INTEGER NOT NULL DEFAULT 0, manual TEXT, expires_at TEXT, updated_at TEXT)",
            # Members the operator trusts: their events publish without waiting for approval.
            "CREATE TABLE IF NOT EXISTS event_trusted_creators (platform TEXT NOT NULL, user_id TEXT NOT NULL, name TEXT, added_at TEXT NOT NULL, PRIMARY KEY (platform, user_id))",
            # Interest check: event ideas the operator is only considering (bot/utils/event_ideas.py).
            "CREATE TABLE IF NOT EXISTS event_ideas (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, "
            "when_text TEXT, place_type TEXT NOT NULL DEFAULT 'in_person', city TEXT, description TEXT, cover_path TEXT, "
            "link TEXT, status TEXT NOT NULL DEFAULT 'open', created_at TEXT, closed_at TEXT)",
            # Who is interested, per source: telegram (user id), whatsapp (voter id), site (browser token).
            "CREATE TABLE IF NOT EXISTS event_idea_interest (idea_id INTEGER NOT NULL, source TEXT NOT NULL, "
            "person TEXT NOT NULL, name TEXT, created_at TEXT, PRIMARY KEY (idea_id, source, person))",
            # Group posts of the ideas: ideas = JSON [[idea_id, poll option text], ...].
            # An interest check the operator started in a private chat, waiting for his ideas or his answer.
            "CREATE TABLE IF NOT EXISTS idea_chat_pending (platform TEXT NOT NULL, user_id TEXT NOT NULL, "
            "stage TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY (platform, user_id))",
            # Exact date / time / venue of an idea, so it shows as the same card as an event.
            "ALTER TABLE event_ideas ADD COLUMN event_date TEXT",
            "ALTER TABLE event_ideas ADD COLUMN event_time TEXT",
            "ALTER TABLE event_ideas ADD COLUMN place TEXT",
            # "maybe" from a one-idea WhatsApp poll; empty = interested.
            "ALTER TABLE event_idea_interest ADD COLUMN level TEXT",
            # The interest check's own form (a personal, short-lived link for the operator).
            "CREATE TABLE IF NOT EXISTS idea_forms (token TEXT PRIMARY KEY, platform TEXT NOT NULL, user_id TEXT NOT NULL, "
            "data TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', created_at TEXT NOT NULL, expires_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS event_idea_posts (id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL, "
            "target TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT, poll_stanza TEXT, ideas TEXT NOT NULL, created_at TEXT)",
            "CREATE TABLE IF NOT EXISTS event_whatsapp_rsvps (event_id INTEGER NOT NULL, voter_id TEXT NOT NULL, status TEXT NOT NULL, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (event_id, voter_id))",
            "ALTER TABLE emoji_puzzle_rounds ADD COLUMN session_id INTEGER",
            "CREATE TABLE IF NOT EXISTS verified_forum_topics (topic_id INTEGER PRIMARY KEY, verified_name TEXT NOT NULL, category_key TEXT NOT NULL UNIQUE, verification_source TEXT NOT NULL, verified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY (topic_id) REFERENCES forum_topics(topic_id))",
            "CREATE TABLE IF NOT EXISTS bot_message_routing (handler TEXT PRIMARY KEY, play_topic_id INTEGER, teaser_topic_ids TEXT NOT NULL DEFAULT '[]', updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS trivia_interest_responses (scheduled_msg_id INTEGER NOT NULL, user_id INTEGER NOT NULL, display_name TEXT, responded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (scheduled_msg_id, user_id))",
            "CREATE TABLE IF NOT EXISTS message_engagement (scheduled_msg_id INTEGER PRIMARY KEY, telegram_message_id INTEGER NOT NULL, channel_topic_id INTEGER, reactions INTEGER NOT NULL DEFAULT 0, distinct_reactors INTEGER NOT NULL DEFAULT 0, last_updated TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE INDEX IF NOT EXISTS idx_message_engagement_tg_id ON message_engagement(telegram_message_id, channel_topic_id)",
            "CREATE TABLE IF NOT EXISTS message_reactors (scheduled_msg_id INTEGER NOT NULL, user_id INTEGER NOT NULL, reaction_type TEXT, reacted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (scheduled_msg_id, user_id))",
            "CREATE TABLE IF NOT EXISTS chat_members (chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, username TEXT, display_name TEXT, first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, last_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (chat_id, user_id))",
            "CREATE INDEX IF NOT EXISTS idx_chat_members_chat ON chat_members(chat_id, last_seen_at DESC)",
            "CREATE TABLE IF NOT EXISTS action_cooldowns (cooldown_key TEXT PRIMARY KEY, claimed_at TEXT NOT NULL)",
            # T-172: operator feedback capture. Every rejection/edit of an
            # AI suggestion is stored so future generation can learn from it
            # (T-174). Data-capture only at this phase — no consumer yet.
            "CREATE TABLE IF NOT EXISTS content_feedback ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "source TEXT NOT NULL, "
            "content_type TEXT NOT NULL, "
            "topic_key TEXT, "
            "original_text TEXT NOT NULL, "
            "verdict TEXT NOT NULL, "
            "reason TEXT, "
            "corrected_text TEXT, "
            "suggestion_metadata TEXT"
            ")",
            "CREATE INDEX IF NOT EXISTS idx_content_feedback_type_time ON content_feedback(content_type, created_at DESC)",
            "CREATE INDEX IF NOT EXISTS idx_content_feedback_verdict ON content_feedback(verdict, created_at DESC)",
            # T-174: operator-approved style guidance learned from feedback.
            # Multiple versions can exist; status='active' is the one the
            # prompt builder reads. Apply requires explicit operator action.
            "CREATE TABLE IF NOT EXISTS content_style_profile ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "profile_key TEXT NOT NULL, "
            "version INTEGER NOT NULL, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "guidance TEXT NOT NULL, "
            "source_feedback_ids TEXT, "
            "status TEXT NOT NULL DEFAULT 'draft', "
            "UNIQUE (profile_key, version)"
            ")",
            "CREATE INDEX IF NOT EXISTS idx_style_profile_active ON content_style_profile(profile_key, status, version DESC)",
            # T-184 (Gap 4): audit trail of changes to config/operator_prefs.md.
            # Written by /teach, /apply-proposal, /untrain, /canonize (later).
            # Read by /api/operator-prefs/session-report so the operator can
            # see "what did the system learn this session?" in one place.
            "CREATE TABLE IF NOT EXISTS operator_prefs_changes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "source TEXT NOT NULL, "       # teach | apply-proposal | untrain | canonize
            "section TEXT NOT NULL, "      # e.g. 'Hebrew content rules', 'Good examples'
            "change_kind TEXT NOT NULL, "  # 'add' | 'remove' | 'replace'
            "before_excerpt TEXT, "
            "after_excerpt TEXT, "
            "source_feedback_ids TEXT"
            ")",
            "CREATE INDEX IF NOT EXISTS idx_prefs_changes_time ON operator_prefs_changes(created_at DESC)",
            # Gap 10 (2026-05-16): persist AI suggest jobs so a dashboard
            # restart mid-run doesn't return "AI suggest job not found".
            # The in-memory _AI_SUGGEST_JOBS dict still holds the live
            # asyncio.Task reference (not picklable); on startup any row
            # still marked pending/running is reclassified as failed so
            # the operator can retry.
            "CREATE TABLE IF NOT EXISTS ai_suggest_jobs ("
            "id TEXT PRIMARY KEY, "
            "status TEXT NOT NULL, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "completed_at TIMESTAMP, "
            "target_date TEXT, "
            "week_offset INTEGER NOT NULL DEFAULT 0, "
            "result_json TEXT, "
            "error TEXT"
            ")",
            "CREATE TABLE IF NOT EXISTS agent_api_actions ("
            "idempotency_key TEXT PRIMARY KEY, "
            "request_hash TEXT NOT NULL, "
            "status TEXT NOT NULL, "
            "response_json TEXT, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "completed_at TIMESTAMP"
            ")",
            "CREATE INDEX IF NOT EXISTS idx_ai_suggest_jobs_created ON ai_suggest_jobs(created_at DESC)",
            "CREATE TABLE IF NOT EXISTS weekly_checkin_posts ("
            "chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
            "week_key TEXT NOT NULL UNIQUE, pinned INTEGER NOT NULL DEFAULT 0, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (chat_id, topic_id, message_id))",
            # DM menu (bot/handlers/dm_menu.py): per-user opt-in to activity
            # types. Default is opt-in required — a user only gets DM heads-ups
            # for types they explicitly toggled on. Keyed (user_id, type).
            "CREATE TABLE IF NOT EXISTS user_activity_preferences ("
            "user_id INTEGER NOT NULL, "
            "activity_type TEXT NOT NULL, "
            "opted_in INTEGER NOT NULL DEFAULT 1, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (user_id, activity_type)"
            ")",
            # Dedupe log for opt-in DM notifications: one row per (scheduled
            # message, user) we've already DMed, so a re-dispatch never
            # double-notifies. Event rows key on the scheduled_messages.id
            # that produced them.
            "CREATE TABLE IF NOT EXISTS activity_notification_log ("
            "scheduled_msg_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "notified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (scheduled_msg_id, user_id)"
            ")",
            # Per-user pre-game reminder lead times (minutes), multi-select: a
            # user can pick several. One row per selected lead; no rows = no
            # reminders. 0 = remind at kickoff.
            "CREATE TABLE IF NOT EXISTS user_reminder_leads ("
            "user_id INTEGER NOT NULL, "
            "lead_minutes INTEGER NOT NULL, "
            "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (user_id, lead_minutes)"
            ")",
            # Dedupe for personal pre-game reminders: one row per (warm-up, user,
            # lead) already sent, so each selected lead fires at most once.
            "CREATE TABLE IF NOT EXISTS game_reminder_sent ("
            "warmup_msg_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "lead_minutes INTEGER NOT NULL, "
            "reminded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (warmup_msg_id, user_id, lead_minutes)"
            ")",
            # Engagement capture: a reply to one of the bot's scheduled posts.
            # The single highest-signal outcome for prompts (discussion/morning/
            # evening) — previously not recorded at all. One row per (post, user).
            "CREATE TABLE IF NOT EXISTS prompt_replies ("
            "scheduled_msg_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL, "
            "replied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, "
            "PRIMARY KEY (scheduled_msg_id, user_id)"
            ")",
            # Index the bot's outbound Telegram message id so an incoming reply
            # (reply_to_message.message_id) can be mapped back to its scheduled row.
            "CREATE INDEX IF NOT EXISTS idx_scheduled_sent_message_id ON scheduled_messages(sent_message_id)",
            "CREATE TABLE IF NOT EXISTS member_activity_events (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, activity_type TEXT NOT NULL, source_id TEXT NOT NULL, occurred_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(chat_id, user_id, activity_type, source_id))",
            "CREATE INDEX IF NOT EXISTS idx_member_activity_window ON member_activity_events(chat_id, occurred_at, user_id, activity_type)",
            "CREATE TABLE IF NOT EXISTS member_cleanup_campaigns (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, deadline_at TIMESTAMP NOT NULL, activity_window_days INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open')",
            "CREATE INDEX IF NOT EXISTS idx_cleanup_campaign_chat ON member_cleanup_campaigns(chat_id, status, deadline_at)",
            "CREATE TABLE IF NOT EXISTS member_cleanup_optins (campaign_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, opted_in_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(campaign_id, user_id))",
            "CREATE INDEX IF NOT EXISTS idx_cleanup_optins_chat ON member_cleanup_optins(chat_id, campaign_id, user_id)",
        ]
        for sql in migrations:
            try:
                await self._db.execute(sql)
            except Exception as e:  # noqa: BLE001
                if "duplicate column" not in str(e).lower():
                    logger.warning("Migration skipped/failed: %s (%s)", sql, e)

        await self._seed_default_handler_routing()
        await self._normalize_game_warmup_routing()
        await self._normalize_pending_game_warmup_topics()

    async def _normalize_game_warmup_routing(self):
        """Retained as a no-op migration hook.

        Warm-up RSVP rows are public teasers and should preserve the relevant
        topic chosen by the planner. Games launch in their play topic.
        """
        return

    async def _normalize_pending_game_warmup_topics(self):
        """Retained as a no-op migration hook.

        Do not rewrite pending warm-up rows: their stored channel_topic_id is
        the public topic where the teaser should appear.
        """
        return

    async def _seed_default_handler_routing(self):
        """Seed bot_message_routing with default per-handler targets on first run.

        Only inserts rows that don't exist yet (INSERT OR IGNORE), so operator
        edits via the dashboard are never overwritten. Defaults reflect the
        post-2026-04-22 routing decision: bot-generated content lives in
        botson_corner (4037); events go to welcome (341).
        """
        defaults = [
            ("trivia_round", 4037),
            ("trivia_scheduled", 4037),
            ("trivia_warmup", 4037),
            ("emoji_puzzle", 4037),
            ("free_games", 4037),
            ("facts_tidbit", 4037),
            ("facts_spooky", 4037),
            ("weekly_roundup", 4037),
            ("weekly_leaderboard", 4037),
            ("riddle_leaderboard", 4502),
            ("events_publish", 341),
            ("events_reminder", 341),
        ]
        for handler, topic_id in defaults:
            try:
                await self._db.execute(
                    "INSERT OR IGNORE INTO bot_message_routing (handler, play_topic_id, teaser_topic_ids) VALUES (?, ?, '[]')",
                    (handler, topic_id),
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("handler routing seed skipped/failed for %s: %s", handler, e)

    async def close(self):
        """Close database connection."""
        if self._db:
            await self._db.close()
            logger.info("Database connection closed")

    # ── Members ──────────────────────────────────────────────

    async def upsert_member(self, user_id: int, username: str | None, display_name: str):
        """Insert or update a member."""
        await self._db.execute(
            """INSERT INTO members (user_id, username, display_name)
               VALUES (?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   username = excluded.username,
                   display_name = excluded.display_name""",
            (user_id, username, display_name),
        )
        await self._db.commit()

    async def get_member(self, user_id: int) -> dict | None:
        """Get a member by user_id."""
        async with self._db.execute(
            "SELECT * FROM members WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_members_for_tagging(self) -> list[dict]:
        """Return the known member roster used by the Telegram tag command."""
        async with self._db.execute(
            "SELECT user_id, username, display_name FROM members ORDER BY user_id"
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def upsert_chat_member(self, chat_id: int, user_id: int, username: str | None, display_name: str):
        """Record a member as observed in one specific Telegram chat."""
        await self._db.execute(
            """INSERT INTO chat_members (chat_id, user_id, username, display_name)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(chat_id, user_id) DO UPDATE SET
                   username = excluded.username,
                   display_name = excluded.display_name,
                   last_seen_at = CURRENT_TIMESTAMP""",
            (chat_id, user_id, username, display_name),
        )
        await self._db.commit()

    async def upsert_chat_members(self, members: list[tuple[int, int, str | None, str]]):
        """Record a refreshed member roster in one transaction."""
        await self._db.executemany(
            """INSERT INTO chat_members (chat_id, user_id, username, display_name)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(chat_id, user_id) DO UPDATE SET
                   username = excluded.username,
                   display_name = excluded.display_name,
                   last_seen_at = CURRENT_TIMESTAMP""",
            members,
        )
        await self._db.commit()

    async def claim_action_cooldown(self, key: str, cooldown_seconds: int) -> bool:
        """Atomically claim a keyed action if its previous cooldown expired."""
        now = datetime.now(_IL_TZ)
        claimed_at = now.strftime("%Y-%m-%d %H:%M:%S")
        expires_before = (now - timedelta(seconds=int(cooldown_seconds))).strftime("%Y-%m-%d %H:%M:%S")
        cursor = await self._db.execute(
            """INSERT INTO action_cooldowns (cooldown_key, claimed_at)
               VALUES (?, ?)
               ON CONFLICT(cooldown_key) DO UPDATE SET claimed_at = excluded.claimed_at
               WHERE action_cooldowns.claimed_at <= ?""",
            (key, claimed_at, expires_before),
        )
        await self._db.commit()
        return cursor.rowcount == 1

    async def get_chat_members_for_tagging(self, chat_id: int) -> list[dict]:
        """Return the known member roster for one Telegram chat."""
        async with self._db.execute(
            """SELECT user_id, username, display_name
               FROM chat_members WHERE chat_id = ? ORDER BY user_id""",
            (chat_id,),
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def record_weekly_checkin_post(self, chat_id, topic_id, message_id, week_key):
        await self._db.execute(
            "INSERT OR IGNORE INTO weekly_checkin_posts (chat_id,topic_id,message_id,week_key) VALUES (?,?,?,?)",
            (chat_id, topic_id, message_id, week_key),
        )
        await self._db.commit()

    async def is_weekly_checkin_post(self, chat_id, topic_id, message_id):
        async with self._db.execute(
            "SELECT 1 FROM weekly_checkin_posts WHERE chat_id=? AND topic_id=? AND message_id=?",
            (chat_id, topic_id, message_id),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def weekly_checkin_pins(self, chat_id, topic_id):
        async with self._db.execute(
            "SELECT message_id FROM weekly_checkin_posts WHERE chat_id=? AND topic_id=? AND pinned=1",
            (chat_id, topic_id),
        ) as cursor:
            return [row[0] for row in await cursor.fetchall()]

    async def set_weekly_checkin_pin(self, chat_id, topic_id, message_id, pinned):
        await self._db.execute(
            "UPDATE weekly_checkin_posts SET pinned=? WHERE chat_id=? AND topic_id=? AND message_id=?",
            (int(pinned), chat_id, topic_id, message_id),
        )
        await self._db.commit()

    async def record_member_activity(self, chat_id: int, user_id: int, activity_type: str, source_id: str) -> None:
        """Record one deduplicated member activity signal."""
        await self._db.execute(
            """INSERT OR IGNORE INTO member_activity_events
               (chat_id, user_id, activity_type, source_id, occurred_at)
               VALUES (?, ?, ?, ?, ?)""",
            (chat_id, user_id, activity_type, str(source_id), _now_il()),
        )
        await self._db.commit()

    async def record_recent_community_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        thread_id: int | None,
        sender_name: str,
        source: str = "member",
        text: str,
        occurred_at: datetime | str,
        retention_hours: int = 24,
    ) -> None:
        """Keep minimal group context temporarily for private agent read-back."""
        occurred = (
            occurred_at if isinstance(occurred_at, datetime)
            else datetime.fromisoformat(occurred_at)
        )
        if occurred.tzinfo is None:
            occurred = occurred.replace(tzinfo=timezone.utc)
        occurred = occurred.astimezone(timezone.utc)
        occurred_text = occurred.isoformat(timespec="seconds")
        expires_text = (occurred + timedelta(hours=retention_hours)).isoformat(timespec="seconds")
        now_text = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await self._db.execute(
            "DELETE FROM recent_community_messages WHERE expires_at <= ?", (now_text,)
        )
        await self._db.execute(
            """INSERT OR REPLACE INTO recent_community_messages
               (chat_id, message_id, thread_id, sender_name, source, text, occurred_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (chat_id, message_id, thread_id, sender_name, source, text, occurred_text, expires_text),
        )
        await self._db.commit()

    async def get_recent_community_messages(
        self, chat_id: int, *, since: datetime, limit: int = 100, thread_id: int | None = None,
        prune_expired: bool = True
    ) -> list[dict]:
        """Read unexpired message context for one configured community."""
        now_text = datetime.now(timezone.utc).isoformat(timespec="seconds")
        since_text = since.astimezone(timezone.utc).isoformat(timespec="seconds")
        if prune_expired:
            await self._db.execute(
                "DELETE FROM recent_community_messages WHERE expires_at <= ?", (now_text,)
            )
        topic_clause = " AND thread_id = ?" if thread_id is not None else ""
        parameters = [chat_id, since_text, now_text]
        if thread_id is not None:
            parameters.append(thread_id)
        parameters.append(limit)
        async with self._db.execute(
            """SELECT message_id, thread_id, sender_name, source, text, occurred_at
               FROM recent_community_messages
               WHERE chat_id = ? AND occurred_at >= ? AND expires_at > ?""" + topic_clause +
            " ORDER BY occurred_at DESC, message_id DESC LIMIT ?",
            parameters,
        ) as cursor:
            rows = [dict(row) for row in await cursor.fetchall()]
        if prune_expired:
            await self._db.commit()
        rows = list(reversed(rows))
        return rows

    async def claim_community_reply(self, chat_id: int, inbound_message_id: int) -> bool:
        """Atomically allow at most one automatic reply attempt per inbound message."""
        async with self._db.execute(
            """INSERT OR IGNORE INTO community_reply_receipts
               (chat_id, inbound_message_id, status) VALUES (?, ?, 'claimed')""",
            (chat_id, inbound_message_id),
        ) as cursor:
            claimed = cursor.rowcount == 1
        await self._db.commit()
        return claimed

    async def finish_community_reply(
        self,
        chat_id: int,
        inbound_message_id: int,
        *,
        status: str,
        reply_message_id: int | None = None,
    ) -> None:
        """Record the terminal result for one claimed automatic reply."""
        if status not in {"sent", "skipped", "failed"}:
            raise ValueError("invalid community reply receipt status")
        await self._db.execute(
            """UPDATE community_reply_receipts
               SET status = ?, reply_message_id = ?
               WHERE chat_id = ? AND inbound_message_id = ?""",
            (status, reply_message_id, chat_id, inbound_message_id),
        )
        await self._db.commit()

    async def get_recent_scheduled_community_messages(
        self, *, since: datetime, limit: int = 100, thread_id: int | None = None
    ) -> list[dict]:
        """Read Botson's recently sent main-group calendar messages."""
        since_text = since.astimezone(_IL_TZ).strftime("%Y-%m-%d %H:%M:%S")
        topic_clause = " AND channel_topic_id = ?" if thread_id is not None else ""
        parameters = [since_text]
        if thread_id is not None:
            parameters.append(thread_id)
        parameters.append(limit)
        async with self._db.execute(
            """SELECT sent_message_id AS message_id, channel_topic_id AS thread_id,
                      'Botson' AS sender_name, text, sent_at AS occurred_at
               FROM scheduled_messages
               WHERE status = 'sent' AND target_group = 'main'
                 AND sent_message_id IS NOT NULL AND sent_at >= ?""" + topic_clause +
            " ORDER BY sent_at DESC, id DESC LIMIT ?",
            parameters,
        ) as cursor:
            rows = [dict(row) for row in await cursor.fetchall()]
        for row in rows:
            sent_at = datetime.strptime(row["occurred_at"], "%Y-%m-%d %H:%M:%S")
            row["occurred_at"] = sent_at.replace(tzinfo=_IL_TZ).astimezone(timezone.utc).isoformat(timespec="seconds")
            row["source"] = "botson"
        return list(reversed(rows))

    async def create_member_cleanup_campaign(self, chat_id: int, *, deadline_at: str, activity_window_days: int) -> int:
        cursor = await self._db.execute(
            """INSERT INTO member_cleanup_campaigns
               (chat_id, deadline_at, activity_window_days) VALUES (?, ?, ?)""",
            (chat_id, deadline_at, activity_window_days),
        )
        await self._db.commit()
        return int(cursor.lastrowid)

    async def record_member_cleanup_optin(self, campaign_id: int, chat_id: int, user_id: int) -> None:
        await self._db.execute(
            """INSERT OR IGNORE INTO member_cleanup_optins
               (campaign_id, chat_id, user_id) VALUES (?, ?, ?)""",
            (campaign_id, chat_id, user_id),
        )
        await self._db.commit()

    async def get_member_activity_report(self, chat_id: int, *, window_days: int, campaign_id: int | None = None, limit: int = 50) -> dict:
        cutoff = (datetime.now(_IL_TZ) - timedelta(days=window_days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = await self._db.execute_fetchall(
            """SELECT cm.user_id, cm.display_name, cm.username, cm.first_seen_at,
                      COALESCE(SUM(CASE WHEN mae.activity_type='message' THEN 1 ELSE 0 END), 0) messages,
                      COALESCE(SUM(CASE WHEN mae.activity_type='reaction' THEN 1 ELSE 0 END), 0) reactions,
                      COALESCE(SUM(CASE WHEN mae.activity_type='poll_vote' THEN 1 ELSE 0 END), 0) poll_votes,
                      COALESCE(SUM(CASE WHEN mae.activity_type='join' THEN 1 ELSE 0 END), 0) joins
               FROM chat_members cm
               LEFT JOIN member_activity_events mae
                 ON mae.chat_id=cm.chat_id AND mae.user_id=cm.user_id AND mae.occurred_at >= ?
               WHERE cm.chat_id=?
               GROUP BY cm.user_id
               ORDER BY (messages + reactions + poll_votes) DESC, cm.display_name COLLATE NOCASE""",
            (cutoff, chat_id),
        )
        optins: set[int] = set()
        if campaign_id is not None:
            optin_rows = await self._db.execute_fetchall(
                "SELECT user_id FROM member_cleanup_optins WHERE campaign_id=?", (campaign_id,)
            )
            optins = {int(row["user_id"]) for row in optin_rows}
        members = [dict(row) for row in rows]
        for member in members:
            member["opted_in"] = int(member["user_id"]) in optins
            member["active"] = bool(member["messages"] or member["reactions"] or member["poll_votes"])
        candidates = [m for m in members if not m["active"] and not m["opted_in"]]
        return {
            "members": members,
            "total": len(members),
            "active": sum(1 for m in members if m["active"]),
            "opted_in": sum(1 for m in members if m["opted_in"]),
            "candidates": candidates[:limit],
            "candidate_count": len(candidates),
        }

    async def get_member_count_since(self, since: datetime) -> int:
        """Count members who joined since a given datetime."""
        async with self._db.execute(
            "SELECT COUNT(*) FROM members WHERE joined_at >= ?", (since.isoformat(),)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0]

    # ── Points / Levels ──────────────────────────────────────

    async def add_points(self, user_id: int, points: int = 1) -> int:
        """Add points to a user. Returns the point count BEFORE adding."""
        async with self._db.execute(
            "SELECT karma_points FROM members WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            old_points = row[0] if row else 0

        await self._db.execute(
            "UPDATE members SET karma_points = karma_points + ? WHERE user_id = ?",
            (points, user_id),
        )
        await self._db.commit()
        return old_points

    async def get_points(self, user_id: int) -> int:
        """Get points for a user."""
        async with self._db.execute(
            "SELECT karma_points FROM members WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_leaderboard(self, limit: int = 10) -> list[dict]:
        """Get top points earners."""
        async with self._db.execute(
            "SELECT user_id, display_name, karma_points FROM members ORDER BY karma_points DESC LIMIT ?",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def reset_points(self):
        """Reset all points (new season)."""
        await self._db.execute("UPDATE members SET karma_points = 0")
        await self._db.commit()

    # ── Daily Prompts ────────────────────────────────────────

    async def seed_prompts(self, prompts: dict[str, list[str]]):
        """Compatibility no-op: reusable conversation pools are retired.

        Keep existing rows and usage history intact; startup must not restore
        static starters from an older configuration.
        """
        return None

    async def seed_emoji_puzzles(self, puzzles: list[dict]):
        """Seed emoji puzzles from YAML if the pool is still empty."""
        async with self._db.execute("SELECT COUNT(*) FROM emoji_puzzles") as cursor:
            count = (await cursor.fetchone())[0]

        if count > 0 or not puzzles:
            return

        from ..utils.game_categories import canonical_emoji_media_type
        for puzzle in puzzles:
            aliases = puzzle.get("aliases", []) or []
            await self._db.execute(
                """INSERT INTO emoji_puzzles
                   (emoji_prompt, answer_he, answer_en, aliases, difficulty, media_type, enabled, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    puzzle["emoji_prompt"],
                    puzzle["answer_he"],
                    puzzle["answer_en"],
                    json.dumps(aliases, ensure_ascii=False),
                    int(puzzle.get("difficulty", 2)),
                    canonical_emoji_media_type(puzzle.get("media_type", "general")),
                    1 if puzzle.get("enabled", True) else 0,
                    _now_il(),
                ),
            )
        await self._db.commit()
        logger.info("Seeded %d emoji puzzles", len(puzzles))

    async def get_random_prompt(self, prompt_type: str) -> str:
        """Return no sendable starter; preserve archived rows and usage flags."""
        return ""

    # ── Spam Log ─────────────────────────────────────────────

    async def log_spam(self, user_id: int, message_text: str, rule: str, action: str):
        """Log a spam action."""
        await self._db.execute(
            "INSERT INTO spam_log (user_id, message_text, rule_triggered, action) VALUES (?, ?, ?, ?)",
            (user_id, message_text, rule, action),
        )
        await self._db.commit()

    async def get_recent_messages(self, user_id: int, seconds: int = 60) -> list[dict]:
        """Get recent messages from a user for duplicate detection."""
        since = (datetime.now(_IL_TZ) - timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            "SELECT message_text FROM spam_log WHERE user_id = ? AND timestamp >= ?",
            (user_id, since),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ── Streaks ──────────────────────────────────────────────

    async def update_streak(self, user_id: int):
        """Update a member's goal streak."""
        today = date.today()

        async with self._db.execute(
            "SELECT current_streak, longest_streak, last_post_date FROM streaks WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if not row:
            await self._db.execute(
                "INSERT INTO streaks (user_id, current_streak, longest_streak, last_post_date) VALUES (?, 1, 1, ?)",
                (user_id, today.isoformat()),
            )
        else:
            last_date = date.fromisoformat(row[2]) if row[2] else None
            if last_date == today:
                return  # Already posted today
            elif last_date == today - timedelta(days=1):
                new_streak = row[0] + 1
            else:
                new_streak = 1

            longest = max(row[1], new_streak)
            await self._db.execute(
                "UPDATE streaks SET current_streak = ?, longest_streak = ?, last_post_date = ? WHERE user_id = ?",
                (new_streak, longest, today.isoformat(), user_id),
            )

        await self._db.commit()

    async def get_streak(self, user_id: int) -> dict:
        """Get streak info for a user."""
        async with self._db.execute(
            "SELECT current_streak, longest_streak, last_post_date FROM streaks WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {"current": row[0], "longest": row[1], "last_date": row[2]}
            return {"current": 0, "longest": 0, "last_date": None}

    async def get_top_streaks(self, limit: int = 5) -> list[dict]:
        """Get top streak holders."""
        async with self._db.execute(
            """SELECT s.user_id, m.display_name, s.current_streak, s.longest_streak
               FROM streaks s JOIN members m ON s.user_id = m.user_id
               ORDER BY s.current_streak DESC LIMIT ?""",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ── Stats ────────────────────────────────────────────────

    async def get_weekly_leaders(self, limit: int = 3) -> list[dict]:
        """Get top point earners from the last seven days."""
        cutoff = (datetime.now(_IL_TZ) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            """SELECT a.target_user_id, a.description, m.display_name, m.karma_points
               FROM activity_log a
               JOIN members m ON m.user_id = a.target_user_id
               WHERE a.timestamp >= ?
                 AND a.target_user_id IS NOT NULL
                 AND a.description LIKE '+%'""",
            (cutoff,),
        ) as cursor:
            rows = await cursor.fetchall()

        scores: dict[int, dict] = {}
        for row in rows:
            match = re.match(r"^\+(\d+)\b", row[1] or "")
            if not match:
                continue
            user_id = int(row[0])
            entry = scores.setdefault(user_id, {
                "user_id": user_id,
                "display_name": row[2],
                "karma_points": int(row[3] or 0),
                "weekly_stars": 0,
            })
            entry["weekly_stars"] += int(match.group(1))

        return sorted(
            scores.values(),
            key=lambda m: (-m["weekly_stars"], -m["karma_points"], m["display_name"] or ""),
        )[:limit]

    async def get_weekly_riddle_leaders(self, limit: int = 10) -> list[dict]:
        """Top quiz-point earners (guess polls) from the last seven days.

        Quiz points are logged by ``award_quiz_points`` as ``+N quiz:<msg_id> name``.
        """
        cutoff = (datetime.now(_IL_TZ) - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            """SELECT a.target_user_id, a.description, m.display_name
               FROM activity_log a
               JOIN members m ON m.user_id = a.target_user_id
               WHERE a.timestamp >= ?
                 AND a.action_type = 'points'
                 AND a.target_user_id IS NOT NULL
                 AND a.description LIKE '+% quiz:%'""",
            (cutoff,),
        ) as cursor:
            rows = await cursor.fetchall()

        scores: dict[int, dict] = {}
        for row in rows:
            match = re.match(r"^\+(\d+)\s+quiz:", row[1] or "")
            if not match:
                continue
            user_id = int(row[0])
            entry = scores.setdefault(user_id, {
                "user_id": user_id,
                "display_name": row[2],
                "points": 0,
                "wins": 0,
            })
            entry["points"] += int(match.group(1))
            entry["wins"] += 1

        return sorted(
            scores.values(),
            key=lambda m: (-m["points"], -m["wins"], m["display_name"] or ""),
        )[:limit]

    # ── Events ───────────────────────────────────────────────

    async def create_event(self, title: str, description: str, event_date: str,
                           event_time: str | None, location: str | None,
                           created_by: int,
                           cover_path: str | None = None,
                           auto_pin: bool = False,
                           topic_id: int | None = None,
                           source_poll_message_id: int | None = None,
                           source_poll_option_key: str | None = None) -> int:
        """Create a new event. Returns event ID.

        New optional fields support dashboard-driven Telegram posting:
          cover_path:           media path (relative to MEDIA_DIR) for photo+caption layout
          auto_pin:             pin the posted Telegram message
          topic_id:             forum topic to post into (message_thread_id)
          source_poll_*:        provenance for events created from a poll's winning option
        """
        async with self._db.execute(
            """INSERT INTO events (title, description, event_date, event_time, location,
                                   created_by, cover_path, auto_pin, topic_id,
                                   source_poll_message_id, source_poll_option_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (title, description, event_date, event_time, location, created_by,
             cover_path, 1 if auto_pin else 0, topic_id,
             source_poll_message_id, source_poll_option_key),
        ) as cursor:
            event_id = cursor.lastrowid
        await self._db.commit()
        return event_id

    async def get_event(self, event_id: int) -> dict | None:
        """Get an event by ID."""
        async with self._db.execute(
            "SELECT * FROM events WHERE id = ? AND active = 1", (event_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_upcoming_events(self, limit: int = 10) -> list[dict]:
        """Get upcoming active events."""
        today = date.today().isoformat()
        async with self._db.execute(
            """SELECT * FROM events WHERE active = 1 AND event_date >= ?
               ORDER BY event_date ASC, event_time ASC LIMIT ?""",
            (today, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_all_events(self) -> list[dict]:
        """Get all events (for dashboard)."""
        async with self._db.execute(
            "SELECT * FROM events ORDER BY event_date DESC"
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_published_events(self, main_chat_id: int) -> list[dict]:
        """Events that really went out to the community (for the month calendar).

        Included: active rows with a posted message that went to the main Telegram
        group or the main WhatsApp group, plus /event posts, which record no
        destination but always go to the main group. Left out: deleted, unpublished
        and test-group rows, rows whose member request is not approved, and planner
        cards (their date is when the post went out, not when the event is).
        """
        async with self._db.execute(
            """SELECT e.id, e.title, e.event_date, e.event_time, e.location, e.cover_path, e.description,
                      e.message_id, e.tg_chat_id, e.topic_id,
                      (SELECT r.organizer FROM event_requests r WHERE r.event_id = e.id LIMIT 1) AS organizer,
                      (SELECT r.requester_name FROM event_requests r WHERE r.event_id = e.id LIMIT 1) AS requester_name,
                      (SELECT r.link FROM event_requests r WHERE r.event_id = e.id LIMIT 1) AS link
               FROM events e
               WHERE e.active = 1 AND e.message_id IS NOT NULL
                 AND ((? != 0 AND e.tg_chat_id = ?)
                      OR e.wa_target = 'whatsapp'
                      OR (e.tg_chat_id IS NULL AND e.created_by != 0))
                 AND NOT EXISTS (SELECT 1 FROM event_requests r
                                 WHERE r.event_id = e.id AND r.status != 'approved')
                 AND NOT (e.tg_chat_id IS NULL AND EXISTS (
                          SELECT 1 FROM scheduled_messages s
                          WHERE s.message_type = 'event' AND s.sent_message_id = e.message_id))
               ORDER BY e.event_date, e.event_time""",
            (main_chat_id, main_chat_id),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def update_event_rsvp(self, event_id: int, user_id: int, status: str):
        """Update RSVP for an event. Status: 'yes' or 'maybe'."""
        import json
        event = await self.get_event(event_id)
        if not event:
            return

        yes_list = json.loads(event["rsvp_yes"])
        maybe_list = json.loads(event["rsvp_maybe"])

        # Remove from both lists first
        yes_list = [uid for uid in yes_list if uid != user_id]
        maybe_list = [uid for uid in maybe_list if uid != user_id]

        if status == "yes":
            yes_list.append(user_id)
        elif status == "maybe":
            maybe_list.append(user_id)

        await self._db.execute(
            "UPDATE events SET rsvp_yes = ?, rsvp_maybe = ? WHERE id = ?",
            (json.dumps(yes_list), json.dumps(maybe_list), event_id),
        )
        await self._db.commit()

    async def set_event_whatsapp_poll(self, event_id: int, target: str, poll_stanza: str):
        await self._db.execute(
            "UPDATE events SET wa_target = ?, wa_poll_stanza = ? WHERE id = ?",
            (target, poll_stanza, event_id),
        )
        await self._db.commit()

    async def set_event_whatsapp_message(self, event_id: int, message_id: str | None):
        await self._db.execute("UPDATE events SET wa_message_id = ? WHERE id = ?", (message_id, event_id))
        await self._db.commit()

    async def get_whatsapp_event_posts(self, target: str) -> list[dict]:
        """Event posts the bot made in one WhatsApp group ('whatsapp' or 'whatsapp_test'), for pinning."""
        async with self._db.execute(
            """SELECT e.id, e.event_date, e.wa_message_id FROM events e
               WHERE e.active = 1 AND e.wa_target = ? AND e.wa_message_id IS NOT NULL AND e.wa_message_id != ''
                 AND NOT EXISTS (SELECT 1 FROM event_requests r WHERE r.event_id = e.id AND r.status != 'approved')
               ORDER BY e.event_date, e.event_time, e.id""",
            (target,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def list_event_wa_pins(self) -> dict[int, dict]:
        async with self._db.execute("SELECT * FROM event_wa_pins") as cursor:
            return {int(r["event_id"]): dict(r) for r in await cursor.fetchall()}

    async def save_event_wa_pin(self, event_id: int, *, chat_id: str, message_id: str, pinned: bool | None = None,
                                manual: str | None = "keep", expires_at: str | None = "keep") -> None:
        """Record the WhatsApp pin state. "keep" leaves that field as it is."""
        now = datetime.now(timezone.utc).isoformat()
        await self._db.execute(
            "INSERT INTO event_wa_pins (event_id, chat_id, message_id, pinned, manual, expires_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING",
            (event_id, chat_id, message_id, 1 if pinned else 0, None if manual == "keep" else manual,
             None if expires_at == "keep" else expires_at, now))
        sets, args = ["chat_id = ?", "message_id = ?", "updated_at = ?"], [chat_id, message_id, now]
        if pinned is not None:
            sets.append("pinned = ?")
            args.append(1 if pinned else 0)
        if manual != "keep":
            sets.append("manual = ?")
            args.append(manual)
        if expires_at != "keep":
            sets.append("expires_at = ?")
            args.append(expires_at)
        await self._db.execute(f"UPDATE event_wa_pins SET {', '.join(sets)} WHERE event_id = ?", (*args, event_id))
        await self._db.commit()

    async def get_event_by_whatsapp_poll(self, poll_stanza: str) -> dict | None:
        async with self._db.execute(
            "SELECT * FROM events WHERE wa_poll_stanza = ? AND active = 1 ORDER BY id DESC LIMIT 1",
            (poll_stanza,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def set_event_whatsapp_rsvp(self, event_id: int, voter_id: str, status: str | None):
        """Record a WhatsApp member's answer; status None clears it (vote removed)."""
        if status in ("yes", "maybe"):
            await self._db.execute(
                """INSERT INTO event_whatsapp_rsvps (event_id, voter_id, status) VALUES (?, ?, ?)
                   ON CONFLICT(event_id, voter_id) DO UPDATE SET status = excluded.status,
                   updated_at = CURRENT_TIMESTAMP""",
                (event_id, voter_id, status),
            )
        else:
            await self._db.execute(
                "DELETE FROM event_whatsapp_rsvps WHERE event_id = ? AND voter_id = ?",
                (event_id, voter_id),
            )
        await self._db.commit()

    async def get_event_whatsapp_counts(self, event_id: int) -> dict:
        """{'yes': n, 'maybe': n} from WhatsApp. Counts only: WhatsApp members'
        identities are never shown in the Telegram group."""
        counts = {"yes": 0, "maybe": 0}
        async with self._db.execute(
            "SELECT status, COUNT(*) AS n FROM event_whatsapp_rsvps WHERE event_id = ? GROUP BY status",
            (event_id,),
        ) as cursor:
            for row in await cursor.fetchall():
                if row["status"] in counts:
                    counts[row["status"]] = row["n"]
        return counts

    async def create_event_request(self, *, token: str, platform: str, requester_id: str,
                                   requester_name: str, created_at: str, expires_at: str) -> int:
        async with self._db.execute(
            """INSERT INTO event_requests (token, platform, requester_id, requester_name, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (token, platform, requester_id, requester_name, created_at, expires_at),
        ) as cursor:
            rid = cursor.lastrowid
        await self._db.commit()
        return rid

    async def draft_short_link(self, *, request_id: int, url: str, code: str, now: str, cap: int) -> str | None:
        """The code of a link, made now if it is new. A new one counts against the form's cap.
        None when the cap is reached or `code` is taken."""
        async def existing():
            async with self._db.execute("SELECT code FROM event_short_links WHERE url = ?", (url,)) as cursor:
                row = await cursor.fetchone()
            return row["code"] if row else None

        if not await existing():
            async with self._db.execute(
                "UPDATE event_requests SET short_links = short_links + 1 WHERE id = ? AND status = 'open' AND short_links < ?",
                (request_id, cap),
            ) as cursor:
                allowed = cursor.rowcount > 0
            if allowed:
                await self._db.execute(
                    "INSERT OR IGNORE INTO event_short_links (code, url, created_at, published) VALUES (?, ?, ?, 0)", (code, url, now))
            await self._db.commit()
        else:  # still being used in a form: keep an unpublished one alive
            await self._db.execute("UPDATE event_short_links SET created_at = ? WHERE url = ? AND published = 0", (now, url))
            await self._db.commit()
        return await existing()

    async def publish_short_link(self, url: str) -> str | None:
        """The code the form preview showed for this link, kept for good; None if there is none."""
        await self._db.execute("UPDATE event_short_links SET published = 1 WHERE url = ?", (url,))
        await self._db.commit()
        async with self._db.execute("SELECT code FROM event_short_links WHERE url = ?", (url,)) as cursor:
            row = await cursor.fetchone()
        return row["code"] if row else None

    async def short_link_url(self, code: str, drafts_since: str) -> str | None:
        async with self._db.execute(
            "SELECT url FROM event_short_links WHERE code = ? AND (published = 1 OR created_at >= ?)", (code, drafts_since),
        ) as cursor:
            row = await cursor.fetchone()
        return row["url"] if row else None

    async def claim_event_picture(self, *, platform: str, user_ids: list[str], day: str, cap: int) -> bool:
        """Use up one of a person's picture reads for the day. One statement, so two
        pictures sent together can't both slip under the cap."""
        return await self._claim_read("event_picture_reads", platform, user_ids, day, cap)

    async def claim_event_text(self, *, platform: str, user_ids: list[str], day: str, cap: int) -> int | None:
        """Use up one of a person's text / link reads for the day: the claim's id, or None at the cap."""
        if not await self._claim_read("event_text_reads", platform, user_ids, day, cap):
            return None
        async with self._db.execute("SELECT MAX(id) FROM event_text_reads WHERE platform = ? AND user_id = ? AND day = ?",
                                    (platform, user_ids[0], day)) as cursor:
            return (await cursor.fetchone())[0]

    async def release_event_text(self, claim_id: int) -> None:
        """Give a read back (the message was not an event after all)."""
        await self._db.execute("DELETE FROM event_text_reads WHERE id = ?", (claim_id,))
        await self._db.commit()

    async def _claim_read(self, table: str, platform: str, user_ids: list[str], day: str, cap: int) -> bool:
        assert table in ("event_picture_reads", "event_text_reads")
        marks = ", ".join("?" for _ in user_ids)
        async with self._db.execute(
            f"""INSERT INTO {table} (platform, user_id, day)
                SELECT ?, ?, ? WHERE (SELECT COUNT(*) FROM {table}
                                      WHERE platform = ? AND day = ? AND user_id IN ({marks})) < ?""",
            (platform, user_ids[0], day, platform, day, *user_ids, cap),
        ) as cursor:
            claimed = cursor.rowcount > 0
        await self._db.commit()
        return claimed

    async def set_event_text_pending(self, *, platform: str, user_id: str, data: str, created_at: str) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO event_text_pending (platform, user_id, data, created_at) VALUES (?, ?, ?, ?)",
            (platform, user_id, data, created_at))
        await self._db.commit()

    async def take_event_text_pending(self, *, platform: str, user_ids: list[str]) -> dict | None:
        """The waiting question for any of a person's ids, removed as it is read (it is answered once)."""
        marks = ", ".join("?" for _ in user_ids)
        async with self._db.execute(
            f"SELECT user_id, data, created_at FROM event_text_pending WHERE platform = ? AND user_id IN ({marks}) "
            "ORDER BY created_at DESC", (platform, *user_ids)) as cursor:
            rows = [dict(r) for r in await cursor.fetchall()]
        if not rows:
            return None
        await self._db.execute(f"DELETE FROM event_text_pending WHERE platform = ? AND user_id IN ({marks})",
                               (platform, *user_ids))
        await self._db.commit()
        return rows[0]

    # ── Event ideas (interest check) ──

    async def create_idea_form(self, *, token: str, platform: str, user_id: str, data: str, created_at: str,
                               expires_at: str) -> None:
        await self._db.execute(
            "INSERT INTO idea_forms (token, platform, user_id, data, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (token, platform, user_id, data, created_at, expires_at))
        await self._db.commit()

    async def get_idea_form(self, token: str) -> dict | None:
        async with self._db.execute("SELECT * FROM idea_forms WHERE token = ?", (token,)) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def update_idea_form(self, token: str, **fields) -> None:
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self._db.execute(f"UPDATE idea_forms SET {cols} WHERE token = ?", (*fields.values(), token))
        await self._db.commit()

    async def set_idea_chat_pending(self, *, platform: str, user_id: str, stage: str, data: str, created_at: str) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO idea_chat_pending (platform, user_id, stage, data, created_at) VALUES (?, ?, ?, ?, ?)",
            (platform, str(user_id), stage, data, created_at))
        await self._db.commit()

    async def get_idea_chat_pending(self, *, platform: str, user_id: str) -> dict | None:
        async with self._db.execute("SELECT * FROM idea_chat_pending WHERE platform = ? AND user_id = ?",
                                    (platform, str(user_id))) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def clear_idea_chat_pending(self, *, platform: str, user_id: str) -> bool:
        """True when there was one to take (only the first of two answers at once wins)."""
        async with self._db.execute("DELETE FROM idea_chat_pending WHERE platform = ? AND user_id = ?",
                                    (platform, str(user_id))) as cursor:
            taken = cursor.rowcount > 0
        await self._db.commit()
        return taken

    async def create_event_idea(self, **fields) -> int:
        fields = {**fields, "created_at": datetime.now(timezone.utc).isoformat()}
        cols = ", ".join(fields)
        async with self._db.execute(f"INSERT INTO event_ideas ({cols}) VALUES ({', '.join('?' for _ in fields)})",
                                    tuple(fields.values())) as cursor:
            idea_id = cursor.lastrowid
        await self._db.commit()
        return int(idea_id)

    async def update_event_idea(self, idea_id: int, **fields) -> None:
        if fields:
            await self._db.execute(f"UPDATE event_ideas SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                                   (*fields.values(), idea_id))
            await self._db.commit()

    async def get_event_idea(self, idea_id: int) -> dict | None:
        async with self._db.execute("SELECT * FROM event_ideas WHERE id = ?", (idea_id,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_event_ideas(self, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM event_ideas", ()
        if status:
            sql, args = sql + " WHERE status = ?", (status,)
        async with self._db.execute(sql + " ORDER BY id", args) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def add_idea_interest(self, idea_id: int, source: str, person: str, name: str | None,
                                level: str | None = None) -> bool:
        """True when this is a new answer; the same person on the same platform counts once."""
        async with self._db.execute(
            "INSERT OR IGNORE INTO event_idea_interest (idea_id, source, person, name, created_at, level) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (idea_id, source, str(person), name, datetime.now(timezone.utc).isoformat(), level),
        ) as cursor:
            added = cursor.rowcount > 0
        if not added:  # a changed answer ("maybe" -> "yes") replaces the earlier one
            await self._db.execute("UPDATE event_idea_interest SET level = ? WHERE idea_id = ? AND source = ? AND person = ?",
                                   (level, idea_id, source, str(person)))
        if not added and name:
            await self._db.execute("UPDATE event_idea_interest SET name = ? WHERE idea_id = ? AND source = ? AND person = ?",
                                   (name, idea_id, source, str(person)))
        await self._db.commit()
        return added

    async def remove_idea_interest(self, idea_id: int, source: str, person: str) -> bool:
        async with self._db.execute("DELETE FROM event_idea_interest WHERE idea_id = ? AND source = ? AND person = ?",
                                    (idea_id, source, str(person))) as cursor:
            removed = cursor.rowcount > 0
        await self._db.commit()
        return removed

    async def list_idea_interest(self, idea_id: int | None = None) -> list[dict]:
        sql, args = "SELECT * FROM event_idea_interest", ()
        if idea_id is not None:
            sql, args = sql + " WHERE idea_id = ?", (idea_id,)
        async with self._db.execute(sql + " ORDER BY created_at", args) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def idea_interest_counts(self) -> dict[int, int]:
        async with self._db.execute("SELECT idea_id, COUNT(*) FROM event_idea_interest "
                                    "WHERE level IS NULL OR level != 'maybe' GROUP BY idea_id") as cursor:
            return {int(r[0]): int(r[1]) for r in await cursor.fetchall()}

    async def save_idea_post(self, *, platform: str, target: str, chat_id: str, message_id: str | None,
                             poll_stanza: str | None, ideas: str) -> int:
        async with self._db.execute(
            "INSERT INTO event_idea_posts (platform, target, chat_id, message_id, poll_stanza, ideas, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (platform, target, str(chat_id), message_id, poll_stanza, ideas, datetime.now(timezone.utc).isoformat()),
        ) as cursor:
            post_id = cursor.lastrowid
        await self._db.commit()
        return int(post_id)

    async def get_idea_post(self, *, poll_stanza: str | None = None, chat_id=None, message_id=None) -> dict | None:
        if poll_stanza:
            sql, args = "SELECT * FROM event_idea_posts WHERE poll_stanza = ? ORDER BY id DESC LIMIT 1", (poll_stanza,)
        else:
            sql = "SELECT * FROM event_idea_posts WHERE chat_id = ? AND message_id = ? ORDER BY id DESC LIMIT 1"
            args = (str(chat_id), str(message_id))
        async with self._db.execute(sql, args) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_event_pins(self) -> dict[int, dict]:
        async with self._db.execute("SELECT * FROM event_pins") as cursor:
            return {int(r["event_id"]): dict(r) for r in await cursor.fetchall()}

    async def save_event_pin(self, event_id: int, *, chat_id: int, message_id: int, pinned: bool | None = None,
                             manual: str | None = "keep") -> None:
        """Record what is pinned. manual="keep" leaves the operator's choice as it is."""
        now = datetime.now(timezone.utc).isoformat()
        await self._db.execute(
            "INSERT INTO event_pins (event_id, chat_id, message_id, pinned, manual, updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(event_id) DO NOTHING",
            (event_id, chat_id, message_id, 1 if pinned else 0, None if manual == "keep" else manual, now))
        sets, args = ["chat_id = ?", "message_id = ?", "updated_at = ?"], [chat_id, message_id, now]
        if pinned is not None:
            sets.append("pinned = ?")
            args.append(1 if pinned else 0)
        if manual != "keep":
            sets.append("manual = ?")
            args.append(manual)
        await self._db.execute(f"UPDATE event_pins SET {', '.join(sets)} WHERE event_id = ?", (*args, event_id))
        await self._db.commit()

    async def get_test_group_events(self, test_chat_id: int) -> list[dict]:
        """Event posts in the test group, approved or posted directly (for pinning in test mode)."""
        async with self._db.execute(
            """SELECT e.id, e.title, e.event_date, e.event_time, e.message_id, e.tg_chat_id, e.topic_id
               FROM events e
               WHERE e.active = 1 AND e.message_id IS NOT NULL AND e.tg_chat_id = ?
                 AND NOT EXISTS (SELECT 1 FROM event_requests r WHERE r.event_id = e.id AND r.status != 'approved')
               ORDER BY e.event_date, e.event_time""",
            (test_chat_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def get_calendar_post(self, platform: str, chat_id: str) -> dict | None:
        async with self._db.execute(
            "SELECT * FROM calendar_posts WHERE platform = ? AND chat_id = ?", (platform, str(chat_id)),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def set_calendar_post(self, *, platform: str, chat_id: str, message_id: str, thread_id: int | None,
                                month: str, version: str, posted_at: str) -> None:
        await self._db.execute(
            """INSERT INTO calendar_posts (platform, chat_id, message_id, thread_id, month, version, posted_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(platform, chat_id) DO UPDATE SET message_id = excluded.message_id,
                   thread_id = excluded.thread_id, month = excluded.month, version = excluded.version,
                   posted_at = excluded.posted_at""",
            (platform, str(chat_id), str(message_id), thread_id, month, version, posted_at),
        )
        await self._db.commit()

    async def calendar_private_count(self, *, platform: str, user_ids: list[str], day: str) -> int:
        marks = ", ".join("?" for _ in user_ids)
        async with self._db.execute(
            f"SELECT COUNT(*) FROM calendar_private_sends WHERE platform = ? AND day = ? AND user_id IN ({marks})",
            (platform, day, *user_ids),
        ) as cursor:
            return int((await cursor.fetchone())[0])

    async def add_calendar_private_send(self, *, platform: str, user_id: str, day: str) -> None:
        await self._db.execute("INSERT INTO calendar_private_sends (platform, user_id, day) VALUES (?, ?, ?)",
                               (platform, str(user_id), day))
        await self._db.commit()

    async def get_event_request(self, *, token: str | None = None, request_id: int | None = None) -> dict | None:
        # WhatsApp can glue invisible direction marks onto a pasted link; only the
        # url-safe characters are part of the token.
        token = "".join(ch for ch in token if ch.isascii() and (ch.isalnum() or ch in "-_")) if token else token
        col, val = ("token", token) if token else ("id", request_id)
        async with self._db.execute(f"SELECT * FROM event_requests WHERE {col} = ?", (val,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_event_requests(self, *, platform: str | None = None, requester_id: str | None = None,
                                  status: str | None = None, since: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM event_requests WHERE 1 = 1", []
        for col, val in (("platform", platform), ("requester_id", requester_id), ("status", status)):
            if val is not None:
                sql += f" AND {col} = ?"
                args.append(val)
        if since:
            sql += " AND created_at >= ?"
            args.append(since)
        async with self._db.execute(sql + " ORDER BY id DESC", args) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def update_event_request(self, request_id: int, *, expect_status: str | None = None, **fields) -> bool:
        """Update a request; with expect_status, only if it is still in that status
        (so a double tap or two admins can't submit or publish it twice)."""
        sets = ", ".join(f"{k} = ?" for k in fields)
        sql, args = f"UPDATE event_requests SET {sets} WHERE id = ?", [*fields.values(), request_id]
        if expect_status is not None:
            sql += " AND status = ?"
            args.append(expect_status)
        async with self._db.execute(sql, args) as cursor:
            changed = cursor.rowcount
        await self._db.commit()
        return changed > 0

    async def add_trusted_creator(self, platform: str, user_id: str, name: str, added_at: str) -> None:
        await self._db.execute(
            "INSERT OR REPLACE INTO event_trusted_creators (platform, user_id, name, added_at) VALUES (?, ?, ?, ?)",
            (platform, str(user_id), name, added_at))
        await self._db.commit()

    async def remove_trusted_creator(self, platform: str, user_id: str) -> None:
        """Remove a person: every id stored under the same name goes with it."""
        await self._db.execute(
            """DELETE FROM event_trusted_creators WHERE platform = ? AND (user_id = ? OR (name != '' AND name IN
               (SELECT name FROM event_trusted_creators WHERE platform = ? AND user_id = ?)))""",
            (platform, str(user_id), platform, str(user_id)))
        await self._db.commit()

    async def list_trusted_creators(self) -> list[dict]:
        async with self._db.execute("SELECT * FROM event_trusted_creators ORDER BY added_at DESC") as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def is_trusted_creator(self, platform: str, user_id: str) -> bool:
        async with self._db.execute("SELECT 1 FROM event_trusted_creators WHERE platform = ? AND user_id = ?",
                                    (platform, str(user_id))) as cursor:
            return await cursor.fetchone() is not None

    async def get_event_voters(self, event_id: int) -> dict:
        """Resolve RSVP user_ids for an event to display_name + username.

        Returns {'yes': [{user_id, display_name, username}, ...], 'maybe': [...]}
        in the order user_ids appear in the stored JSON arrays.

        Array order is "most-recent-click-last" (update_event_rsvp removes and
        re-appends on every click), not chronological first-RSVP. Fine for the
        admin events panel; if chronological order is ever needed, introduce a
        per-vote log table like `poll_votes`.
        """
        import json
        event = await self.get_event(event_id)
        if not event:
            return {"yes": [], "maybe": []}

        yes_ids = json.loads(event["rsvp_yes"] or "[]")
        maybe_ids = json.loads(event["rsvp_maybe"] or "[]")
        all_ids = list({*yes_ids, *maybe_ids})

        members_by_id: dict = {}
        if all_ids:
            placeholders = ",".join("?" * len(all_ids))
            async with self._db.execute(
                f"SELECT user_id, username, display_name FROM members "
                f"WHERE user_id IN ({placeholders})",
                all_ids,
            ) as cursor:
                rows = await cursor.fetchall()
            for row in rows:
                members_by_id[row["user_id"]] = dict(row)

        def resolve(ids):
            out = []
            for uid in ids:
                m = members_by_id.get(uid)
                if m:
                    out.append({
                        "user_id": uid,
                        "display_name": m["display_name"] or f"User {uid}",
                        "username": m["username"],
                    })
                else:
                    out.append({
                        "user_id": uid,
                        "display_name": f"User {uid}",
                        "username": None,
                    })
            return out

        return {"yes": resolve(yes_ids), "maybe": resolve(maybe_ids)}

    async def delete_event(self, event_id: int):
        """Soft-delete an event."""
        await self._db.execute(
            "UPDATE events SET active = 0 WHERE id = ?", (event_id,)
        )
        await self._db.commit()

    async def update_event(self, event_id: int, **fields):
        """Update event fields."""
        if not fields:
            return
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [event_id]
        await self._db.execute(
            f"UPDATE events SET {set_clause} WHERE id = ?", values
        )
        await self._db.commit()

    # ── Trivia ───────────────────────────────────────────────

    async def add_trivia_score(self, user_id: int, correct: bool):
        """Update trivia score for a user."""
        # Ensure row exists
        await self._db.execute(
            """INSERT INTO trivia_scores (user_id, total_score, correct_answers, total_answers)
               VALUES (?, 0, 0, 0)
               ON CONFLICT(user_id) DO NOTHING""",
            (user_id,),
        )
        if correct:
            await self._db.execute(
                """UPDATE trivia_scores
                   SET total_score = total_score + 10, correct_answers = correct_answers + 1,
                       total_answers = total_answers + 1
                   WHERE user_id = ?""",
                (user_id,),
            )
        else:
            await self._db.execute(
                "UPDATE trivia_scores SET total_answers = total_answers + 1 WHERE user_id = ?",
                (user_id,),
            )
        await self._db.commit()

    async def get_trivia_leaderboard(self, limit: int = 10) -> list[dict]:
        """Get top trivia scorers."""
        async with self._db.execute(
            """SELECT t.user_id, m.display_name, t.total_score, t.correct_answers, t.total_answers
               FROM trivia_scores t JOIN members m ON t.user_id = m.user_id
               ORDER BY t.total_score DESC LIMIT ?""",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_trivia_score(self, user_id: int) -> dict:
        """Get trivia score for a user."""
        async with self._db.execute(
            "SELECT total_score, correct_answers, total_answers FROM trivia_scores WHERE user_id = ?",
            (user_id,),
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return {"score": row[0], "correct": row[1], "total": row[2]}
            return {"score": 0, "correct": 0, "total": 0}

    async def reset_trivia_scores(self):
        """Reset all trivia scores."""
        await self._db.execute("DELETE FROM trivia_scores")
        await self._db.commit()

    # ── Activity Log ─────────────────────────────────────────

    async def log_activity(self, action_type: str, description: str,
                           target_user_id: int | None = None, target_channel: str | None = None):
        """Log a bot action for the activity dashboard. Uses Israel time."""
        await self._db.execute(
            "INSERT INTO activity_log (action_type, description, target_user_id, target_channel, timestamp) VALUES (?, ?, ?, ?, ?)",
            (action_type, description, target_user_id, target_channel, _now_il()),
        )
        await self._db.commit()

    async def get_activity_log(self, limit: int = 100) -> list[dict]:
        """Get recent activity log entries."""
        async with self._db.execute(
            "SELECT * FROM activity_log ORDER BY timestamp DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_recent_activity_subjects(
        self, *, action_type: str, days: int, key: str = "fact_id"
    ) -> list[str]:
        """Return ids embedded in activity_log descriptions for a given
        action_type within the last ``days`` days.

        Handlers that want anti-repeat behavior log per-item identifiers in
        the description as ``<key>:<id>`` markers (e.g. ``fact_id:dybbuk_origin``);
        this method parses them out so ``pick_*`` functions can exclude
        recently-sent items. Phase A.1.1 wires this for facts; emoji and
        discussion handlers can reuse with their own ``key`` values.
        """
        if days <= 0:
            return []
        cutoff = (datetime.now(_IL_TZ) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            "SELECT description FROM activity_log WHERE action_type = ? AND timestamp >= ?",
            (action_type, cutoff),
        ) as cur:
            rows = await cur.fetchall()
        import re as _re
        # Gap 11 (2026-05-18): a marker value may be a single id
        # (`fact_id:abc`) OR a +-joined list (`categories:movies+gaming`,
        # `media_type:song+book`). Both forms come from
        # _subject_markers_for_log. Each token in the joined list is
        # returned as a separate string for the caller.
        pattern = _re.compile(rf"\b{_re.escape(key)}:([A-Za-z0-9_\-+]+)")
        ids: list[str] = []
        for row in rows:
            desc = str(row["description"] or "")
            m = pattern.search(desc)
            if m:
                for token in m.group(1).split("+"):
                    token = token.strip()
                    if token:
                        ids.append(token)
        return ids

    # ── Blocked Users ────────────────────────────────────────

    async def block_user(self, user_id: int, blocked_by: str = "", reason: str = ""):
        """Block a user. Silently ignores if already blocked."""
        await self._db.execute(
            "INSERT OR IGNORE INTO blocked_users (user_id, blocked_by, reason) VALUES (?, ?, ?)",
            (user_id, blocked_by, reason),
        )
        await self._db.commit()

    async def unblock_user(self, user_id: int):
        """Remove a user from the blocked list."""
        await self._db.execute(
            "DELETE FROM blocked_users WHERE user_id = ?", (user_id,)
        )
        await self._db.commit()

    async def is_blocked(self, user_id: int) -> bool:
        """Return True if the user is blocked."""
        async with self._db.execute(
            "SELECT 1 FROM blocked_users WHERE user_id = ?", (user_id,)
        ) as cursor:
            return await cursor.fetchone() is not None

    async def get_blocked_users(self) -> list[dict]:
        """Get all blocked users with display names where available."""
        async with self._db.execute(
            """SELECT b.*, m.display_name FROM blocked_users b
               LEFT JOIN members m ON b.user_id = m.user_id
               ORDER BY b.timestamp DESC""",
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ── Forum Topics ─────────────────────────────────────────

    async def upsert_forum_topic(self, topic_id: int, name: str):
        """Track a forum topic seen in messages. Uses Israel time."""
        now = _now_il()
        await self._db.execute(
            """INSERT INTO forum_topics (topic_id, name, last_seen_at)
               VALUES (?, ?, ?)
               ON CONFLICT(topic_id) DO UPDATE SET
               name = excluded.name, last_seen_at = ?""",
            (topic_id, name, now, now),
        )
        await self._db.commit()

    async def get_forum_topics(self) -> list[dict]:
        """Get all known forum topics."""
        async with self._db.execute(
            "SELECT topic_id, name, last_seen_at FROM forum_topics ORDER BY name"
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def upsert_verified_forum_topic(self, topic_id: int, verified_name: str, category_key: str, verification_source: str):
        """Store a human-verified topic mapping used for trusted sends."""
        now = _now_il()
        await self._db.execute(
            """INSERT INTO verified_forum_topics (topic_id, verified_name, category_key, verification_source, verified_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(category_key) DO UPDATE SET
                   topic_id = excluded.topic_id,
                   verified_name = excluded.verified_name,
                   verification_source = excluded.verification_source,
                   verified_at = excluded.verified_at""",
            (topic_id, verified_name, category_key, verification_source, now),
        )
        await self._db.commit()

    async def get_verified_forum_topics(self) -> list[dict]:
        """Get trusted topic mappings joined with latest observed activity."""
        async with self._db.execute(
            """SELECT v.topic_id, v.verified_name, v.category_key, v.verification_source, v.verified_at,
                      f.name AS observed_name, f.last_seen_at
               FROM verified_forum_topics v
               LEFT JOIN forum_topics f ON f.topic_id = v.topic_id
               ORDER BY v.category_key"""
        ) as cursor:
            return [dict(row) for row in await cursor.fetchall()]

    async def get_verified_forum_topic_by_id(self, topic_id: int) -> dict | None:
        """Return the trusted mapping for a topic_id, if one exists."""
        async with self._db.execute(
            """SELECT topic_id, verified_name, category_key, verification_source, verified_at
               FROM verified_forum_topics WHERE topic_id = ?""",
            (int(topic_id),),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_verified_topic_id(self, category_key: str) -> int | None:
        """Return the trusted topic_id for a category, or None if unverified."""
        async with self._db.execute(
            "SELECT topic_id FROM verified_forum_topics WHERE category_key = ?",
            (category_key,),
        ) as cursor:
            row = await cursor.fetchone()
            return int(row[0]) if row and row[0] is not None else None

    async def is_verified_topic_id(self, topic_id: int) -> bool:
        """Return True iff topic_id has a row in verified_forum_topics."""
        async with self._db.execute(
            "SELECT 1 FROM verified_forum_topics WHERE topic_id = ? LIMIT 1",
            (int(topic_id),),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def delete_topic(self, topic_id: int) -> None:
        """Remove a topic from both verified_forum_topics and forum_topics.

        Called when a live send to the thread fails with "message thread not
        found" (the admin deleted the topic in Telegram) so the picker and
        routing tables stop offering a dead target. Also used by the cleanup
        script to enforce the "only verified topics exist" invariant.
        """
        tid = int(topic_id)
        await self._db.execute("DELETE FROM verified_forum_topics WHERE topic_id = ?", (tid,))
        await self._db.execute("DELETE FROM forum_topics WHERE topic_id = ?", (tid,))
        await self._db.commit()

    async def get_handler_routing(self, handler: str) -> dict | None:
        """Return the routing row for a handler, or None if absent."""
        async with self._db.execute(
            "SELECT handler, play_topic_id, teaser_topic_ids, updated_at FROM bot_message_routing WHERE handler = ?",
            (handler,),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            try:
                teaser_ids = json.loads(row["teaser_topic_ids"] or "[]")
            except Exception:
                teaser_ids = []
            return {
                "handler": row["handler"],
                "play_topic_id": int(row["play_topic_id"]) if row["play_topic_id"] is not None else None,
                "teaser_topic_ids": [int(x) for x in teaser_ids if isinstance(x, (int, str))],
                "updated_at": row["updated_at"],
            }

    async def list_handler_routings(self) -> list[dict]:
        """Return all handler routing rows."""
        async with self._db.execute(
            "SELECT handler, play_topic_id, teaser_topic_ids, updated_at FROM bot_message_routing ORDER BY handler"
        ) as cursor:
            rows = await cursor.fetchall()
        out = []
        for row in rows:
            try:
                teaser_ids = json.loads(row["teaser_topic_ids"] or "[]")
            except Exception:
                teaser_ids = []
            out.append({
                "handler": row["handler"],
                "play_topic_id": int(row["play_topic_id"]) if row["play_topic_id"] is not None else None,
                "teaser_topic_ids": [int(x) for x in teaser_ids if isinstance(x, (int, str))],
                "updated_at": row["updated_at"],
            })
        return out

    async def set_handler_routing(self, handler: str, play_topic_id: int | None, teaser_topic_ids: list[int] | None = None) -> None:
        """Upsert a handler routing row."""
        teaser_json = json.dumps([int(x) for x in (teaser_topic_ids or [])])
        await self._db.execute(
            """INSERT INTO bot_message_routing (handler, play_topic_id, teaser_topic_ids, updated_at)
               VALUES (?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(handler) DO UPDATE SET
                   play_topic_id = excluded.play_topic_id,
                   teaser_topic_ids = excluded.teaser_topic_ids,
                   updated_at = CURRENT_TIMESTAMP""",
            (handler, play_topic_id, teaser_json),
        )
        await self._db.commit()

    async def remove_verified_forum_topic(self, category_key: str):
        """Remove a trusted topic mapping."""
        await self._db.execute("DELETE FROM verified_forum_topics WHERE category_key = ?", (category_key,))
        await self._db.commit()

    # ── Scheduled Messages (Content Calendar) ────────────────

    async def get_scheduled_messages(
        self, date_from: str, date_to: str, include_cancelled: bool = False
    ) -> list[dict]:
        """Get scheduled messages for a date range.

        By default cancelled rows are excluded — delete_scheduled_message marks
        status='cancelled' and the calendar/public views must not show them as
        still-pending content. The planner passes include_cancelled=True so it
        can treat cancelled rows as "skip markers" and suppress the pool fallback
        for those slots.
        """
        if include_cancelled:
            sql = """SELECT * FROM scheduled_messages
                     WHERE scheduled_date >= ? AND scheduled_date <= ?
                     ORDER BY scheduled_date, scheduled_time"""
        else:
            sql = """SELECT * FROM scheduled_messages
                     WHERE scheduled_date >= ? AND scheduled_date <= ?
                       AND status != 'cancelled'
                     ORDER BY scheduled_date, scheduled_time"""
        async with self._db.execute(sql, (date_from, date_to)) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_due_messages(self, current_date: str, current_time: str) -> list[dict]:
        """Get messages that are due to be sent now.

        Includes earlier dates so a scheduler outage across midnight does not
        leave stale rows permanently scheduled. The dispatcher decides whether
        to send or stale-drop based on the actual scheduled timestamp.
        """
        async with self._db.execute(
            """SELECT * FROM scheduled_messages
               WHERE status = 'scheduled'
                 AND (
                   scheduled_date < ?
                   OR (scheduled_date = ? AND scheduled_time <= ?)
                 )
               ORDER BY scheduled_date, scheduled_time""",
            (current_date, current_date, current_time),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def list_scheduled_by_type(self, message_type: str) -> list[dict]:
        async with self._db.execute(
            "SELECT * FROM scheduled_messages WHERE message_type = ? ORDER BY scheduled_date, scheduled_time",
            (message_type,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def get_scheduled_message(self, msg_id: int) -> dict | None:
        """Return the current scheduled_messages row by id."""
        async with self._db.execute(
            "SELECT * FROM scheduled_messages WHERE id = ?",
            (msg_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_upcoming_scheduled_games(
        self, current_date: str, current_time: str, limit: int = 5
    ) -> list[dict]:
        """Get the next few sign-up-able game warm-ups for the DM menu.

        The sign-up surface for trivia AND Emoji Night is the
        `trivia_warmup_rsvp` row (both game types use that message_type per
        CLAUDE.md — the executable trivia_round/emoji_puzzle rows are not RSVP
        targets). Includes already-`sent` warm-ups so a user who opens the menu
        after the warm-up fired can still RSVP (the trivint_ button keys on the
        warm-up row id); `scheduled` warm-ups whose RSVP hasn't opened render
        info-only. Caller passes the current IL date/time (mirrors
        get_due_messages).
        """
        async with self._db.execute(
            """SELECT * FROM scheduled_messages
               WHERE status IN ('scheduled', 'sent')
                 AND message_type = 'trivia_warmup_rsvp'
                 AND (scheduled_date > ?
                      OR (scheduled_date = ? AND scheduled_time >= ?))
               ORDER BY scheduled_date, scheduled_time
               LIMIT ?""",
            (current_date, current_date, current_time, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ── Activity Preferences (DM menu opt-in) ────────────────

    async def get_activity_preference(self, user_id: int, activity_type: str) -> bool:
        """Whether a user opted into DM heads-ups for an activity type.

        Default policy is opt-in required: absence of a row means False.
        """
        async with self._db.execute(
            "SELECT opted_in FROM user_activity_preferences WHERE user_id=? AND activity_type=?",
            (user_id, activity_type),
        ) as cursor:
            row = await cursor.fetchone()
        return bool(row and row["opted_in"])

    async def set_activity_preference(
        self, user_id: int, activity_type: str, opted_in: bool
    ):
        """Set (upsert) a user's opt-in state for an activity type."""
        await self._db.execute(
            """INSERT INTO user_activity_preferences (user_id, activity_type, opted_in, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(user_id, activity_type) DO UPDATE SET
                   opted_in = excluded.opted_in,
                   updated_at = excluded.updated_at""",
            (user_id, activity_type, 1 if opted_in else 0, _now_il()),
        )
        await self._db.commit()

    async def get_user_preferences(self, user_id: int) -> dict[str, bool]:
        """All stored opt-in states for a user, keyed by activity_type."""
        async with self._db.execute(
            "SELECT activity_type, opted_in FROM user_activity_preferences WHERE user_id=?",
            (user_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {r["activity_type"]: bool(r["opted_in"]) for r in rows}

    async def list_opted_in_users(self, activity_type: str) -> list[int]:
        """User ids who opted into DM heads-ups for an activity type."""
        async with self._db.execute(
            "SELECT user_id FROM user_activity_preferences WHERE activity_type=? AND opted_in=1",
            (activity_type,),
        ) as cursor:
            rows = await cursor.fetchall()
        return [int(r["user_id"]) for r in rows]

    async def was_notified(self, scheduled_msg_id: int, user_id: int) -> bool:
        """Whether we already DMed this user about this scheduled item."""
        async with self._db.execute(
            "SELECT 1 FROM activity_notification_log WHERE scheduled_msg_id=? AND user_id=?",
            (scheduled_msg_id, user_id),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def mark_notified(self, scheduled_msg_id: int, user_id: int):
        """Record that we DMed this user about this scheduled item (idempotent)."""
        await self._db.execute(
            "INSERT OR IGNORE INTO activity_notification_log (scheduled_msg_id, user_id) VALUES (?, ?)",
            (scheduled_msg_id, user_id),
        )
        await self._db.commit()

    # ── Personal pre-game reminders ──────────────────────────

    async def get_upcoming_games(self, current_date: str) -> list[dict]:
        """Not-yet-fired game rows (the authoritative kickoff source).

        The game's own scheduled_date+scheduled_time is what calendar_checker
        actually fires on, so the reminder anchors here — not on the warm-up's
        poll_options.game_time, which is a copy that can drift (observed:
        a marker encoding 21:00 while the game row fires at 20:00).
        """
        async with self._db.execute(
            """SELECT * FROM scheduled_messages
               WHERE message_type IN ('trivia_round', 'emoji_puzzle')
                 AND status = 'scheduled'
                 AND scheduled_date >= ?
               ORDER BY scheduled_date, scheduled_time""",
            (current_date,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_active_warmups(self, current_date: str) -> list[dict]:
        """Warm-up rows for today+future games, for the reminder checker.

        Unlike get_upcoming_scheduled_games (which filters on the warm-up's post
        time), this returns rows by date only — the actual kickoff lives in
        poll_options.game_time and is compared in Python. So a warm-up posted
        earlier today for an evening game is still found.

        Looks back one day: a warm-up posted just before midnight for a game that
        kicks off just after midnight is dated "yesterday", but its kickoff is
        still in the future. Filtering on `>= today` dropped it from the DM menu
        between ~00:00 and kickoff (2026-05-24). The Python kickoff filter in the
        caller then removes any warm-up whose game has genuinely passed.
        """
        async with self._db.execute(
            """SELECT * FROM scheduled_messages
               WHERE message_type = 'trivia_warmup_rsvp'
                 AND status IN ('scheduled', 'sent')
                 AND scheduled_date >= date(?, '-1 day')
               ORDER BY scheduled_date""",
            (current_date,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_reminder_leads(self, user_id: int) -> set[int]:
        """The user's selected pre-game reminder lead times (minutes).

        Multi-select: empty set = no reminders. 0 = remind at kickoff.
        """
        async with self._db.execute(
            "SELECT lead_minutes FROM user_reminder_leads WHERE user_id=?",
            (user_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {int(r["lead_minutes"]) for r in rows}

    async def toggle_reminder_lead(self, user_id: int, lead_minutes: int) -> bool:
        """Add or remove one lead time for a user. Returns the new state
        (True = now selected, False = now removed)."""
        async with self._db.execute(
            "SELECT 1 FROM user_reminder_leads WHERE user_id=? AND lead_minutes=?",
            (user_id, lead_minutes),
        ) as cursor:
            exists = await cursor.fetchone() is not None
        if exists:
            await self._db.execute(
                "DELETE FROM user_reminder_leads WHERE user_id=? AND lead_minutes=?",
                (user_id, lead_minutes),
            )
            await self._db.commit()
            return False
        await self._db.execute(
            "INSERT OR IGNORE INTO user_reminder_leads (user_id, lead_minutes, updated_at) VALUES (?, ?, ?)",
            (user_id, lead_minutes, _now_il()),
        )
        await self._db.commit()
        return True

    async def clear_reminder_leads(self, user_id: int):
        """Remove all reminder lead times for a user (turns reminders off)."""
        await self._db.execute(
            "DELETE FROM user_reminder_leads WHERE user_id=?", (user_id,)
        )
        await self._db.commit()

    async def was_game_reminded(self, warmup_msg_id: int, user_id: int, lead_minutes: int) -> bool:
        """Whether we already sent this user the reminder for this game at this lead."""
        async with self._db.execute(
            "SELECT 1 FROM game_reminder_sent WHERE warmup_msg_id=? AND user_id=? AND lead_minutes=?",
            (warmup_msg_id, user_id, lead_minutes),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def mark_game_reminded(self, warmup_msg_id: int, user_id: int, lead_minutes: int):
        """Record that we sent the reminder for this game at this lead (idempotent)."""
        await self._db.execute(
            "INSERT OR IGNORE INTO game_reminder_sent (warmup_msg_id, user_id, lead_minutes) VALUES (?, ?, ?)",
            (warmup_msg_id, user_id, lead_minutes),
        )
        await self._db.commit()

    async def create_scheduled_message(self, text: str, message_type: str,
                                        channel_topic_id: int | None,
                                        target_group: str,
                                        scheduled_date: str, scheduled_time: str,
                                        recurrence: str | None = None,
                                        recurrence_days: str | None = None,
                                        auto_pin: bool = False,
                                        created_by: str = "dashboard",
                                        cover_path: str | None = None,
                                        poll_options: str | None = None,
                                        poll_duration: int | None = None,
                                        status: str = "scheduled") -> int:
        """Create a new scheduled message. Returns ID.

        status defaults to 'scheduled' (sends at scheduled_time). Pass 'draft'
        to hold for admin review — get_due_messages filters status='scheduled'
        so drafts never auto-send.
        """
        async with self._db.execute(
            """INSERT INTO scheduled_messages
               (text, message_type, channel_topic_id, target_group,
                scheduled_date, scheduled_time, recurrence, recurrence_days,
                auto_pin, created_by, cover_path, poll_options, poll_duration, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (text, message_type, channel_topic_id, target_group,
             scheduled_date, scheduled_time, recurrence, recurrence_days,
             auto_pin, created_by, cover_path, poll_options, poll_duration, status),
        ) as cursor:
            msg_id = cursor.lastrowid
        await self._db.commit()
        return msg_id

    async def update_scheduled_message(self, msg_id: int, **fields):
        """Update a scheduled message."""
        if not fields:
            return
        set_clause = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [msg_id]
        await self._db.execute(
            f"UPDATE scheduled_messages SET {set_clause} WHERE id = ?", values
        )
        await self._db.commit()

    async def begin_agent_api_action(self, idempotency_key: str, request_hash: str) -> tuple[str, str | None]:
        """Claim a machine API mutation; pending outcomes are never replayed."""
        cursor = await self._db.execute(
            "INSERT OR IGNORE INTO agent_api_actions (idempotency_key, request_hash, status) VALUES (?, ?, 'pending')",
            (idempotency_key, request_hash),
        )
        await self._db.commit()
        if cursor.rowcount == 1:
            return "new", None
        async with self._db.execute(
            "SELECT request_hash, status, response_json FROM agent_api_actions WHERE idempotency_key = ?",
            (idempotency_key,),
        ) as cur:
            row = await cur.fetchone()
        if not row or row["request_hash"] != request_hash:
            return "conflict", None
        if row["status"] == "complete":
            return "complete", row["response_json"]
        return "pending", None

    async def complete_agent_api_action(self, idempotency_key: str, request_hash: str, response_json: str) -> bool:
        """Persist the response for safe replay after a client timeout."""
        cursor = await self._db.execute(
            """UPDATE agent_api_actions
               SET status = 'complete', response_json = ?, completed_at = CURRENT_TIMESTAMP
               WHERE idempotency_key = ? AND request_hash = ? AND status = 'pending'""",
            (response_json, idempotency_key, request_hash),
        )
        await self._db.commit()
        return cursor.rowcount == 1

    async def quarantine_conversation_message(self, msg_id: int, expected: dict) -> str:
        """Hold one reviewed queue snapshot without overwriting edits or dispatch claims.

        Pass the original full row from get_scheduled_message. Only the status
        and cleanup marker change; the row remains available for review/restore.
        Repeating that original snapshot is idempotent while the held row is intact.
        """
        fields = (
            "text", "message_type", "channel_topic_id", "target_group",
            "scheduled_date", "scheduled_time", "recurrence", "recurrence_days",
            "created_by", "auto_pin", "draft_options", "cover_path",
            "poll_options", "poll_duration", "sent_at", "sent_message_id",
        )
        required = (*fields, "status", "error_message")
        if not isinstance(expected, dict) or any(key not in expected for key in required):
            return "conflict"
        if (
            expected.get("id", msg_id) != msg_id
            or expected["status"] != "scheduled"
            or expected["message_type"] not in ("morning", "evening", "discussion")
            or any(expected[key] not in (None, "") for key in (
                "poll_options", "recurrence", "recurrence_days", "sent_at", "sent_message_id",
            ))
            or str(expected["error_message"] or "").startswith("dispatch_claim:")
        ):
            return "conflict"
        matches = " AND ".join(f"{key} IS ?" for key in fields)
        values = [expected[key] for key in fields]
        cursor = await self._db.execute(
            f"""UPDATE scheduled_messages
                SET status = 'draft', error_message = 'conversation_cleanup'
                WHERE id = ? AND status = 'scheduled' AND error_message IS ?
                  AND {matches}""",
            [msg_id, expected["error_message"], *values],
        )
        await self._db.commit()
        if cursor.rowcount == 1:
            return "changed"
        async with self._db.execute(
            f"""SELECT id FROM scheduled_messages
                WHERE id = ? AND status = 'draft' AND error_message = 'conversation_cleanup'
                  AND {matches}""",
            [msg_id, *values],
        ) as cursor:
            return "already_quarantined" if await cursor.fetchone() else "conflict"

    async def claim_conversation_message_snapshot(self, msg_id: int, expected: dict) -> bool:
        """Claim the exact reviewed row, including legitimate operator drafts.

        A quarantine or edit between review and claim must prevent dispatch.
        Unlike scheduler stale-claim recovery, this manual path never steals a claim.
        """
        fields = (
            "text", "message_type", "channel_topic_id", "target_group",
            "scheduled_date", "scheduled_time", "recurrence", "recurrence_days",
            "created_by", "auto_pin", "draft_options", "cover_path",
            "poll_options", "poll_duration", "sent_at", "sent_message_id",
            "status", "error_message",
        )
        if not isinstance(expected, dict) or any(key not in expected for key in fields):
            return False
        if (
            expected.get("id", msg_id) != msg_id
            or expected["status"] not in ("scheduled", "draft")
            or expected["message_type"] not in ("morning", "evening", "discussion")
            or expected["sent_at"] or expected["sent_message_id"]
            or expected["error_message"] == "conversation_cleanup"
            or str(expected["error_message"] or "").startswith("dispatch_claim:")
        ):
            return False
        matches = " AND ".join(f"{key} IS ?" for key in fields)
        cursor = await self._db.execute(
            f"UPDATE scheduled_messages SET error_message = ? WHERE id = ? AND {matches}",
            [f"dispatch_claim:{_now_il()}", msg_id, *(expected[key] for key in fields)],
        )
        await self._db.commit()
        return cursor.rowcount == 1

    async def claim_scheduled_message(self, msg_id: int, *, stale_after_minutes: int = 15) -> bool:
        """Atomically claim a scheduled row for one dispatcher tick.

        The row stays ``scheduled`` until the actual send succeeds/fails, but a
        short-lived marker prevents overlapping scheduler ticks from both
        sending the same row after they have already read it as due.
        """
        cutoff = (
            datetime.now(_IL_TZ) - timedelta(minutes=max(1, int(stale_after_minutes)))
        ).strftime("%Y-%m-%d %H:%M:%S")
        marker = f"dispatch_claim:{_now_il()}"
        cursor = await self._db.execute(
            """UPDATE scheduled_messages
               SET error_message = ?
               WHERE id = ?
                 AND status = 'scheduled'
                 AND (
                   error_message IS NULL
                   OR error_message NOT LIKE 'dispatch_claim:%'
                   OR error_message < ?
                 )""",
            (marker, msg_id, f"dispatch_claim:{cutoff}"),
        )
        await self._db.commit()
        return cursor.rowcount == 1

    async def release_scheduled_message_claim(self, msg_id: int) -> None:
        """Release a transient dispatcher claim when a row is deliberately deferred."""
        await self._db.execute(
            """UPDATE scheduled_messages
               SET error_message = NULL
               WHERE id = ?
                 AND status IN ('scheduled', 'draft')
                 AND error_message LIKE 'dispatch_claim:%'""",
            (msg_id,),
        )
        await self._db.commit()

    async def mark_message_sent(self, msg_id: int, sent_message_id: int):
        """Mark a scheduled message as sent."""
        await self._db.execute(
            "UPDATE scheduled_messages SET status = 'sent', sent_at = ?, sent_message_id = ?, error_message = NULL WHERE id = ?",
            (_now_il(), sent_message_id, msg_id),
        )
        await self._db.commit()

    async def get_warmup_announcements_due_for_cleanup(self, *, older_than_minutes: int) -> list[dict]:
        """Sent public game sign-up announcements old enough to delete.

        Game warm-ups carry the actual kickoff in ``poll_options.game_time``.
        Cleanup must be anchored to that kickoff, not ``sent_at``: Emoji Night can
        post its RSVP prompt 90 minutes early, and deleting it after 20 minutes
        removes the only public signup button before the game starts.

        Rows without a parseable game time keep the legacy sent-at cleanup.
        The scheduled row stays as history; cleanup state is stored in
        error_message so a failed/finished cleanup is not retried forever.
        """
        cleanup_minutes = max(0, int(older_than_minutes))
        now = datetime.now(_IL_TZ)
        sent_cutoff = (now - timedelta(minutes=cleanup_minutes)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            """SELECT * FROM scheduled_messages
               WHERE message_type = 'trivia_warmup_rsvp'
                 AND status = 'sent'
                 AND sent_message_id IS NOT NULL
                 AND sent_at IS NOT NULL
                 AND (error_message IS NULL OR error_message NOT LIKE 'warmup_cleanup:%')
               ORDER BY sent_at ASC""",
        ) as cursor:
            rows = await cursor.fetchall()
        due: list[dict] = []
        for row in rows:
            item = dict(row)
            game_time = ""
            try:
                payload = json.loads(item.get("poll_options") or "{}")
                game_time = str(payload.get("game_time") or "").strip()
            except (json.JSONDecodeError, TypeError):
                game_time = ""

            if game_time:
                try:
                    game_at = datetime.fromisoformat(
                        f"{item.get('scheduled_date')} {game_time[:5]}"
                    ).replace(tzinfo=_IL_TZ)
                except (TypeError, ValueError):
                    game_at = None
                if game_at is not None:
                    if now >= game_at + timedelta(minutes=cleanup_minutes):
                        due.append(item)
                    continue

            if str(item.get("sent_at") or "") <= sent_cutoff:
                due.append(item)
        return due

    async def mark_warmup_cleanup_result(self, msg_id: int, result: str):
        """Record public warm-up cleanup result without changing sent history."""
        await self._db.execute(
            "UPDATE scheduled_messages SET error_message = ? WHERE id = ?",
            (f"warmup_cleanup:{result}", msg_id),
        )
        await self._db.commit()

    async def mark_message_failed(self, msg_id: int, error: str):
        """Mark a scheduled message as failed."""
        await self._db.execute(
            "UPDATE scheduled_messages SET status = 'failed', error_message = ? WHERE id = ?",
            (error, msg_id),
        )
        await self._db.commit()

    async def mark_message_skipped(self, msg_id: int, reason: str):
        """Mark a scheduled message as intentionally skipped, not failed."""
        await self._db.execute(
            "UPDATE scheduled_messages SET status = 'skipped', error_message = ? WHERE id = ?",
            (reason, msg_id),
        )
        await self._db.commit()

    async def get_draft_messages(self) -> list[dict]:
        """Get all draft messages awaiting approval."""
        async with self._db.execute(
            "SELECT * FROM scheduled_messages WHERE status = 'draft' ORDER BY created_at DESC"
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_used_discussion_texts(self, *, window_days: int | None = None) -> list[str]:
        """Return distinct discussion texts, most-recent-first.

        Used by the materializer to dedupe pool picks: once a question has
        been proposed in any form (preview that became a row, manual save,
        AI-fill), it is considered used and won't be re-picked.

        T-169: changed from `set[str]` to ordered `list[str]` (most-recent
        first) and added an optional `window_days` bound so callers can feed
        the LLM a deterministic, complete "do not repeat" list instead of a
        non-deterministic set slice.
        """
        if window_days is not None and window_days > 0:
            from datetime import date as _date, timedelta as _td
            cutoff = (_date.today() - _td(days=int(window_days))).isoformat()
            query = (
                "SELECT text, MAX(COALESCE(created_at, scheduled_date)) AS last_at "
                "FROM scheduled_messages "
                "WHERE message_type = 'discussion' AND text != '' AND text IS NOT NULL "
                "AND COALESCE(scheduled_date, '') >= ? "
                "GROUP BY text ORDER BY last_at DESC"
            )
            params: tuple = (cutoff,)
        else:
            query = (
                "SELECT text, MAX(COALESCE(created_at, scheduled_date)) AS last_at "
                "FROM scheduled_messages "
                "WHERE message_type = 'discussion' AND text != '' AND text IS NOT NULL "
                "GROUP BY text ORDER BY last_at DESC"
            )
            params = ()
        async with self._db.execute(query, params) as cursor:
            rows = await cursor.fetchall()
        seen: set[str] = set()
        ordered: list[str] = []
        for r in rows:
            text = r[0]
            if text and text not in seen:
                seen.add(text)
                ordered.append(text)
        return ordered

    async def delete_scheduled_message(self, msg_id: int):
        """Cancel a scheduled message."""
        await self._db.execute(
            "UPDATE scheduled_messages SET status = 'cancelled' WHERE id = ?", (msg_id,)
        )
        await self._db.commit()

    async def warmup_announcement_exists(self, warmup_marker: str) -> bool:
        """True if any `trivia_warmup_rsvp` row (in ANY status) carries this
        marker — i.e. a warm-up announcement was scheduled for this game.

        Used by the orphan-game guard: a game row with a `warmup_marker` but no
        matching announcement row was put on the calendar without its warm-up
        pair and should not solo-launch. Matched in Python (not json_extract)
        so it works on any SQLite build — mirrors `_enforce_warmup_rsvp_gate`.
        """
        marker = str(warmup_marker or "").strip()
        if not marker:
            return False
        async with self._db.execute(
            "SELECT poll_options FROM scheduled_messages WHERE message_type = 'trivia_warmup_rsvp'"
        ) as cur:
            rows = await cur.fetchall()
        for r in rows:
            try:
                payload = json.loads(r["poll_options"] or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            if str(payload.get("warmup_marker") or "") == marker:
                return True
        return False

    async def get_warmup_announcement_for_marker(self, warmup_marker: str) -> dict | None:
        """Find the active warm-up row that owns a game marker.

        Daily digest buttons are keyed to executable game rows
        (``trivia_round`` / ``emoji_puzzle``), while the RSVP table is keyed to
        the paired ``trivia_warmup_rsvp`` row. Include both scheduled and sent
        warm-ups so morning digest clicks can count before the public warm-up
        posts.
        """
        marker = str(warmup_marker or "").strip()
        if not marker:
            return None
        async with self._db.execute(
            """SELECT * FROM scheduled_messages
               WHERE message_type = 'trivia_warmup_rsvp'
                 AND status IN ('scheduled', 'sent')
               ORDER BY CASE status WHEN 'sent' THEN 0 ELSE 1 END, id ASC"""
        ) as cur:
            rows = await cur.fetchall()
        for r in rows:
            try:
                payload = json.loads(r["poll_options"] or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            if str(payload.get("warmup_marker") or "") == marker:
                return dict(r)
        return None

    async def last_topic_send_dt(self, channel_topic_id, target_group: str = "main"):
        """Most recent `sent_at` (as a datetime) of a sent row in this topic, or
        None. Used by the same-topic spacing guard to space out back-to-back
        posts. Returns a tz-aware IL datetime so callers can diff against now.
        """
        if channel_topic_id is None:
            return None
        async with self._db.execute(
            """SELECT sent_at FROM scheduled_messages
               WHERE channel_topic_id = ? AND target_group = ? AND status = 'sent'
                 AND sent_at IS NOT NULL
               ORDER BY sent_at DESC LIMIT 1""",
            (channel_topic_id, target_group),
        ) as cur:
            row = await cur.fetchone()
        if not row or not row["sent_at"]:
            return None
        try:
            return datetime.strptime(row["sent_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_IL_TZ)
        except (ValueError, TypeError):
            return None

    async def cancel_future_auto_scheduled_messages(self, from_date: str) -> int:
        """Cancel all future auto-materialized rows from a given date onward.

        Used by the materializer on config reload. Leaves user-committed rows
        (created_by != 'auto') untouched. Returns number of rows cancelled.
        """
        async with self._db.execute(
            """UPDATE scheduled_messages
               SET status = 'cancelled'
               WHERE created_by = 'auto'
                 AND status = 'scheduled'
                 AND scheduled_date >= ?""",
            (from_date,),
        ) as cursor:
            count = cursor.rowcount
        await self._db.commit()
        return count

    # ── Free Games (RSS freebie feed) ────────────────────────

    async def is_game_posted(self, guid: str) -> bool:
        """Return True if a free-game GUID has already been posted."""
        async with self._db.execute(
            "SELECT 1 FROM free_games_posted WHERE guid = ?", (guid,)
        ) as cursor:
            return await cursor.fetchone() is not None

    async def mark_game_posted(self, guid: str, title: str, store: str | None,
                                link: str | None, message_id: int | None = None):
        """Record that a free game was posted (for dedup)."""
        await self._db.execute(
            """INSERT OR IGNORE INTO free_games_posted
               (guid, title, store, link, message_id, posted_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (guid, title, store, link, message_id, _now_il()),
        )
        await self._db.commit()

    async def recent_free_games(self, limit: int = 20) -> list[dict]:
        """Recent free-game posts for the dashboard."""
        async with self._db.execute(
            """SELECT id, guid, title, store, link, posted_at, message_id
               FROM free_games_posted
               ORDER BY posted_at DESC LIMIT ?""",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def unpost_free_game(self, guid: str) -> int:
        """Delete a free-game posted record so it can be re-posted."""
        async with self._db.execute(
            "DELETE FROM free_games_posted WHERE guid = ?", (guid,)
        ) as cursor:
            count = cursor.rowcount
        await self._db.commit()
        return count

    # ── Topic Observations (off-topic routing, Phase 0: observe only) ────

    async def log_topic_observation(
        self,
        user_id: int,
        from_topic_id: int | None,
        message_id: int | None,
        keyword_hits: str,
        fit_label: str,
        suggested_topic_id: int | None,
    ):
        """Record an observation of a message's topic fit. Phase 0: no user action."""
        await self._db.execute(
            """INSERT INTO topic_observations
               (user_id, from_topic_id, message_id, keyword_hits, fit_label, suggested_topic_id, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, from_topic_id, message_id, keyword_hits, fit_label, suggested_topic_id, _now_il()),
        )
        await self._db.commit()

    async def get_topic_observations(self, days: int = 14, limit: int = 500) -> list[dict]:
        """Get recent topic observations for the moderation dashboard."""
        since = (datetime.now(_IL_TZ) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            """SELECT * FROM topic_observations
               WHERE timestamp >= ?
               ORDER BY timestamp DESC LIMIT ?""",
            (since, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_topic_observation_counts(self, days: int = 14) -> list[dict]:
        """Per-topic counts of on/off/unknown/no_rule observations in the window."""
        since = (datetime.now(_IL_TZ) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            """SELECT from_topic_id, fit_label, COUNT(*) AS n
               FROM topic_observations
               WHERE timestamp >= ?
               GROUP BY from_topic_id, fit_label
               ORDER BY from_topic_id""",
            (since,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    # ── Emoji Puzzles (weekly movie/show emoji riddle) ───────

    async def create_emoji_puzzle(
        self,
        emoji_prompt: str,
        answer_he: str,
        answer_en: str,
        aliases: str = "[]",
        difficulty: int = 2,
        media_type: str = "general",
    ) -> int:
        """Insert a new puzzle into the pool. `aliases` is a JSON-encoded list of strings.

        BUG-1 chokepoint: media_type is canonicalized at the lowest write
        layer so every caller (dashboard endpoints, bulk import, AI seed,
        future paths) writes canonical values without needing to know.
        """
        from ..utils.game_categories import canonical_emoji_media_type
        media_type = canonical_emoji_media_type(media_type)
        async with self._db.execute(
            """INSERT INTO emoji_puzzles
               (emoji_prompt, answer_he, answer_en, aliases, difficulty, media_type, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (emoji_prompt, answer_he, answer_en, aliases, difficulty, media_type, _now_il()),
        ) as cursor:
            puzzle_id = cursor.lastrowid
        await self._db.commit()
        return puzzle_id

    async def list_emoji_puzzles(self, enabled_only: bool = False) -> list[dict]:
        """Return all puzzles in the pool, ordered by least-used first."""
        sql = "SELECT * FROM emoji_puzzles"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY times_used ASC, id ASC"
        async with self._db.execute(sql) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_emoji_puzzle(self, puzzle_id: int) -> dict | None:
        """Return a single puzzle by id."""
        async with self._db.execute(
            "SELECT * FROM emoji_puzzles WHERE id = ?", (puzzle_id,)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def update_emoji_puzzle(self, puzzle_id: int, **fields) -> bool:
        """Update puzzle fields. Only known columns are applied.

        BUG-1 chokepoint: media_type is canonicalized at the lowest write
        layer (same as create_emoji_puzzle).
        """
        allowed = {
            "emoji_prompt", "answer_he", "answer_en", "aliases",
            "difficulty", "media_type", "enabled",
        }
        sets = {k: v for k, v in fields.items() if k in allowed}
        if not sets:
            return False
        if "media_type" in sets:
            from ..utils.game_categories import canonical_emoji_media_type
            sets["media_type"] = canonical_emoji_media_type(sets["media_type"])
        cols = ", ".join(f"{k} = ?" for k in sets)
        params = list(sets.values()) + [puzzle_id]
        async with self._db.execute(
            f"UPDATE emoji_puzzles SET {cols} WHERE id = ?", params,
        ) as cursor:
            changed = cursor.rowcount > 0
        await self._db.commit()
        return changed

    async def delete_emoji_puzzle(self, puzzle_id: int) -> bool:
        """Remove a puzzle from the pool. Historical rounds remain."""
        async with self._db.execute(
            "DELETE FROM emoji_puzzles WHERE id = ?", (puzzle_id,)
        ) as cursor:
            changed = cursor.rowcount > 0
        await self._db.commit()
        return changed

    async def pick_next_emoji_puzzle(self) -> dict | None:
        """Pick the next puzzle for a round: least-used enabled puzzle.

        Ties broken by lowest id (deterministic, stable over restarts).
        """
        async with self._db.execute(
            """SELECT * FROM emoji_puzzles
               WHERE enabled = 1
               ORDER BY times_used ASC, id ASC
               LIMIT 1"""
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def create_emoji_session(
        self,
        chat_id: int,
        message_thread_id: int | None,
        puzzle_count: int,
    ) -> int:
        """Create a new Emoji Night session grouping multiple rounds."""
        async with self._db.execute(
            """INSERT INTO emoji_puzzle_sessions
               (chat_id, message_thread_id, started_at, puzzle_count, winner_summary, status)
               VALUES (?, ?, ?, ?, '[]', 'active')""",
            (chat_id, message_thread_id, _now_il(), puzzle_count),
        ) as cursor:
            session_id = cursor.lastrowid
        await self._db.commit()
        return session_id

    async def get_active_session(
        self, chat_id: int, message_thread_id: int | None,
    ) -> dict | None:
        """Return the currently active Emoji Night session for a chat/thread."""
        async with self._db.execute(
            """SELECT * FROM emoji_puzzle_sessions
               WHERE chat_id = ?
                 AND ((message_thread_id IS NULL AND ? IS NULL) OR message_thread_id = ?)
                 AND status = 'active'
               ORDER BY started_at DESC
               LIMIT 1""",
            (chat_id, message_thread_id, message_thread_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def complete_emoji_session(
        self,
        session_id: int,
        winner_summary: list[dict] | None = None,
    ) -> bool:
        """Mark a session complete and store its wrap-up summary payload."""
        summary_json = json.dumps(winner_summary or [], ensure_ascii=False)
        async with self._db.execute(
            """UPDATE emoji_puzzle_sessions
               SET ended_at = ?, winner_summary = ?, status = 'completed'
               WHERE id = ? AND status = 'active'""",
            (_now_il(), summary_json, session_id),
        ) as cursor:
            changed = cursor.rowcount > 0
        await self._db.commit()
        return changed

    async def get_session_leaderboard(self, session_id: int) -> list[dict]:
        """Aggregate total points within one session for the wrap-up message."""
        async with self._db.execute(
            """SELECT
                 a.user_id AS user_id,
                 COALESCE(m.display_name, CAST(a.user_id AS TEXT)) AS display_name,
                 SUM(a.points_awarded) AS total_points,
                 COUNT(*) AS correct_answers,
                 MIN(a.answered_at) AS first_answer_at
               FROM emoji_puzzle_answers a
               JOIN emoji_puzzle_rounds r ON r.id = a.round_id
               LEFT JOIN members m ON m.user_id = a.user_id
               WHERE r.session_id = ?
               GROUP BY a.user_id, COALESCE(m.display_name, CAST(a.user_id AS TEXT))
               ORDER BY total_points DESC, correct_answers DESC, first_answer_at ASC, a.user_id ASC""",
            (session_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_session_unsolved_rounds(self, session_id: int) -> list[dict]:
        """All still-active rounds in a session, with puzzle answers for wrap-up reveal."""
        async with self._db.execute(
            """SELECT r.*, p.emoji_prompt, p.answer_he, p.answer_en
               FROM emoji_puzzle_rounds r
               JOIN emoji_puzzles p ON p.id = r.puzzle_id
               WHERE r.session_id = ?
                 AND NOT EXISTS (
                     SELECT 1 FROM emoji_puzzle_answers a WHERE a.round_id = r.id
                 )
               ORDER BY r.sent_at ASC""",
            (session_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_round_answer_count(self, round_id: int) -> int:
        """Number of accepted answers recorded for one round."""
        async with self._db.execute(
            "SELECT COUNT(*) FROM emoji_puzzle_answers WHERE round_id = ?",
            (round_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return int(row[0] or 0) if row else 0

    async def record_emoji_correct_answer(
        self,
        round_id: int,
        user_id: int,
        message_id: int,
        points_by_rank: list[int],
    ) -> dict | None:
        """Record one user's correct answer for a round with place-based scoring."""
        async with self._db.execute(
            "SELECT 1 FROM emoji_puzzle_answers WHERE round_id = ? AND user_id = ? LIMIT 1",
            (round_id, user_id),
        ) as cursor:
            if await cursor.fetchone():
                return None

        async with self._db.execute(
            "SELECT COUNT(*) FROM emoji_puzzle_answers WHERE round_id = ?",
            (round_id,),
        ) as cursor:
            count = int((await cursor.fetchone())[0] or 0)

        rank = count + 1
        points = points_by_rank[rank - 1] if rank <= len(points_by_rank) else 0
        answered_at = _now_il()
        try:
            async with self._db.execute(
                """INSERT INTO emoji_puzzle_answers
                   (round_id, user_id, message_id, answered_at, answer_rank, points_awarded)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (round_id, user_id, message_id, answered_at, rank, points),
            ):
                pass
        except Exception:
            await self._db.rollback()
            return None

        if rank == 1:
            await self._db.execute(
                """UPDATE emoji_puzzle_rounds
                   SET winner_user_id = ?, winner_message_id = ?, solved_at = ?
                   WHERE id = ?""",
                (user_id, message_id, answered_at, round_id),
            )
        await self._db.commit()
        return {
            "round_id": round_id,
            "user_id": user_id,
            "answer_rank": rank,
            "points_awarded": points,
            "answered_at": answered_at,
        }

    async def close_session_rounds(self, session_id: int) -> int:
        """Close all rounds in a session when the game ends."""
        async with self._db.execute(
            """UPDATE emoji_puzzle_rounds
               SET revealed_at = ?,
                   status = CASE
                       WHEN EXISTS (
                           SELECT 1 FROM emoji_puzzle_answers a WHERE a.round_id = emoji_puzzle_rounds.id
                       ) THEN 'solved'
                       ELSE 'revealed'
                   END
               WHERE session_id = ? AND status = 'active'""",
            (_now_il(), session_id),
        ) as cursor:
            changed = cursor.rowcount or 0
        await self._db.commit()
        return changed

    async def get_recent_emoji_sessions(self, limit: int = 20) -> list[dict]:
        """Recent Emoji Night sessions for dashboard history."""
        async with self._db.execute(
            """SELECT * FROM emoji_puzzle_sessions
               ORDER BY started_at DESC
               LIMIT ?""",
            (limit,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def get_recent_emoji_puzzle_ids(self, *, days: int = 30) -> set[int]:
        """Return puzzle_ids that appeared in any round started in the last
        ``days`` days. Used by the session picker to exclude recently-played
        puzzles so the pool feels fresh — Phase A.1.2."""
        if days <= 0:
            return set()
        cutoff = (datetime.now(_IL_TZ) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            "SELECT DISTINCT puzzle_id FROM emoji_puzzle_rounds WHERE sent_at >= ?",
            (cutoff,),
        ) as cur:
            rows = await cur.fetchall()
        return {int(r["puzzle_id"]) for r in rows if r["puzzle_id"] is not None}

    async def start_emoji_round(
        self,
        session_id: int | None,
        puzzle_id: int,
        chat_id: int,
        message_id: int,
        message_thread_id: int | None,
        award_points: int,
    ) -> int:
        """Record a new active round. Also increments times_used on the puzzle."""
        sent_at = _now_il()
        async with self._db.execute(
            """INSERT INTO emoji_puzzle_rounds
               (session_id, puzzle_id, chat_id, message_thread_id, message_id, sent_at,
                 status, award_points)
               VALUES (?, ?, ?, ?, ?, ?, 'active', ?)""",
            (session_id, puzzle_id, chat_id, message_thread_id, message_id, sent_at, award_points),
        ) as cursor:
            round_id = cursor.lastrowid
        await self._db.execute(
            "UPDATE emoji_puzzles SET times_used = times_used + 1 WHERE id = ?",
            (puzzle_id,),
        )
        await self._db.commit()
        return round_id

    async def get_active_emoji_round_for_message(
        self, chat_id: int, message_id: int,
    ) -> dict | None:
        """Find the active round whose puzzle message matches (chat_id, message_id).

        Used by the reply watcher to match an incoming reply to its puzzle round.
        """
        async with self._db.execute(
            """SELECT r.*, p.answer_he, p.answer_en, p.aliases, p.emoji_prompt
               FROM emoji_puzzle_rounds r
               JOIN emoji_puzzles p ON p.id = r.puzzle_id
               WHERE r.chat_id = ? AND r.message_id = ? AND r.status = 'active'
               LIMIT 1""",
            (chat_id, message_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_all_active_emoji_rounds(self) -> list[dict]:
        """All rounds still awaiting a solve (for bot restart recovery)."""
        async with self._db.execute(
            """SELECT r.*, p.answer_he, p.answer_en, p.aliases, p.emoji_prompt
               FROM emoji_puzzle_rounds r
               JOIN emoji_puzzles p ON p.id = r.puzzle_id
               WHERE r.status = 'active'
               ORDER BY r.sent_at ASC"""
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def mark_emoji_round_solved(
        self, round_id: int, winner_user_id: int, winner_message_id: int,
    ) -> bool:
        """Flag a round as solved by the given user.

        Uses a conditional UPDATE so two concurrent correct replies can't both
        win — only the first caller to actually change a row returns True.
        """
        async with self._db.execute(
            """UPDATE emoji_puzzle_rounds
               SET winner_user_id = ?, winner_message_id = ?,
                   solved_at = ?, status = 'solved'
               WHERE id = ? AND status = 'active'""",
            (winner_user_id, winner_message_id, _now_il(), round_id),
        ) as cursor:
            won = cursor.rowcount > 0
        await self._db.commit()
        return won

    async def mark_emoji_round_revealed(self, round_id: int) -> bool:
        """Flag an unsolved round as revealed (answer posted after 24h)."""
        async with self._db.execute(
            """UPDATE emoji_puzzle_rounds
               SET revealed_at = ?, status = 'revealed'
               WHERE id = ? AND status = 'active'""",
            (_now_il(), round_id),
        ) as cursor:
            changed = cursor.rowcount > 0
        await self._db.commit()
        return changed

    async def mark_session_rounds_revealed(self, session_id: int) -> int:
        """Mark all still-active rounds in a session as revealed at wrap-up time."""
        async with self._db.execute(
            """UPDATE emoji_puzzle_rounds
               SET revealed_at = ?, status = 'revealed'
               WHERE session_id = ? AND status = 'active'""",
            (_now_il(), session_id),
        ) as cursor:
            changed = cursor.rowcount or 0
        await self._db.commit()
        return changed

    async def get_emoji_rounds_to_reveal(self, age_hours: int = 24) -> list[dict]:
        """Active rounds older than `age_hours` — candidates for auto-reveal."""
        cutoff = (datetime.now(_IL_TZ) - timedelta(hours=age_hours)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            """SELECT r.*, p.answer_he, p.answer_en, p.aliases, p.emoji_prompt
               FROM emoji_puzzle_rounds r
               JOIN emoji_puzzles p ON p.id = r.puzzle_id
               WHERE r.status = 'active' AND r.sent_at <= ?
               ORDER BY r.sent_at ASC""",
            (cutoff,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def user_has_emoji_win_since(self, user_id: int, days: int = 7) -> bool:
        """True if the user has won an emoji round within the last N days.

        Used to cap a single player from farming weekly wins (anti-dominance).
        """
        cutoff = (datetime.now(_IL_TZ) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        async with self._db.execute(
            """SELECT 1 FROM emoji_puzzle_rounds
               WHERE winner_user_id = ? AND solved_at >= ?
               LIMIT 1""",
            (user_id, cutoff),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def get_emoji_round_stats(self) -> dict:
        """Summary stats for the dashboard puzzles page."""
        async with self._db.execute(
            """SELECT
                 COUNT(*)                                    AS rounds_total,
                 SUM(CASE WHEN status = 'solved'   THEN 1 ELSE 0 END) AS rounds_solved,
                 SUM(CASE WHEN status = 'revealed' THEN 1 ELSE 0 END) AS rounds_revealed,
                 SUM(CASE WHEN status = 'active'   THEN 1 ELSE 0 END) AS rounds_active
               FROM emoji_puzzle_rounds"""
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else {
                "rounds_total": 0, "rounds_solved": 0,
                "rounds_revealed": 0, "rounds_active": 0,
            }

    # ── Poll Votes (inline-button polls) ─────────────────────

    async def set_poll_vote(self, message_id: int, option_key: str,
                            user_id: int, display_name: str):
        """Record (or update) a vote. Idempotent on the (msg, opt, user) PK."""
        await self._db.execute(
            """INSERT INTO poll_votes (message_id, option_key, user_id, display_name, voted_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(message_id, option_key, user_id) DO UPDATE SET
                   display_name = excluded.display_name,
                   voted_at = excluded.voted_at""",
            (message_id, option_key, user_id, display_name, _now_il()),
        )
        await self._db.commit()

    async def delete_poll_vote(self, message_id: int, option_key: str, user_id: int):
        """Remove a vote (user un-clicked the option)."""
        await self._db.execute(
            "DELETE FROM poll_votes WHERE message_id = ? AND option_key = ? AND user_id = ?",
            (message_id, option_key, user_id),
        )
        await self._db.commit()

    async def get_poll_votes(self, message_id: int) -> list[dict]:
        """All votes for one poll message — used to hydrate in-memory cache on bot startup."""
        async with self._db.execute(
            """SELECT message_id, option_key, user_id, display_name, voted_at
               FROM poll_votes WHERE message_id = ? ORDER BY voted_at""",
            (message_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def load_all_poll_votes(self) -> list[dict]:
        """All votes across all polls — used at bot startup to rebuild _votes cache."""
        async with self._db.execute(
            """SELECT message_id, option_key, user_id, display_name, voted_at
               FROM poll_votes ORDER BY message_id, voted_at"""
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def get_poll_results(self, message_id: int) -> list[dict]:
        """Aggregate vote counts per option for one poll. Returns [{option_key, count, voters[]}]."""
        async with self._db.execute(
            """SELECT option_key,
                      COUNT(*) AS count,
                      GROUP_CONCAT(display_name, ', ') AS voters
               FROM poll_votes
               WHERE message_id = ?
               GROUP BY option_key
               ORDER BY count DESC, option_key""",
            (message_id,),
        ) as cursor:
            return [dict(r) for r in await cursor.fetchall()]

    async def list_recent_polls(self, limit: int = 20) -> list[dict]:
        """Recent scheduled polls with vote totals. Joins scheduled_messages → poll_votes.

        Returns the source poll record (text, options, sent_at) plus an
        `options_with_counts` dict mapping option_key → count, for the dashboard
        'Create event from poll' picker.
        """
        async with self._db.execute(
            """SELECT sm.id AS schedule_id, sm.text, sm.poll_options,
                      sm.sent_message_id AS message_id, sm.sent_at,
                      sm.channel_topic_id, sm.target_group, sm.cover_path,
                      COALESCE(SUM(pv_count.n), 0) AS total_votes
               FROM scheduled_messages sm
               LEFT JOIN (
                   SELECT message_id, COUNT(*) AS n
                   FROM poll_votes GROUP BY message_id
               ) pv_count ON pv_count.message_id = sm.sent_message_id
               WHERE sm.message_type = 'poll' AND sm.sent_message_id IS NOT NULL
               GROUP BY sm.id
               ORDER BY sm.sent_at DESC
               LIMIT ?""",
            (limit,),
        ) as cursor:
            polls = [dict(r) for r in await cursor.fetchall()]

        for poll in polls:
            results = await self.get_poll_results(poll["message_id"])
            poll["options_with_counts"] = {r["option_key"]: r for r in results}
        return polls

    # ── Trivia Interest Check (warm-up RSVP) ─────────────────

    async def add_trivia_interest_response(
        self, scheduled_msg_id: int, user_id: int, display_name: str
    ) -> tuple[int, bool]:
        """Upsert an interest response. Returns (new_total_count, already_responded)."""
        async with self._db.execute(
            "SELECT 1 FROM trivia_interest_responses WHERE scheduled_msg_id=? AND user_id=?",
            (scheduled_msg_id, user_id),
        ) as cur:
            already = await cur.fetchone() is not None
        await self._db.execute(
            """INSERT INTO trivia_interest_responses (scheduled_msg_id, user_id, display_name, responded_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(scheduled_msg_id, user_id) DO UPDATE SET
                   display_name = excluded.display_name,
                   responded_at = excluded.responded_at""",
            (scheduled_msg_id, user_id, display_name, _now_il()),
        )
        await self._db.commit()
        async with self._db.execute(
            "SELECT COUNT(*) AS n FROM trivia_interest_responses WHERE scheduled_msg_id=?",
            (scheduled_msg_id,),
        ) as cur:
            row = await cur.fetchone()
        count = int(row["n"]) if row else 1
        return count, already

    async def get_trivia_interest_responses(self, scheduled_msg_id: int) -> list[dict]:
        """All respondents for one warm-up message."""
        async with self._db.execute(
            """SELECT user_id, display_name, responded_at
               FROM trivia_interest_responses WHERE scheduled_msg_id=? ORDER BY responded_at""",
            (scheduled_msg_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def has_trivia_interest_response(self, scheduled_msg_id: int, user_id: int) -> bool:
        """Whether this user is currently signed up to the warm-up."""
        async with self._db.execute(
            "SELECT 1 FROM trivia_interest_responses WHERE scheduled_msg_id=? AND user_id=?",
            (scheduled_msg_id, user_id),
        ) as cur:
            return await cur.fetchone() is not None

    async def remove_trivia_interest_response(self, scheduled_msg_id: int, user_id: int) -> int:
        """Remove a user's interest sign-up. Returns the remaining count."""
        await self._db.execute(
            "DELETE FROM trivia_interest_responses WHERE scheduled_msg_id=? AND user_id=?",
            (scheduled_msg_id, user_id),
        )
        await self._db.commit()
        async with self._db.execute(
            "SELECT COUNT(*) AS n FROM trivia_interest_responses WHERE scheduled_msg_id=?",
            (scheduled_msg_id,),
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def get_warmup_rsvp_user_map(self, warmup_marker: str) -> dict[int, str]:
        """Aggregate RSVP responses across EVERY sent ``trivia_warmup_rsvp`` row
        that carries this ``warmup_marker``, deduped to ``user_id -> display_name``.

        Why aggregate instead of resolving one row: the Populate marker is keyed
        by date+time (``warmup-rsvp:trivia:<date>:<time>``), not by row id, so
        committing the same warm-up slot twice produces multiple announcement
        rows sharing one marker. RSVP clicks land on whichever row was actually
        posted; counting a single ``ORDER BY id DESC`` row therefore undercounts
        and silently skips the game (the 2026-05-22 "never fired" class). Marker
        matching is done in Python (no ``json_extract``) for SQLite portability.
        """
        marker = str(warmup_marker or "").strip()
        if not marker:
            return {}
        async with self._db.execute(
            """SELECT id, poll_options FROM scheduled_messages
               WHERE message_type='trivia_warmup_rsvp' AND status='sent'
               ORDER BY id ASC""",
        ) as cur:
            rows = await cur.fetchall()
        ann_ids: list[int] = []
        for r in rows:
            try:
                payload = json.loads(r["poll_options"] or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            if str(payload.get("warmup_marker") or "") == marker:
                ann_ids.append(int(r["id"]))
        users: dict[int, str] = {}
        for aid in ann_ids:
            async with self._db.execute(
                """SELECT user_id, display_name FROM trivia_interest_responses
                   WHERE scheduled_msg_id=? ORDER BY responded_at""",
                (aid,),
            ) as cur:
                for row in await cur.fetchall():
                    if row["user_id"] is None:
                        continue
                    users[int(row["user_id"])] = str(row["display_name"] or "")
        return users

    # ── Message engagement (Phase B reaction tracking) ────────

    async def find_scheduled_id_by_telegram_message(
        self, telegram_message_id: int, channel_topic_id: int | None
    ) -> int | None:
        """Resolve a Telegram (chat-thread, message_id) tuple to our scheduled_messages.id.

        The reaction handler receives only the Telegram message id; we map it
        back to the row that produced it via `sent_message_id`. Returns None
        when the reacted-to message wasn't sent by the bot's calendar.
        """
        sql = "SELECT id FROM scheduled_messages WHERE sent_message_id = ?"
        params: list = [int(telegram_message_id)]
        if channel_topic_id is not None:
            sql += " AND channel_topic_id = ?"
            params.append(int(channel_topic_id))
        sql += " ORDER BY id DESC LIMIT 1"
        async with self._db.execute(sql, params) as cur:
            row = await cur.fetchone()
        return int(row["id"]) if row else None

    async def record_reaction_update(
        self,
        scheduled_msg_id: int,
        *,
        telegram_message_id: int,
        channel_topic_id: int | None,
        user_id: int,
        new_reaction_type: str | None,
    ) -> dict:
        """Apply one reaction delta and recompute engagement totals.

        ``new_reaction_type`` is the user's *current* reaction emoji (or
        first reaction type if the user used multiple) after the change.
        Pass None when the user removed their reaction. We track at most
        one reaction per (message, user) — sufficient for the "did this
        resonate" signal without modeling every emoji separately.

        Returns the post-update aggregate row.
        """
        if new_reaction_type:
            await self._db.execute(
                """INSERT INTO message_reactors (scheduled_msg_id, user_id, reaction_type, reacted_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(scheduled_msg_id, user_id) DO UPDATE SET
                       reaction_type = excluded.reaction_type,
                       reacted_at = excluded.reacted_at""",
                (int(scheduled_msg_id), int(user_id), new_reaction_type, _now_il()),
            )
        else:
            await self._db.execute(
                "DELETE FROM message_reactors WHERE scheduled_msg_id=? AND user_id=?",
                (int(scheduled_msg_id), int(user_id)),
            )

        async with self._db.execute(
            "SELECT COUNT(*) AS n FROM message_reactors WHERE scheduled_msg_id=?",
            (int(scheduled_msg_id),),
        ) as cur:
            row = await cur.fetchone()
        distinct = int(row["n"]) if row else 0
        # We track one reaction per user → reactions == distinct_reactors.
        # Kept as separate columns so a future change (multi-emoji per user)
        # doesn't require a schema migration.
        reactions = distinct

        await self._db.execute(
            """INSERT INTO message_engagement
                   (scheduled_msg_id, telegram_message_id, channel_topic_id,
                    reactions, distinct_reactors, last_updated)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(scheduled_msg_id) DO UPDATE SET
                   telegram_message_id = excluded.telegram_message_id,
                   channel_topic_id = excluded.channel_topic_id,
                   reactions = excluded.reactions,
                   distinct_reactors = excluded.distinct_reactors,
                   last_updated = excluded.last_updated""",
            (
                int(scheduled_msg_id),
                int(telegram_message_id),
                int(channel_topic_id) if channel_topic_id is not None else None,
                reactions,
                distinct,
                _now_il(),
            ),
        )
        await self._db.commit()
        return {
            "scheduled_msg_id": int(scheduled_msg_id),
            "reactions": reactions,
            "distinct_reactors": distinct,
        }

    async def get_message_engagement(self, scheduled_msg_id: int) -> dict | None:
        async with self._db.execute(
            """SELECT scheduled_msg_id, telegram_message_id, channel_topic_id,
                      reactions, distinct_reactors, last_updated
               FROM message_engagement WHERE scheduled_msg_id = ?""",
            (int(scheduled_msg_id),),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def list_message_engagement(self, scheduled_msg_ids: list[int]) -> dict[int, dict]:
        """Bulk-read for dashboard rendering. Returns {scheduled_msg_id: row}."""
        if not scheduled_msg_ids:
            return {}
        placeholders = ",".join("?" for _ in scheduled_msg_ids)
        async with self._db.execute(
            f"""SELECT scheduled_msg_id, reactions, distinct_reactors, last_updated
                FROM message_engagement WHERE scheduled_msg_id IN ({placeholders})""",
            [int(x) for x in scheduled_msg_ids],
        ) as cur:
            rows = await cur.fetchall()
        return {int(r["scheduled_msg_id"]): dict(r) for r in rows}

    # ── Prompt replies (engagement capture) ──────────────────

    async def get_scheduled_by_sent_message_id(self, telegram_message_id: int) -> dict | None:
        """Map an outbound Telegram message id back to its scheduled_messages row.

        Used to tell whether an incoming reply targets one of the bot's posts.
        """
        async with self._db.execute(
            """SELECT id, message_type, channel_topic_id, scheduled_date, scheduled_time
               FROM scheduled_messages WHERE sent_message_id = ?
               ORDER BY id DESC LIMIT 1""",
            (int(telegram_message_id),),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def record_prompt_reply(self, scheduled_msg_id: int, user_id: int) -> None:
        """Record that a user replied to one of the bot's posts (idempotent per user)."""
        await self._db.execute(
            """INSERT INTO prompt_replies (scheduled_msg_id, user_id, replied_at)
               VALUES (?, ?, ?)
               ON CONFLICT(scheduled_msg_id, user_id) DO NOTHING""",
            (int(scheduled_msg_id), int(user_id), _now_il()),
        )
        await self._db.commit()

    async def get_prompt_reply_count(self, scheduled_msg_id: int) -> int:
        """Distinct users who replied to one post."""
        async with self._db.execute(
            "SELECT COUNT(*) AS n FROM prompt_replies WHERE scheduled_msg_id = ?",
            (int(scheduled_msg_id),),
        ) as cur:
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    async def list_prompt_reply_counts(self, scheduled_msg_ids: list[int]) -> dict[int, int]:
        """Bulk reply counts for dashboard rendering. Returns {scheduled_msg_id: count}."""
        if not scheduled_msg_ids:
            return {}
        placeholders = ",".join("?" for _ in scheduled_msg_ids)
        async with self._db.execute(
            f"""SELECT scheduled_msg_id, COUNT(*) AS n FROM prompt_replies
                WHERE scheduled_msg_id IN ({placeholders})
                GROUP BY scheduled_msg_id""",
            [int(x) for x in scheduled_msg_ids],
        ) as cur:
            rows = await cur.fetchall()
        return {int(r["scheduled_msg_id"]): int(r["n"]) for r in rows}

    _ENGAGEMENT_HIDDEN = {"warmup_reminder"}
    _ENGAGEMENT_ACTION_FIELD = {
        "reaction": "reactions", "reply": "replies", "rsvp": "rsvps", "vote": "poll_votes",
    }

    def _engagement_window(self, days: int, until_days: int) -> tuple[str, str]:
        """(lo, hi] ISRAEL-local date strings. sent_at / scheduled_date are stored
        Israel-local, so SQLite date('now') (UTC) would drop "today" rows every
        evening once the Israel date runs ahead of UTC — compute bounds in Python."""
        today = datetime.now(_IL_TZ).date()
        return (
            (today - timedelta(days=int(days))).isoformat(),
            (today - timedelta(days=int(until_days))).isoformat(),
        )

    async def _engagement_events(self, lo: str, hi: str) -> list[dict]:
        """Per-USER engagement events in the window (lo, hi]. Each event is
        {message_type, user_id, name, action} with action in
        reaction|reply|rsvp|vote. RSVPs are attributed to the GAME type they warm
        up (shared warmup_marker; activity-token fallback). Shared source for both
        the rollup counts and the per-person ("who") breakdown — so a single person
        RSVPing 5 warm-ups shows up as 5 rsvp events under one name, which is how we
        tell real engagement from one operator testing."""
        _window = (
            "s.status = 'sent' AND s.sent_at IS NOT NULL "
            "AND date(s.sent_at) > ? AND date(s.sent_at) <= ?"
        )
        events: list[dict] = []

        async def _collect(sql: str, action: str) -> None:
            async with self._db.execute(sql, (lo, hi)) as c:
                for r in await c.fetchall():
                    events.append({
                        "message_type": str(r["message_type"]),
                        "user_id": int(r["user_id"]),
                        "name": str(r["name"] or r["user_id"]),
                        "action": action,
                    })

        await _collect(
            f"""SELECT s.message_type AS message_type, mr.user_id AS user_id,
                       COALESCE(m.display_name, CAST(mr.user_id AS TEXT)) AS name
                  FROM message_reactors mr
                  JOIN scheduled_messages s ON s.id = mr.scheduled_msg_id
                  LEFT JOIN members m ON m.user_id = mr.user_id
                 WHERE {_window}""",
            "reaction",
        )
        await _collect(
            f"""SELECT s.message_type AS message_type, pr.user_id AS user_id,
                       COALESCE(m.display_name, CAST(pr.user_id AS TEXT)) AS name
                  FROM prompt_replies pr
                  JOIN scheduled_messages s ON s.id = pr.scheduled_msg_id
                  LEFT JOIN members m ON m.user_id = pr.user_id
                 WHERE {_window}""",
            "reply",
        )
        await _collect(
            f"""SELECT s.message_type AS message_type, pv.user_id AS user_id,
                       COALESCE(pv.display_name, m.display_name, CAST(pv.user_id AS TEXT)) AS name
                  FROM poll_votes pv
                  JOIN scheduled_messages s ON s.sent_message_id = pv.message_id
                  LEFT JOIN members m ON m.user_id = pv.user_id
                 WHERE {_window}""",
            "vote",
        )

        # RSVPs → attribute each warm-up responder to the GAME type via warmup_marker.
        game_marker_to_type: dict[str, str] = {}
        async with self._db.execute(
            """SELECT message_type, poll_options FROM scheduled_messages
                WHERE message_type IN ('trivia_round', 'emoji_puzzle')
                  AND date(scheduled_date) > ?""",
            (lo,),
        ) as c:
            for row in await c.fetchall():
                try:
                    mk = (json.loads(row["poll_options"] or "{}") or {}).get("warmup_marker")
                except (ValueError, TypeError):
                    mk = None
                if mk:
                    game_marker_to_type[str(mk)] = str(row["message_type"])

        async with self._db.execute(
            f"""SELECT s.poll_options AS poll_options, tir.user_id AS user_id,
                       COALESCE(tir.display_name, m.display_name, CAST(tir.user_id AS TEXT)) AS name
                  FROM trivia_interest_responses tir
                  JOIN scheduled_messages s ON s.id = tir.scheduled_msg_id
                  LEFT JOIN members m ON m.user_id = tir.user_id
                 WHERE s.message_type = 'trivia_warmup_rsvp' AND {_window}""",
            (lo, hi),
        ) as c:
            for r in await c.fetchall():
                try:
                    mk = str((json.loads(r["poll_options"] or "{}") or {}).get("warmup_marker") or "")
                except (ValueError, TypeError):
                    mk = ""
                gtype = game_marker_to_type.get(mk) or (
                    "emoji_puzzle" if ":emoji:" in mk
                    else "trivia_round" if ":trivia:" in mk
                    else "trivia_warmup_rsvp")
                events.append({
                    "message_type": gtype, "user_id": int(r["user_id"]),
                    "name": str(r["name"] or r["user_id"]), "action": "rsvp",
                })
        return events

    async def get_proven_questions(self, *, since_date: str, message_types, exclude_user_ids=()) -> list[dict]:
        """Sent Telegram text posts of the given types, with how many distinct
        community members replied to each (admins excluded). Most replied first."""
        types = [str(t) for t in message_types]
        if not types:
            return []
        exclude = {int(x) for x in exclude_user_ids}
        marks = ",".join("?" for _ in types)
        async with self._db.execute(
            f"""SELECT s.id AS id, s.text AS text, s.message_type AS message_type,
                       s.sent_at AS sent_at, pr.user_id AS user_id
                  FROM scheduled_messages s
                  JOIN prompt_replies pr ON pr.scheduled_msg_id = s.id
                 WHERE s.status = 'sent' AND s.sent_at IS NOT NULL
                   AND date(s.sent_at) >= ?
                   AND s.message_type IN ({marks})
                   AND COALESCE(s.target_group, '') NOT LIKE 'whatsapp%'
                   AND COALESCE(s.poll_options, '') = ''""",
            (since_date, *types),
        ) as cur:
            rows = await cur.fetchall()
        by_id: dict[int, dict] = {}
        for r in rows:
            if int(r["user_id"]) in exclude:
                continue
            item = by_id.setdefault(int(r["id"]), {
                "id": int(r["id"]), "text": str(r["text"] or ""),
                "message_type": str(r["message_type"]), "sent_at": r["sent_at"], "repliers": set(),
            })
            item["repliers"].add(int(r["user_id"]))
        out = [{**v, "repliers": len(v["repliers"])} for v in by_id.values()]
        out.sort(key=lambda r: r["repliers"], reverse=True)
        return out

    async def get_engagement_rollup(self, days: int = 7, *, until_days: int = 0,
                                    exclude_user_ids=()) -> list[dict]:
        """Engagement per message_type over the window (lo, hi].

        Each count is the number of engagement ACTIONS by users NOT in
        `exclude_user_ids` (pass admin ids so the scoreboard reflects the real
        community, not operator testing). `sent` is unaffected by the exclusion.
        Game types that drew RSVPs but were never sent (skipped) still get a row.
        """
        lo, hi = self._engagement_window(days, until_days)
        exclude = {int(x) for x in exclude_user_ids}

        async with self._db.execute(
            """SELECT s.message_type AS message_type, COUNT(DISTINCT s.id) AS sent
                 FROM scheduled_messages s
                WHERE s.status = 'sent' AND s.sent_at IS NOT NULL
                  AND date(s.sent_at) > ? AND date(s.sent_at) <= ?
                GROUP BY s.message_type""",
            (lo, hi),
        ) as cur:
            sent_by_type = {str(r["message_type"]): int(r["sent"]) for r in await cur.fetchall()}

        counts: dict[str, dict] = {}
        for e in await self._engagement_events(lo, hi):
            if e["user_id"] in exclude:
                continue
            d = counts.setdefault(e["message_type"],
                                  {"reactions": 0, "replies": 0, "rsvps": 0, "poll_votes": 0})
            d[self._ENGAGEMENT_ACTION_FIELD[e["action"]]] += 1

        out: list[dict] = []
        for mtype in set(sent_by_type) | set(counts):
            if mtype in self._ENGAGEMENT_HIDDEN:
                continue
            c = counts.get(mtype, {})
            out.append({
                "message_type": mtype,
                "sent": sent_by_type.get(mtype, 0),
                "reactions": c.get("reactions", 0),
                "replies": c.get("replies", 0),
                "rsvps": c.get("rsvps", 0),
                "poll_votes": c.get("poll_votes", 0),
            })
        out.sort(key=lambda r: (r["reactions"] + r["replies"] + r["rsvps"] + r["poll_votes"],
                                r["sent"]), reverse=True)
        return out

    async def get_engagement_actors(self, days: int = 7, *, until_days: int = 0,
                                    admin_ids=()) -> dict:
        """Who engaged + what they did, over the window.

        Returns {"by_type": {message_type: [actor, ...]}, "overall": [actor, ...]}
        where actor = {user_id, name, is_admin, reactions, replies, rsvps, poll_votes}.
        Admins are flagged (not dropped) so the caller can show real community and
        operator/testing activity separately. Sorted community-first, then by volume.
        """
        lo, hi = self._engagement_window(days, until_days)
        admins = {int(x) for x in admin_ids}

        def _blank(uid: int, name: str) -> dict:
            return {"user_id": uid, "name": name, "is_admin": uid in admins,
                    "reactions": 0, "replies": 0, "rsvps": 0, "poll_votes": 0}

        by_type: dict[str, dict[int, dict]] = {}
        overall: dict[int, dict] = {}
        for e in await self._engagement_events(lo, hi):
            if e["message_type"] in self._ENGAGEMENT_HIDDEN:
                continue
            field = self._ENGAGEMENT_ACTION_FIELD[e["action"]]
            uid, name = e["user_id"], e["name"]
            tu = by_type.setdefault(e["message_type"], {})
            tu.setdefault(uid, _blank(uid, name))[field] += 1
            overall.setdefault(uid, _blank(uid, name))[field] += 1

        def _total(a: dict) -> int:
            return a["reactions"] + a["replies"] + a["rsvps"] + a["poll_votes"]

        def _ordered(d: dict) -> list[dict]:
            # community first (is_admin False < True), then by volume desc, then name
            return sorted(d.values(), key=lambda a: (a["is_admin"], -_total(a), a["name"]))

        return {
            "by_type": {t: _ordered(users) for t, users in by_type.items()},
            "overall": _ordered(overall),
        }

    # ── Content Feedback (T-172) ─────────────────────────────

    async def record_content_feedback(
        self,
        *,
        source: str,
        content_type: str,
        original_text: str,
        verdict: str,
        topic_key: str | None = None,
        reason: str | None = None,
        corrected_text: str | None = None,
        suggestion_metadata: str | None = None,
    ) -> int:
        """Persist an operator verdict on an AI suggestion. Returns row id.

        verdict is free-form but conventional values: 'rejected',
        'bad_wording', 'accepted_after_edit', 'accepted'. Storage is
        capture-only here; consumers (T-174 style-profile learning) read
        from this table to shape future prompts.
        """
        cur = await self._db.execute(
            """INSERT INTO content_feedback
                   (source, content_type, topic_key, original_text, verdict,
                    reason, corrected_text, suggestion_metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(source), str(content_type), topic_key,
                str(original_text), str(verdict),
                reason, corrected_text, suggestion_metadata,
            ),
        )
        await self._db.commit()
        return int(cur.lastrowid or 0)

    async def get_content_feedback(self, feedback_id: int) -> dict | None:
        """Return a single content_feedback row by id (Gap 13 enrichment)."""
        async with self._db.execute(
            """SELECT id, created_at, source, content_type, topic_key,
                       original_text, verdict, reason, corrected_text,
                       suggestion_metadata
                FROM content_feedback WHERE id = ?""",
            (int(feedback_id),),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def update_content_feedback_reason(
        self, feedback_id: int, reason: str,
    ) -> bool:
        """Overwrite the reason on a content_feedback row (Gap 13: pill
        enrichment combines the original short reason with the operator's
        chosen follow-up chip)."""
        async with self._db.execute(
            "UPDATE content_feedback SET reason = ? WHERE id = ?",
            (str(reason), int(feedback_id)),
        ) as cur:
            changed = (cur.rowcount or 0) > 0
        await self._db.commit()
        return bool(changed)

    async def get_active_style_profile(self, profile_key: str = "planner_hebrew_default") -> dict | None:
        """Return the currently-active style profile, or None if none applied yet."""
        async with self._db.execute(
            "SELECT id, profile_key, version, updated_at, guidance, source_feedback_ids, status "
            "FROM content_style_profile WHERE profile_key = ? AND status = 'active' "
            "ORDER BY version DESC LIMIT 1",
            (profile_key,),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def insert_style_profile(
        self,
        *,
        profile_key: str,
        guidance: str,
        source_feedback_ids: str | None = None,
        status: str = "draft",
    ) -> int:
        """Insert a new style-profile version. Returns the new row id.

        Caller (the apply endpoint) is responsible for flipping the prior
        active row to status='superseded' atomically with the apply step.
        """
        async with self._db.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM content_style_profile WHERE profile_key = ?",
            (profile_key,),
        ) as cur:
            row = await cur.fetchone()
        next_version = int((row[0] if row else 1) or 1)
        cur2 = await self._db.execute(
            "INSERT INTO content_style_profile (profile_key, version, guidance, source_feedback_ids, status) "
            "VALUES (?, ?, ?, ?, ?)",
            (profile_key, next_version, guidance, source_feedback_ids, status),
        )
        await self._db.commit()
        return int(cur2.lastrowid or 0)

    async def activate_style_profile(self, profile_id: int, profile_key: str = "planner_hebrew_default") -> None:
        """Atomically demote any active profile to 'superseded' and activate the given id."""
        await self._db.execute(
            "UPDATE content_style_profile SET status = 'superseded' "
            "WHERE profile_key = ? AND status = 'active'",
            (profile_key,),
        )
        await self._db.execute(
            "UPDATE content_style_profile SET status = 'active' WHERE id = ?",
            (int(profile_id),),
        )
        await self._db.commit()

    # ── Operator-prefs change audit (T-184, Gap 4) ──────────────────

    async def record_prefs_change(
        self,
        *,
        source: str,
        section: str,
        change_kind: str,
        before_excerpt: str | None = None,
        after_excerpt: str | None = None,
        source_feedback_ids: str | None = None,
    ) -> int:
        """Append an audit row for a change to config/operator_prefs.md.
        Best-effort: callers wrap in try/except so an audit failure never
        blocks the actual write."""
        cur = await self._db.execute(
            "INSERT INTO operator_prefs_changes "
            "(source, section, change_kind, before_excerpt, after_excerpt, source_feedback_ids) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(source), str(section), str(change_kind),
             (before_excerpt or None), (after_excerpt or None),
             (source_feedback_ids or None)),
        )
        await self._db.commit()
        return int(cur.lastrowid or 0)

    async def list_prefs_changes(
        self,
        *,
        since_iso: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        clauses: list[str] = []
        params: list = []
        if since_iso:
            clauses.append("created_at >= ?")
            params.append(str(since_iso))
        params.append(int(max(1, min(limit, 2000))))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        async with self._db.execute(
            "SELECT id, created_at, source, section, change_kind, "
            "before_excerpt, after_excerpt, source_feedback_ids "
            f"FROM operator_prefs_changes{where} "
            "ORDER BY created_at DESC LIMIT ?",
            params,
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def get_rejected_pool_texts(
        self,
        *,
        content_type: str | None = None,
        limit: int = 500,
    ) -> set[str]:
        """T-183 (Gap 5): return the set of `original_text` strings that the
        operator has rejected, optionally filtered by content_type. Used by
        pool selectors (facts, emoji puzzles, trivia, story tidbits) to
        skip items the operator has already said no to — closes the gap
        where pool-sourced rejections weren't blacklisting future picks.

        Normalises whitespace so trivial formatting differences don't
        defeat the filter.
        """
        clauses = ["verdict IN ('rejected','bad_wording')"]
        params: list = []
        if content_type:
            clauses.append("content_type = ?")
            params.append(content_type)
        params.append(int(max(1, min(limit, 2000))))
        where = " WHERE " + " AND ".join(clauses)
        async with self._db.execute(
            f"SELECT original_text FROM content_feedback{where} "
            f"ORDER BY created_at DESC LIMIT ?",
            params,
        ) as cur:
            rows = await cur.fetchall()
        out: set[str] = set()
        for r in rows:
            t = (r[0] or "").strip()
            if not t:
                continue
            # Normalise whitespace so "x  y\n" and "x y" match.
            normalized = " ".join(t.split())
            out.add(normalized)
        return out

    async def list_content_feedback(
        self,
        *,
        content_type: str | None = None,
        verdict: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        clauses = []
        params: list = []
        if content_type:
            clauses.append("content_type = ?")
            params.append(content_type)
        if verdict:
            clauses.append("verdict = ?")
            params.append(verdict)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(int(max(1, min(limit, 500))))
        async with self._db.execute(
            f"""SELECT id, created_at, source, content_type, topic_key,
                       original_text, verdict, reason, corrected_text,
                       suggestion_metadata
                FROM content_feedback{where}
                ORDER BY created_at DESC LIMIT ?""",
            params,
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ── Emoji puzzle data hygiene (BUG-1, 2026-05-17) ────────

    async def normalize_emoji_puzzle_media_types(self) -> dict:
        """Rewrite legacy media_type aliases to canonical values.

        Uses bot.utils.game_categories.EMOJI_PUZZLE_ALIASES as the single
        source of truth. Returns {mappings, updated, before, after}.
        Idempotent.
        """
        from ..utils.game_categories import EMOJI_PUZZLE_ALIASES

        async with self._db.execute(
            "SELECT media_type, COUNT(*) FROM emoji_puzzles GROUP BY media_type"
        ) as cur:
            before_rows = await cur.fetchall()
        before = {str(r[0] or ""): int(r[1]) for r in before_rows}

        applied: dict[str, str] = {}
        total_updated = 0
        for alias, canonical in EMOJI_PUZZLE_ALIASES.items():
            if alias == canonical:
                continue
            async with self._db.execute(
                "UPDATE emoji_puzzles SET media_type = ? WHERE media_type = ?",
                (canonical, alias),
            ) as cur:
                changed = int(cur.rowcount or 0)
            if changed:
                applied[alias] = canonical
                total_updated += changed
        if total_updated:
            await self._db.commit()

        async with self._db.execute(
            "SELECT media_type, COUNT(*) FROM emoji_puzzles GROUP BY media_type"
        ) as cur:
            after_rows = await cur.fetchall()
        after = {str(r[0] or ""): int(r[1]) for r in after_rows}

        return {
            "mappings": applied,
            "updated": total_updated,
            "before": before,
            "after": after,
        }

    # ── AI suggest jobs (Gap 10: survive dashboard restarts) ──

    async def create_ai_suggest_job(
        self, job_id: str, *, target_date: str | None, week_offset: int
    ) -> None:
        await self._db.execute(
            "INSERT INTO ai_suggest_jobs (id, status, target_date, week_offset) "
            "VALUES (?, 'pending', ?, ?)",
            (job_id, target_date, int(week_offset)),
        )
        await self._db.commit()

    async def update_ai_suggest_job(
        self,
        job_id: str,
        *,
        status: str,
        result_json: str | None = None,
        error: str | None = None,
        mark_completed: bool = False,
    ) -> None:
        sets = ["status = ?"]
        params: list = [status]
        if result_json is not None:
            sets.append("result_json = ?")
            params.append(result_json)
        if error is not None:
            sets.append("error = ?")
            params.append(error)
        if mark_completed:
            sets.append("completed_at = CURRENT_TIMESTAMP")
        params.append(job_id)
        await self._db.execute(
            f"UPDATE ai_suggest_jobs SET {', '.join(sets)} WHERE id = ?",
            params,
        )
        await self._db.commit()

    async def get_ai_suggest_job(self, job_id: str) -> dict | None:
        async with self._db.execute(
            "SELECT id, status, created_at, completed_at, target_date, "
            "week_offset, result_json, error FROM ai_suggest_jobs WHERE id = ?",
            (job_id,),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def cleanup_ai_suggest_jobs(self, ttl_seconds: int = 900) -> int:
        async with self._db.execute(
            f"DELETE FROM ai_suggest_jobs "
            f"WHERE status IN ('completed', 'failed', 'cancelled') "
            f"AND COALESCE(completed_at, created_at) "
            f"< datetime('now', '-{int(ttl_seconds)} seconds')"
        ) as cur:
            deleted = cur.rowcount
        await self._db.commit()
        return int(deleted or 0)

    async def recover_orphaned_ai_suggest_jobs(self) -> int:
        """Mark any pending/running jobs as failed at startup.

        Their asyncio.Task died with the previous process, so the operator
        must retry. Returns the count of recovered rows.
        """
        async with self._db.execute(
            "UPDATE ai_suggest_jobs "
            "SET status = 'failed', "
            "    error = 'AI suggest interrupted by dashboard restart — retry', "
            "    completed_at = CURRENT_TIMESTAMP "
            "WHERE status IN ('pending', 'running')"
        ) as cur:
            recovered = cur.rowcount
        await self._db.commit()
        return int(recovered or 0)
