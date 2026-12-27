"""Question bank: weekly discussion questions written from feedback and replies.

Flow (operator 2026-12-08):
  1. Once a week Botson writes many candidates in one model call, grounded in
     the operator's learned rules, his past rejections (with reasons), the
     questions members replied to most and least, and the live group chat.
  2. Hard rules + near-duplicate checks + the shared semantic reviewer filter
     them; the survivors are spread over the week's slots, each slot with
     ready backups.
  3. The operator approves, swaps (next backup, instant), edits (his own text)
     or sends a question to WhatsApp, one tap each. No model call in that path.
  4. Every swap/edit is stored as content feedback, and reply counts of sent
     questions steer which topics get slots next time.

Storage is a single table owned by this module (`question_bank`).
"""

from __future__ import annotations

import json
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import load_yaml

logger = logging.getLogger(__name__)

SOURCE = "question-bank"
FEEDBACK_SOURCE = "question_bank"

# Row states. proposed = holds a slot and waits for the operator; backup = ready
# replacement for a slot; approved = scheduled to Telegram; whatsapp = handed to
# Botty's quiet-group pool; wa_used = Botty posted it; replaced/rejected = out;
# wa_proposed = offered for WhatsApp, waits for the operator.
STATES = ("proposed", "wa_proposed", "backup", "approved", "whatsapp", "wa_used", "replaced", "rejected", "sent")

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS question_bank ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "batch TEXT NOT NULL, "
    "text TEXT NOT NULL, "
    "category_key TEXT, "
    "topic_id INTEGER, "
    "hook TEXT, "
    "slot_date TEXT, "
    "slot_time TEXT, "
    "status TEXT NOT NULL, "
    "scheduled_msg_id INTEGER, "
    "review_note TEXT, "
    "created_at TEXT NOT NULL, "
    "decided_at TEXT"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_question_bank_slot ON question_bank(slot_date, slot_time, status)",
    "CREATE INDEX IF NOT EXISTS idx_question_bank_status ON question_bank(status)",
)


def config() -> dict:
    try:
        return load_yaml("question_bank.yaml") or {}
    except Exception:  # noqa: BLE001 - a missing file means the feature is off
        return {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


async def ensure_schema(db) -> None:
    for statement in SCHEMA:
        await db._db.execute(statement)
    await db._db.commit()


# ---------------------------------------------------------------- learning ---

@dataclass
class TopicScore:
    category_key: str
    topic_id: int
    posts: int = 0
    replied: int = 0
    replies: int = 0

    @property
    def rate(self) -> float:
        return self.replied / self.posts if self.posts else 0.0


async def sent_question_history(db, *, since: str, exclude_user_ids: Sequence[int] = ()) -> list[dict]:
    """Every Telegram discussion/custom text the bot sent since `since`, with
    how many distinct members (admins excluded) replied to it."""
    exclude = {int(x) for x in exclude_user_ids}
    async with db._db.execute(
        """SELECT s.id, s.text, s.channel_topic_id, s.scheduled_date, pr.user_id
             FROM scheduled_messages s
             LEFT JOIN prompt_replies pr ON pr.scheduled_msg_id = s.id
            WHERE s.status = 'sent' AND s.scheduled_date >= ?
              AND s.message_type IN ('discussion', 'custom')
              AND COALESCE(s.target_group, '') NOT LIKE 'whatsapp%'
              AND COALESCE(s.poll_options, '') = ''""",
        (since,),
    ) as cur:
        rows = await cur.fetchall()
    by_id: dict[int, dict] = {}
    for row in rows:
        item = by_id.setdefault(int(row["id"]), {
            "id": int(row["id"]), "text": str(row["text"] or "").strip(),
            "topic_id": row["channel_topic_id"], "date": row["scheduled_date"], "repliers": set(),
        })
        if row["user_id"] is not None and int(row["user_id"]) not in exclude:
            item["repliers"].add(int(row["user_id"]))
    out = [{**v, "repliers": len(v["repliers"])} for v in by_id.values() if v["text"]]
    out.sort(key=lambda r: (r["date"] or "", r["id"]), reverse=True)
    return out


def topic_scores(history: Sequence[dict], topics: dict[str, int]) -> list[TopicScore]:
    by_topic = {int(tid): TopicScore(key, int(tid)) for key, tid in topics.items() if tid}
    for item in history:
        try:
            score = by_topic.get(int(item.get("topic_id")))
        except (TypeError, ValueError):
            continue
        if not score:
            continue
        score.posts += 1
        score.replies += int(item["repliers"])
        if item["repliers"]:
            score.replied += 1
    return list(by_topic.values())


def plan_topics(scores: Sequence[TopicScore], count: int, *, explore_share: float,
                min_posts: int, rng: random.Random | None = None) -> list[TopicScore]:
    """Pick `count` topics: most slots weighted by reply rate, a share chosen
    uniformly so new or quiet topics still get tried. Never the same topic
    twice in a row in the plan; random tiebreaks (no steering defaults)."""
    rng = rng or random.Random()
    pool = list(scores)
    if not pool or count <= 0:
        return []
    known = [s for s in pool if s.posts >= min_posts]
    # Unknown topics are scored at the average so they are neither favoured nor starved.
    average = (sum(s.rate for s in known) / len(known)) if known else 0.5
    weights = {s.topic_id: max(s.rate if s.posts >= min_posts else average, 0.05) for s in pool}
    explore = round(count * max(0.0, min(1.0, explore_share)))
    plan: list[TopicScore] = []
    for index in range(count):
        choices = [s for s in pool if not plan or s.topic_id != plan[-1].topic_id] or pool
        if index >= count - explore:
            plan.append(rng.choice(choices))
        else:
            plan.append(rng.choices(choices, weights=[weights[s.topic_id] for s in choices])[0])
    rng.shuffle(plan)
    return plan


def examples(history: Sequence[dict], *, top: int, weak: int, weak_since: str) -> tuple[list[dict], list[dict]]:
    best = sorted((h for h in history if h["repliers"] >= 2), key=lambda h: h["repliers"], reverse=True)[:top]
    # A zero-reply question only counts as weak once members had time to answer.
    cutoff = (date.today() - timedelta(days=2)).isoformat()
    misses = [h for h in history if h["repliers"] == 0 and weak_since <= (h["date"] or "") <= cutoff][:weak]
    return best, misses


async def recent_rejections(db, limit: int) -> list[dict]:
    async with db._db.execute(
        """SELECT original_text, reason, corrected_text, topic_key
             FROM content_feedback
            WHERE verdict != 'accepted' AND COALESCE(reason, '') != ''
            ORDER BY id DESC LIMIT ?""",
        (int(limit),),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def recent_approved(db, limit: int) -> list[str]:
    """Questions the operator approved lately: the clearest picture of what he wants."""
    async with db._db.execute(
        "SELECT text FROM question_bank WHERE status = 'approved' ORDER BY COALESCE(decided_at, created_at) DESC LIMIT ?",
        (int(limit),),
    ) as cur:
        return [r[0] for r in await cur.fetchall()]


def live_threads(rows: Sequence[dict], *, min_speakers: int, per_thread: int,
                 topic_names: dict[int, str] | None = None) -> list[str]:
    """Recent chat grouped by channel, kept only where several people took part.

    One message, or one person talking to themselves, is not a topic the group cares
    about (operator 2026-12-09: questions latched onto things nobody found interesting).
    """
    threads: dict = {}
    for row in rows:
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        item = threads.setdefault(row.get("thread_id"), {"speakers": set(), "lines": []})
        item["speakers"].add(row.get("sender_name") or "")
        item["lines"].append(text)
    out = []
    ranked = sorted(threads.items(), key=lambda kv: (-len(kv[1]["speakers"]), -len(kv[1]["lines"])))
    for thread_id, item in ranked:
        if len(item["speakers"]) < min_speakers:
            continue
        name = (topic_names or {}).get(thread_id) if thread_id is not None else None
        out.append(f"[{name or thread_id}] ({len(item['speakers'])} / {len(item['lines'])})")
        out += [f"  - {line[:200]}" for line in item["lines"][-per_thread:]]
    return out


def parse_interest(raw: str | None) -> dict[int, tuple[int, str]]:
    """{"scores": [{"id": 0, "score": 1-5, "why": "..."}]} -> {id: (score, why)}."""
    if not raw:
        return {}
    start, end = raw.find("{"), raw.rfind("}")
    try:
        data = json.loads(raw[start:end + 1]) if start >= 0 and end > start else {}
    except (ValueError, TypeError):
        return {}
    out = {}
    for item in data.get("scores") or []:
        try:
            out[int(item["id"])] = (int(item["score"]), str(item.get("why") or ""))
        except (KeyError, TypeError, ValueError):
            continue
    return out


async def interest_filter(candidates: Sequence[dict], *, generate: Callable[[str], Awaitable[str | None]],
                          template: str, community_context: str, approved: Sequence[str],
                          rejections: Sequence[dict], min_score: int) -> tuple[list[dict], list[str]]:
    """Second opinion on one question only: would members who did not see the chat want to answer?

    Fails open (keeps everything) when the call fails; the operator still approves each question.
    """
    if not candidates or not template or min_score <= 0:
        return list(candidates), []
    listing = "\n".join(f"{i}. {c['text']}" for i, c in enumerate(candidates))
    prompt = template.format(
        community_context=community_context.strip(),
        approved="\n".join(f"- {t[:200]}" for t in approved) or "-",
        rejected="\n".join(f"- {r['original_text'][:200]}" for r in rejections) or "-",
        questions=listing,
    )
    scores = parse_interest(await generate(prompt))
    if not scores:
        return list(candidates), ["interest: no usable answer, all kept"]
    kept, log = [], []
    for i, candidate in enumerate(candidates):
        score, why = scores.get(i, (min_score, ""))
        if score >= min_score:
            kept.append(candidate)
        else:
            log.append(f"interest {score}: {candidate['text'][:60]} -> {why[:120]}")
    return kept, log


# -------------------------------------------------------------- generation ---

def build_prompt(*, template: str, community_context: str, rules_block: str, plan: Sequence[TopicScore],
                 topic_names: dict[int, str], best: Sequence[dict], misses: Sequence[dict],
                 rejections: Sequence[dict], avoid: Sequence[str], chat_lines: Sequence[str],
                 count: int, week_label: str, approved: Sequence[str] = ()) -> str:
    """Fill the operator-editable template (config/copy/question_bank.yaml)."""
    def lines(items):
        return "\n".join(items) if items else "-"

    wanted: dict[str, int] = {}
    for item in plan:
        wanted[item.category_key] = wanted.get(item.category_key, 0) + 1
    topics_block = lines(
        f"- {key} ({topic_names.get(next(s.topic_id for s in plan if s.category_key == key), key)}): {n}"
        for key, n in wanted.items()
    )
    best_block = lines(f"- [{h['repliers']}] {h['text']}" for h in best)
    miss_block = lines(f"- {h['text']}" for h in misses)
    reject_block = lines(
        f"- {r['original_text'][:220]}  ⟵ {str(r.get('reason') or '').strip()[:200]}"
        for r in rejections
    )
    avoid_block = lines(f"- {t[:200]}" for t in avoid)
    chat_block = lines(chat_lines)
    return template.format(
        community_context=community_context.strip(), rules=rules_block.strip(), topics=topics_block,
        best=best_block, misses=miss_block, rejections=reject_block, avoid=avoid_block,
        chat=chat_block, count=count, week=week_label,
        approved=lines(f"- {t[:200]}" for t in approved),
    )


def parse_candidates(raw: str | None, allowed_keys: set[str]) -> list[dict]:
    """Accept {"questions":[{"topic","hook","text"}]}; drop anything malformed."""
    payload = (raw or "").strip()
    start, end = payload.find("{"), payload.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        parsed = json.loads(payload[start:end + 1])
    except ValueError:
        return []
    out = []
    for item in (parsed.get("questions") or []) if isinstance(parsed, dict) else []:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get("text") or "").split())
        key = str(item.get("topic") or "").strip()
        if not text or key not in allowed_keys or not any(0x0590 <= ord(ch) <= 0x05FF for ch in text):
            continue
        out.append({"text": text, "category_key": key, "hook": str(item.get("hook") or "").strip()[:300]})
    return out


def filter_candidates(candidates: Sequence[dict], *, avoid: Sequence[str],
                      rejection_for: Callable[[str], str | None],
                      near_duplicate: Callable[[str, list[str]], str | None]) -> tuple[list[dict], list[str]]:
    """Hard rules and repeats, before the (costlier) semantic review."""
    kept: list[dict] = []
    dropped: list[str] = []
    seen = list(avoid)
    for candidate in candidates:
        text = candidate["text"]
        reason = rejection_for(text)
        if not reason:
            twin = near_duplicate(text, seen)
            reason = f"repeat of: {twin[:60]}" if twin else None
        if reason:
            dropped.append(f"{text[:60]} -> {reason}")
            continue
        kept.append(candidate)
        seen.append(text)
    return kept, dropped


def assign_slots(candidates: Sequence[dict], slots: Sequence[tuple[str, str]], plan: Sequence[TopicScore],
                 backups_per_slot: int) -> list[dict]:
    """Give each slot one proposed question (matching the planned topic when
    possible) plus backups; returns rows ready to insert."""
    remaining = list(candidates)
    rows: list[dict] = []
    for index, (slot_date, slot_time) in enumerate(slots):
        wanted = plan[index].category_key if index < len(plan) else None
        picked: list[dict] = []
        for want_match in (True, False):
            for candidate in list(remaining):
                if len(picked) > backups_per_slot:
                    break
                if want_match and candidate["category_key"] != wanted:
                    continue
                picked.append(candidate)
                remaining.remove(candidate)
        for rank, candidate in enumerate(picked):
            rows.append({**candidate, "slot_date": slot_date, "slot_time": slot_time,
                         "status": "proposed" if rank == 0 else "backup"})
    return rows


def week_slots(cfg: dict, today: date) -> list[tuple[str, str]]:
    """Dates of the configured slots in the next Sunday-to-Saturday week."""
    days_to_sunday = (6 - today.weekday()) % 7 or 7
    sunday = today + timedelta(days=days_to_sunday)
    out = []
    for slot in cfg.get("slots") or []:
        try:
            day = int(slot["day"]) % 7
            time_s = str(slot["time"])[:5]
        except (KeyError, TypeError, ValueError):
            continue
        out.append(((sunday + timedelta(days=day)).isoformat(), time_s))
    return sorted(out)


async def generate_batch(db, *, generate: Callable[[str], Awaitable[str | None]],
                         review: Callable[[list[dict]], Awaitable[dict[int, tuple[bool, str]]]],
                         prompt: str, allowed_keys: set[str], avoid: Sequence[str],
                         rejection_for: Callable[[str], str | None],
                         near_duplicate: Callable[[str, list[str]], str | None]) -> tuple[list[dict], list[str]]:
    """One writer call, hard filters, one batch review. Returns (passed, log)."""
    raw = await generate(prompt)
    candidates = parse_candidates(raw, allowed_keys)
    log = [f"writer returned {len(candidates)} usable candidates"]
    if not candidates:
        # Shape problems are invisible otherwise; the answer holds no member data.
        log.append(f"writer raw head: {(raw or '')[:1200]!r}")
    kept, dropped = filter_candidates(candidates, avoid=avoid, rejection_for=rejection_for,
                                      near_duplicate=near_duplicate)
    log += [f"hard: {d}" for d in dropped]
    if not kept:
        return [], log
    batch = [{"id": i, "text": c["text"], "category": c["category_key"], "recent_texts": list(avoid)[:40]}
             for i, c in enumerate(kept)]
    verdicts = await review(batch)
    passed = []
    for i, candidate in enumerate(kept):
        ok, reason = verdicts.get(i, (False, "no verdict"))
        if ok:
            passed.append({**candidate, "review_note": reason[:300]})
        else:
            log.append(f"review: {candidate['text'][:60]} -> {reason[:120]}")
    return passed, log


# ------------------------------------------------------------------- store ---

async def insert_rows(db, batch: str, rows: Sequence[dict], topic_ids: dict[str, int]) -> list[int]:
    ids = []
    for row in rows:
        cur = await db._db.execute(
            """INSERT INTO question_bank (batch, text, category_key, topic_id, hook, slot_date, slot_time,
                                          status, review_note, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (batch, row["text"], row.get("category_key"), topic_ids.get(row.get("category_key") or ""),
             row.get("hook"), row.get("slot_date"), row.get("slot_time"), row["status"],
             row.get("review_note"), _now()),
        )
        ids.append(int(cur.lastrowid))
    await db._db.commit()
    return ids


async def get(db, row_id: int) -> dict | None:
    async with db._db.execute("SELECT * FROM question_bank WHERE id = ?", (int(row_id),)) as cur:
        row = await cur.fetchone()
    return dict(row) if row else None


async def set_status(db, row_id: int, status: str, **fields) -> None:
    assert status in STATES
    fields = {"status": status, "decided_at": _now(), **fields}
    clause = ", ".join(f"{k} = ?" for k in fields)
    await db._db.execute(f"UPDATE question_bank SET {clause} WHERE id = ?", (*fields.values(), int(row_id)))
    await db._db.commit()


def _stems(text: str, cfg: dict) -> set[str]:
    """Content words with the common one-letter Hebrew prefixes taken off, so that
    "במשחק" and "משחק", "הבגדים" and "בגדים" count as the same word."""
    from .freshness import _content_tokens

    prefixes = str(cfg.get("theme_prefixes") or "")
    stop = {str(w) for w in cfg.get("theme_stopwords") or []}
    out = set()
    for token in _content_tokens(text):
        while len(token) > 3 and token[0] in prefixes:
            token = token[1:]
        if token not in stop and len(token) > 1:
            out.add(token)
    return out


def same_theme(text: str, other: str, cfg: dict) -> bool:
    """Two questions on the same subject: they share enough content words."""
    need = int(cfg.get("theme_overlap") or 0)
    return bool(need) and len(_stems(text, cfg) & _stems(other, cfg)) >= need


async def removed_texts(db) -> list[str]:
    """Every question the operator removed or swapped out. None of them, or anything on
    the same subject, may come back (operator 2026-12-09: "if I rejected it, it must not return")."""
    async with db._db.execute("SELECT text FROM question_bank WHERE status IN ('rejected', 'replaced')") as cur:
        return [r[0] for r in await cur.fetchall()]


async def retire_like(db, cfg: dict, texts: Sequence[str]) -> int:
    """Unused spares on the subject of a removed question are retired, never offered."""
    async with db._db.execute("SELECT id, text FROM question_bank WHERE status = 'backup'") as cur:
        spares = [dict(r) for r in await cur.fetchall()]
    retired = 0
    for spare in spares:
        if any(spare["text"] == t or same_theme(spare["text"], t, cfg) for t in texts):
            await set_status(db, spare["id"], "rejected", review_note="retired: same subject as a removed question")
            retired += 1
    return retired


async def _clean_spare(db, cfg: dict, sql: str, params: tuple) -> dict | None:
    """The first spare from `sql` that is not on a removed subject (those are retired on the way)."""
    removed = await removed_texts(db)
    async with db._db.execute(sql, params) as cur:
        candidates = [dict(r) for r in await cur.fetchall()]
    for spare in candidates:
        if any(spare["text"] == t or same_theme(spare["text"], t, cfg) for t in removed):
            await set_status(db, spare["id"], "rejected", review_note="retired: same subject as a removed question")
            continue
        return spare
    return None


async def next_backup(db, row: dict, cfg: dict | None = None) -> dict | None:
    """Same slot first; otherwise any unused backup from the newest batch."""
    return await _clean_spare(
        db, cfg or {},
        """SELECT * FROM question_bank WHERE status = 'backup'
            ORDER BY (slot_date = ? AND slot_time = ?) DESC, (category_key = ?) DESC, id ASC""",
        (row.get("slot_date"), row.get("slot_time"), row.get("category_key")),
    )


async def rows_for_slots(db, statuses: Sequence[str], date_from: str) -> list[dict]:
    marks = ",".join("?" for _ in statuses)
    async with db._db.execute(
        f"SELECT * FROM question_bank WHERE status IN ({marks}) AND slot_date >= ? ORDER BY slot_date, slot_time, id",
        (*statuses, date_from),
    ) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def bank_texts(db) -> list[str]:
    """Every question already in the bank, any state: none of them should be written again."""
    async with db._db.execute("SELECT text FROM question_bank") as cur:
        return [str(r["text"]) for r in await cur.fetchall()]


async def batch_exists_for(db, slot_dates: Sequence[str]) -> bool:
    if not slot_dates:
        return False
    marks = ",".join("?" for _ in slot_dates)
    async with db._db.execute(
        f"SELECT 1 FROM question_bank WHERE slot_date IN ({marks}) AND status IN ('proposed','approved') LIMIT 1",
        tuple(slot_dates),
    ) as cur:
        return await cur.fetchone() is not None


async def whatsapp_pick(db) -> dict | None:
    async with db._db.execute(
        "SELECT * FROM question_bank WHERE status = 'whatsapp' ORDER BY decided_at ASC, id ASC LIMIT 1",
    ) as cur:
        row = await cur.fetchone()
    return dict(row) if row else None


# ----------------------------------------------------------------- actions ---
# One implementation for every surface (Telegram cards, the dashboard review page).
# None of these call a model.

_TZ = ZoneInfo("Asia/Jerusalem")
ACTIONS = ("approve", "edit", "swap", "whatsapp", "botson", "skip", "undo")
# States of a scheduled post that cannot be taken back any more.
OUT_ALREADY = frozenset({"sent"})


async def record_feedback(db, row: dict, verdict: str, *, corrected: str | None = None,
                          reason_key: str | None = None) -> None:
    """Every operator verdict is a learning signal; removals carry a reason so the writer sees them."""
    reason = None
    if reason_key:
        from .copy import load_copy
        reason = load_copy("question_bank", reason_key, default="") or None
    try:
        await db.record_content_feedback(
            source=FEEDBACK_SOURCE, content_type="discussion", original_text=row["text"],
            verdict=verdict, topic_key=row.get("category_key"), corrected_text=corrected, reason=reason,
        )
    except Exception as error:  # noqa: BLE001 - feedback capture must not block the tap
        logger.warning("question bank feedback not stored: %s", error)


async def schedule(db, row: dict, cfg: dict, *, text: str | None = None) -> int:
    """Schedule the question for its slot; returns the scheduled_messages id."""
    body = text or row["text"]
    target = str(cfg.get("target_group") or "main")
    topic = row.get("topic_id") if target == "main" else None
    msg_id = await db.create_scheduled_message(
        body, "discussion", topic, target, row["slot_date"], row["slot_time"], created_by=SOURCE,
    )
    await set_status(db, row["id"], "approved", scheduled_msg_id=msg_id, text=body)
    return msg_id


def slot_times(cfg: dict) -> dict[int, str]:
    """Hebrew weekday (0=Sunday) -> posting time, from the configured slots."""
    times: dict[int, str] = {}
    for slot in cfg.get("slots") or []:
        try:
            times.setdefault(int(slot["day"]) % 7, str(slot["time"])[:5])
        except (KeyError, TypeError, ValueError):
            continue
    return times


async def free_days(db, cfg: dict, today: date, days: int = 14, *,
                    include_skipped: bool = False) -> list[tuple[str, str]]:
    """Slot days from tomorrow that hold no Botson question. A day the operator skipped
    counts as taken for the automatic fill, but he can still put a new question there."""
    times = slot_times(cfg)
    if not times:
        return []
    async with db._db.execute(
        "SELECT DISTINCT slot_date FROM question_bank WHERE slot_date > ? AND status IN "
        + ("('proposed', 'approved')" if include_skipped else "('proposed', 'approved', 'rejected')"),
        (today.isoformat(),),
    ) as cur:
        taken = {r[0] for r in await cur.fetchall()}
    out = []
    for offset in range(1, days + 1):
        day = today + timedelta(days=offset)
        weekday = (day.weekday() + 1) % 7
        if weekday in times and day.isoformat() not in taken:
            out.append((day.isoformat(), times[weekday]))
    return out


async def free_slot(db, cfg: dict, today: date, days: int = 14) -> tuple[str, str] | None:
    """First free slot day from tomorrow."""
    found = await free_days(db, cfg, today, days)
    return found[0] if found else None


async def spare_count(db) -> int:
    async with db._db.execute(
        "SELECT COUNT(*) FROM question_bank WHERE status = 'backup' AND slot_date IS NULL"
    ) as cur:
        return int((await cur.fetchone())[0])


async def fill_day(db, cfg: dict, day: str, today: date) -> dict | None:
    """Put the oldest ready spare on a free day, waiting for approval. None when no spare is left."""
    when = dict(await free_days(db, cfg, today, 60, include_skipped=True)).get(day)
    if not when:
        return None
    spare = await _clean_spare(
        db, cfg, "SELECT * FROM question_bank WHERE status = 'backup' AND slot_date IS NULL ORDER BY id", ())
    if not spare:
        return None
    await set_status(db, int(spare["id"]), "proposed", slot_date=day, slot_time=when)
    return await get(db, int(spare["id"]))


async def add_own(db, cfg: dict, day: str, text: str, category_key: str, topic_ids: dict[str, int],
                  today: date) -> dict | None:
    """The operator's own question for a free day: saved and scheduled at once."""
    body = " ".join(str(text or "").split())
    when = dict(await free_days(db, cfg, today, 60, include_skipped=True)).get(day)
    if not body or not when or category_key not in topic_ids:
        return None
    [row_id] = await insert_rows(db, "own", [{"text": body, "category_key": category_key, "slot_date": day,
                                              "slot_time": when, "status": "proposed"}], topic_ids)
    row = await get(db, row_id)
    await schedule(db, row, cfg)
    return await get(db, row_id)


async def autofill(db, cfg: dict, today: date, requested: int | None = None) -> list[dict]:
    """Fill the coming free days from the ready spares; the operator approves each.

    `requested`: the operator asked for that many questions, so they also go to days he
    skipped, and to later days when the coming ones are full."""
    filled = []
    if requested:
        days = (await free_days(db, cfg, today, 60, include_skipped=True))[:requested]
    else:
        days = await free_days(db, cfg, today, int(cfg.get("fill_ahead_days") or 0))
    for day, _ in days:
        row = await fill_day(db, cfg, day, today)
        if not row:
            break
        filled.append(row)
    return filled


async def fill_whatsapp(db, cfg: dict, today: date) -> list[dict]:
    """Keep Botty's quiet-group stock from running out (operator 2026-12-25): when the approved
    questions plus the ones already waiting (calendar drafts for WhatsApp included) are fewer
    than whatsapp_min_ready, offer ready spares for WhatsApp. Nothing is posted before the
    operator approves it."""
    if not cfg.get("whatsapp_source", True):
        return []
    async with db._db.execute(
        """SELECT (SELECT COUNT(*) FROM question_bank WHERE status IN ('whatsapp', 'wa_proposed'))
                + (SELECT COUNT(*) FROM scheduled_messages WHERE target_group = 'whatsapp'
                    AND status IN ('draft', 'scheduled') AND scheduled_date >= ?)""",
        (today.isoformat(),),
    ) as cur:
        ready = int((await cur.fetchone())[0])
    offered = []
    for _ in range(int(cfg.get("whatsapp_min_ready") or 0) - ready):
        row = await _whatsapp_offer(db, cfg)
        if not row:
            break
        offered.append(row)
    return offered


async def _whatsapp_offer(db, cfg: dict) -> dict | None:
    spare = await _clean_spare(
        db, cfg, "SELECT * FROM question_bank WHERE status = 'backup' AND slot_date IS NULL ORDER BY id", ())
    if not spare:
        return None
    await set_status(db, spare["id"], "wa_proposed")
    return await get(db, spare["id"])


async def _act_whatsapp_offer(db, row: dict, action: str, cfg: dict, text: str | None) -> dict:
    """The operator's decision on a question offered for WhatsApp."""
    row_id = row["id"]
    if action in {"approve", "edit"}:
        body = " ".join(str(text or "").split()) if action == "edit" else row["text"]
        if not body:
            return {"ok": False, "error": "empty", "row": row}
        await set_status(db, row_id, "whatsapp", text=body)
        if action == "edit":
            await record_feedback(db, row, "accepted_after_edit", corrected=body)
        else:
            await record_feedback(db, row, "accepted")
        return {"ok": True, "row": await get(db, row_id)}
    if action in {"swap", "skip"}:
        swap = action == "swap"
        await set_status(db, row_id, "replaced" if swap else "rejected", review_note="removed from WhatsApp by operator")
        await record_feedback(db, row, "rejected", reason_key="feedback_swapped" if swap else "feedback_removed")
        await retire_like(db, cfg, [row["text"]])
        return {"ok": True, "row": await get(db, row_id),
                "replacement": await _whatsapp_offer(db, cfg) if swap else None}
    return {"ok": False, "error": "not_open", "row": row}


async def _backup_into_slot(db, row: dict, cfg: dict | None = None) -> dict | None:
    backup = await next_backup(db, row, cfg)
    if not backup:
        return None
    await set_status(db, backup["id"], "proposed", slot_date=row["slot_date"], slot_time=row["slot_time"])
    return await get(db, backup["id"])


def slot_passed(row: dict) -> bool:
    """True when the question's hour is over (or a minute away): the dispatcher would drop it as stale."""
    try:
        due = datetime.fromisoformat(f"{row['slot_date']}T{str(row['slot_time'])[:5]}").replace(tzinfo=_TZ)
    except (KeyError, TypeError, ValueError):
        return False
    return due < datetime.now(_TZ) + timedelta(minutes=2)


async def act(db, row_id: int, action: str, cfg: dict, *, text: str | None = None) -> dict:
    """Apply one review action. Returns {"ok", "row", "replacement"?, "spare"?, "moved"?, "error"?}."""
    row = await get(db, row_id)
    if not row or action not in ACTIONS:
        return {"ok": False, "error": "unknown"}
    if row["status"] == "wa_proposed":
        return await _act_whatsapp_offer(db, row, action, cfg, text)
    if action == "whatsapp" and row["status"] == "backup" and not row.get("slot_date"):
        await set_status(db, row_id, "whatsapp")
        await record_feedback(db, row, "accepted")
        return {"ok": True, "row": await get(db, row_id), "spare": True}
    if action == "botson" and row["status"] == "backup" and not row.get("slot_date"):
        when = await free_slot(db, cfg, date.today())
        if not when:
            return {"ok": False, "error": "no_free_day", "row": row}
        await set_status(db, row_id, "proposed", slot_date=when[0], slot_time=when[1])
        return {"ok": True, "row": await get(db, row_id)}
    if action == "undo" and row["status"] == "whatsapp":
        # Not posted yet: back to the pool, Botty will not get it.
        await set_status(db, row_id, "backup", slot_date=None, slot_time=None)
        return {"ok": True, "row": await get(db, row_id)}
    if action in {"undo", "skip"} and row["status"] == "approved" and row.get("scheduled_msg_id"):
        # A page that stayed open: the post may have gone out meanwhile, and that cannot be taken back.
        post = await db.get_scheduled_message(int(row["scheduled_msg_id"]))
        if post and post["status"] in OUT_ALREADY:
            return {"ok": False, "error": "already_sent", "row": row}
    if action == "undo":
        if row["status"] == "approved" and row.get("scheduled_msg_id"):
            await db.update_scheduled_message(int(row["scheduled_msg_id"]), status="cancelled")
        if row["status"] in {"approved", "rejected"} and row.get("slot_date"):
            await set_status(db, row_id, "proposed", scheduled_msg_id=None)
        return {"ok": True, "row": await get(db, row_id)}
    if action == "skip" and row["status"] == "approved":
        # Cancel an approved question: its scheduled post is cancelled too.
        if row.get("scheduled_msg_id"):
            await db.update_scheduled_message(int(row["scheduled_msg_id"]), status="cancelled")
        await set_status(db, row_id, "rejected", review_note="cancelled by operator")
        return {"ok": True, "row": await get(db, row_id)}
    if row["status"] != "proposed":
        return {"ok": False, "error": "not_open", "row": row}
    if action in {"approve", "edit"} and slot_passed(row):
        # Its hour is over. It takes the next free day and waits there: nobody approved that time yet.
        body = " ".join(str(text or "").split()) if action == "edit" else row["text"]
        if not body:
            return {"ok": False, "error": "empty", "row": row}
        when = await free_slot(db, cfg, datetime.now(_TZ).date())
        if not when:
            return {"ok": False, "error": "no_free_day", "row": row}
        await set_status(db, row_id, "proposed", slot_date=when[0], slot_time=when[1], text=body)
        return {"ok": True, "row": await get(db, row_id), "moved": when}
    if action == "approve":
        await schedule(db, row, cfg)
        await record_feedback(db, row, "accepted")
    elif action == "edit":
        body = " ".join(str(text or "").split())
        if not body:
            return {"ok": False, "error": "empty", "row": row}
        await schedule(db, row, cfg, text=body)
        await record_feedback(db, row, "accepted_after_edit", corrected=body)
    elif action == "skip":
        await set_status(db, row_id, "rejected", review_note="slot skipped by operator")
        await record_feedback(db, row, "rejected", reason_key="feedback_removed")
        await retire_like(db, cfg, [row["text"]])
    else:  # swap / whatsapp: the slot takes the next ready backup
        if action == "swap":
            await set_status(db, row_id, "replaced")
            await record_feedback(db, row, "rejected", reason_key="feedback_swapped")
            await retire_like(db, cfg, [row["text"]])
        else:
            await set_status(db, row_id, "whatsapp")
            await record_feedback(db, row, "accepted")
        return {"ok": True, "row": await get(db, row_id), "replacement": await _backup_into_slot(db, row, cfg)}
    return {"ok": True, "row": await get(db, row_id)}


async def review_view(db, today: str) -> dict:
    """What the review page shows: each upcoming slot with its current question, and the spares."""
    async with db._db.execute(
        """SELECT * FROM question_bank
            WHERE (slot_date >= ? AND status IN ('proposed', 'approved', 'rejected', 'backup'))
               OR (slot_date IS NULL AND status IN ('backup', 'whatsapp'))
            ORDER BY slot_date, slot_time, id""",
        (today,),
    ) as cur:
        rows = [dict(r) for r in await cur.fetchall()]
    slots: dict[tuple[str, str], dict] = {}
    spares = []
    for row in rows:
        if not row.get("slot_date"):
            spares.append(row)
            continue
        slot = slots.setdefault((row["slot_date"], row["slot_time"]), {
            "date": row["slot_date"], "time": row["slot_time"], "current": None, "backups": 0,
        })
        if row["status"] == "backup":
            slot["backups"] += 1
        elif slot["current"] is None or row["status"] in {"proposed", "approved"}:
            slot["current"] = row
    shown = [s for s in slots.values() if s["current"]]
    return {
        "slots": shown,
        "waiting": sum(1 for s in shown if s["current"]["status"] == "proposed"),
        "pool": [r for r in spares if r["status"] == "backup"],
        "botti": [r for r in spares if r["status"] == "whatsapp"],
        "spares": spares,
    }
