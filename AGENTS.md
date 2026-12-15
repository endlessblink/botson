# Agent Notes

## Bot visual-verification requirement

For bot dashboards, WAHA sessions, QR/barcode pairing, and runtime recovery,
visual verification of the real authenticated dashboard or runtime is mandatory
before claiming success or directing the operator to scan. API, container, and
health checks are supporting evidence only; if visual access is unavailable,
report the result as unverified.

## ⚠ DESIGN PRINCIPLE — Abstraction over enumeration (rules are SYNTHESES, not quotes)

A rule is an abstraction over a pattern. If a "learned rule" contains a direct quote of rejected text, you have built memorization, not learning. The file grows; the bot does not get smarter. **Required path:** `_llm_abstract_rules` (LLM synthesis). **Forbidden path:** deterministic concat with verbatim draft quotes — the deleted `_summarize_feedback_to_guidance` function. Do not resurrect it as a fallback. When the LLM is unavailable, leave the rule unwritten and surface a retry banner. Guardian test `tests/test_no_verbatim_quotes_in_rules.py` enforces — >40-char verbatim substring fails CI. **Source:** operator pushback 2026-05-16: *"this is the 100th time we went in the same loophole."* See CLAUDE.md for full context.

## ⚠ DESIGN PRINCIPLE — Autonomous learning, not operator-as-rule-author

The operator (Noam) wants dynamic learning from feedback signals — NOT to manually propose rules one-by-one. Default behavior on any operator-action (rejection / score=1 / deny+reason): the system auto-extracts a rule and persists it. Operator's role is *correct after the fact* (one-click undo), not *approve before the fact*.

**Don't build:** promote-now checkboxes, N=K silent-threshold banners that wait, manual diff-review UIs, any flow whose default is "wait for the operator to formalize the rule."

**Do build:** auto-promote substantive rejections (>15 chars reason OR corrected_text OR English-mixed Hebrew commentary), visible toast after, one-click undo. Reversibility (not gate-keeping) addresses the research's "silent rule install" concern.

**Why:** the operator explicitly said this multiple times on 2026-05-16. Research consensus on operator-approved writes is for massive-scale RLHF — for single-operator product, the operator IS ground truth, and auto-learn with undo is the right tradeoff. See CLAUDE.md for full rationale.

## Canonical operator preferences

**Single source of truth for operator-learned preferences: `config/operator_prefs.md`** (T-181, 2026-05-16).

- Cross-tool: symlinked from `~/.codex/skills/noam-personal-preferences/SKILL.md` and `~/.claude/skills/noam-personal-preferences/SKILL.md`. Same file, three discovery paths.
- The bot's prompt builder reads the `### Hebrew content rules` section on every generation via `_read_operator_prefs_hebrew_section()` (60-second mtime cache). Endpoint: `GET /api/operator-prefs/hebrew`.
- Write paths (all HITL — no silent auto-promote):
  - `/teach-bot` skill (chat-driven, persists one rule with citation)
  - Dashboard proposal banner at N≥5 new content_feedback rows → `POST /api/operator-prefs/apply-proposal`
  - Direct markdown edit of the file
- Remove paths: `/untrain-bot <substring>` skill or `POST /api/operator-prefs/untrain`.

## Required Botson content preflight

Read `docs/botson-task-routing.md` before selecting work on every Botson task.
Before drafting, evaluating, or recommending Botson-facing content, read `config/operator_prefs.md` and `config/question_quality.md`; check the relevant current good and bad anchors and recent feedback instead of relying on memory or generic engagement patterns. Apply the operator's learned quality bar: Botson supplies the concrete topic/activity, and easy participation is not enough unless the hook is genuinely interesting and relevant to this group. Never replace an interesting prompt with generic small talk, forced humor, or a request that members invent the content. If no idea meets the bar, do not manufacture filler. Before replying to group members, inspect the available recent community context for the correct topic and conversational thread; say plainly when deleted or expired messages are unavailable rather than claiming to have reviewed them. Persist substantive operator corrections as abstract rules in `config/operator_prefs.md`, without reproducing rejected copy verbatim.

**Read the real chat before any group-content proposal.** Fetch `GET /api/agent/community/messages` (private bearer token, read on the VPS so the token never leaves it) and base every draft on those messages, not on the schedule or activity log. Agent content mutations are mechanically refused without the fresh `context_receipt` from that read (see `docs/agent-api.md`). If the feed is unreachable, say chat context is unverified and do not propose copy. Show exact text and destination topic for approval before anything is scheduled or sent.

Before choosing Botson work, apply the **task-selection order** in `config/operator_prefs.md` and `docs/botson-task-routing.md`. The user's latest correction overrides an earlier interpretation; “next” means the earliest outstanding outcome in the user's stated order. If the requested outcome is a live group activity for today, inspect production schedule and topic, prepare one high-quality candidate, and show its exact text for approval before starting unrelated backend work. After a scope correction, stop the mistaken branch and handle the corrected outcome first. In the response, answer the requested outcome before reporting implementation details. Add `tests/test_botson_task_selection_policy.py` whenever this guard changes.
- Hard rules (immutable spec) remain in `config/question_quality.md` and are NOT touched by this loop. Runtime configs (schedule, toggles, routing) remain in `config/settings.yaml` and friends.
- If you find a rule restated in another file (CLAUDE.md, a skill, a SQLite column), that's a duplicate — `config/operator_prefs.md` wins.
- Plan & sources: `~/.claude/plans/i-need-to-understand-elegant-goblet.md`.

## Hermes Feedback Ingestion

- When the user asks to "ingest Hermes feedback", "apply Hermes digests", "make Hermes learning real", or similar, treat it as a concrete implementation task, not a discussion.
- Read structured digests from `quality_feedback/hermes/*.yaml` first. If none exist, inspect Hermes Botson references under `~/.hermes/skills/software-development/*botson*/references/` and the current repo diff for already-exported feedback.
- Promote only reviewable, concrete learnings into bot-owned artifacts: `config/question_quality.md` for prompt guidance, `config/freshness.yaml` for runtime rejection fragments, `config/facts.yaml` / `config/discussions.yaml` for curated content, and tests that prove enforcement.
- Do not wire Hermes directly into production runtime or let it auto-deploy learned content. Hermes produces candidate learnings; Botson consumes versioned config/content/tests after review.
- For every promoted bad-output example, add or update at least one regression test (`tests/test_digest_quality_consolidation.py`, `tests/test_quality_gate.py`, `tests/test_facts_pool.py`, or the closest focused suite).
- Before claiming the learning is active, run focused tests and state whether it is local-only, committed, pushed, deployed, and production-verified.

## Planner AI Populate

- Treat the Planner Populate buttons as a production-critical flow. The user verifies on the VPS dashboard, not local-only screenshots.
- Preserve the modal confirmation invariant: `/api/weekplan/ai-suggest` must write nothing, and `/api/weekplan/ai-suggest-commit` must insert only checked suggestions.
- Do not narrow Populate back to discussion-only. The suggest engine should return a configurable mix across morning, evening, discussion, trivia, emoji, facts, free games, weekly roundup, and weekly leaderboard when those types are configured, enabled, routable, and free.
- Do not hardcode days, times, topic IDs, trivia defaults, warm-up offsets, or content caps in Python. Use `config/settings.yaml`, `topics.discussions`, and `bot_message_routing`.
- Do not hardcode content themes, categories, media types, demo copy, or pool subjects anywhere in backend or templates. This includes hidden fallbacks like Israel trivia, movie/TV emoji themes, first-item facts, or placeholder text that looks like final sendable content. Empty means neutral/general; configured/pinned payloads decide what is sent.
- **Defaults that steer outcomes count as hardcoding too.** `value="ישראל"` on a form, sort-by-pool-size when the largest pool correlates with one topic, `media_types=["movie","tv"]` fallback in emoji schedule — all rejected. Defaults must be blank, random, or operator-configured. Use random tiebreaks (`random.random()`) instead of deterministic ones.
- **Verify before claiming "all X cleaned".** Never report a category-of-fix done without grepping the full codebase. If scope is uncertain, say "fixed the instances I found" with an explicit search list. Premature completion claims are treated as overclaim.
- Any executable/internal Populate row (`trivia_round`, `emoji_puzzle`, facts, free games, weekly summaries/leaderboards, and future executable types) must be previewable before approval. If the runtime will pick a specific item later, the suggestion must pin that item in `poll_options` so the preview and sent content match.
- Day-level Populate intentionally ignores `schedule.*.days`; it uses configured times only and lets the admin approve or reject the suggested mix.
- Never suggest rows for times that have already passed on the server clock. Week-level Populate must skip earlier dates in the current week and earlier times today.
- Emoji Night Populate must suggest an announcement row before the executable game row. The announcement lead, human subject label, and allowed pool media types are admin-configurable in `schedule.emoji_puzzle`; the `emoji_puzzle` row must carry the same payload in `poll_options` so runtime filtering matches the modal.
- **Warm-up RSVP system (60-min pre-game gate):** trivia and Emoji Night announcements use `message_type="trivia_warmup_rsvp"` so calendar dispatch attaches an inline "🙋 אני בפנים" button (callback `trivint_<scheduled_msg_id>`). The handler at `bot/handlers/trivia_interest.py` writes to `trivia_interest_responses(scheduled_msg_id, user_id)` and fires a confirmation when the threshold is reached. Confirmation copy uses `poll_options.activity_label` so it works for any activity (trivia, emoji night, future types). Default lead time `trivia.populate_defaults.warmup_offset_min: 60` (was 35); `warmup_reminder_offset_min: 20` is a settings placeholder for T-126 (second reminder) — not yet wired.
- **Distinct from the in-game ready gate:** the warm-up RSVP fires ~60 min before the game on a `trivia_warmup_rsvp` row in topic 341. The pre-roll ready button (`trivready` callback) on the trivia_round announcement is a separate mechanism. Don't conflate them. Open follow-up T-127 will connect them (cancel game if warm-up RSVP < `min_ready_players`).
- Open RSVP follow-ups in `MASTER_PLAN.md`: **T-125** (RSVP buttons on remaining activity types + global toggle), **T-126** (second warm-up reminder; skip if threshold met), **T-127** (cancel game at fire time if no signups).
- Before claiming this flow works, run `PYTHONPATH=. uv run pytest tests/test_planner_coercion_and_chips.py tests/test_digest_quality_consolidation.py tests/test_calendar_scheduled_games.py -q` and a stubbed suggest flow equivalent to `/tmp/e2e_suggest.py`.
- Push only after showing/understanding the diff. Deploy only after explicit deploy approval.

## No Hardcoded User-Facing Content (HARD RULE)

Every Hebrew string a user sees, every magic number that shapes UX, every fallback must be sourced from a config file the operator can edit. Code carries no user-visible Hebrew except as an explicit `[copy missing]`-style placeholder for graceful degradation when the config key is absent.

**Forbidden in production code (`bot/handlers/**`, `bot/utils/**`, `bot/scheduler/**`, `dashboard/app.py`, `dashboard/templates/**`):**
- Hebrew string literals not passed through a config-read helper or `# noqa: hardcoded-content (reason)`'d.
- Hardcoded `chat_id=-100…` or `message_thread_id=<int>` literals (route through `bot_message_routing` or env).
- Hardcoded LLM-prompt thresholds (`עד 140 תווים`, `1-3 שורות`, `5-8` generation counts) — must come from `config/settings.yaml:llm.prompt_rules.*`.
- Module-level `_DEFAULT_*` / `_FALLBACK_*` constants holding user-facing Hebrew.
- `[internal:*]` placeholder strings stored in `scheduled_messages.text`.
- English mid-Hebrew prompt strings, English admin-DM tags, English image-prompt mood/instruction strings.
- `selected` attribute on `<option>` defaults that bias content choice without an `{% if %}` operator-state gate.

**Where things live:**
- `config/settings.yaml` — UX thresholds, gamification, schedule, LLM prompt rules, `bot.community_context`, `copy.*` namespace.
- `config/copy/*.yaml` — long-form templates (welcome, events, etc.) when settings.yaml gets too dense.
- `config/freshness.yaml` — content-validation rejection fragments (canonical ban list shared with the guardian test).
- `bot_message_routing` table — chat/topic ids per handler.
- Env vars — secrets, model versions, API endpoints.

**Enforcement:**
- `tests/test_no_hardcoded_content.py` — guardian test runs the full pattern set. Failures list every offending file:line. The test is the live spec.
- `scripts/deploy.sh` — runs the guardian as a pre-deploy step. Regressions block deploy unless explicitly bypassed (`SKIP_HARDCODED_GUARDIAN=1 ./deploy.sh`, audit-logged).
- `scripts/pre-commit.sample` — optional pre-commit hook (advisory until guardian fully green, then blocking).
- Saved feedback memory `feedback_hardcoded_content_enforcement.md` — flags this rule for every future Claude session.

**Reading user-facing copy from code**: use `bot.utils.copy.load_copy(namespace, key, **fmt)` — never read `settings["copy"]` directly in handler code. The helper centralizes the missing-key warning and the placeholder fallback.

**Escape hatch**: `# noqa: hardcoded-content (specific reason)` on the offending line. The reason is non-empty and audit-able. Use sparingly — preferably never in handler code.

**Cross-references**: this rule consolidates and supersedes the narrower memories `feedback_no_hardcoded_slot_config.md` (slot config), `feedback_no_content_bias.md` (defaults bias), `feedback_no_default_toggles.md` (toggle bloat), `feedback_verify_before_claiming_done.md` (incomplete audits). Those remain as historical context; this section is the active rule.

<!-- watchpost-claiming:start (written by wp-agent-setup from Watchpost docs/agent-rules/claiming.md; change it there) -->
## Taking work from Watchpost (Noam 15.12.2026)

Any agent (Claude, Codex, anything) may be told "take a free Watchpost task here, do it, open a PR". Several agents may
work on this repo at once; these rules keep them from colliding.

- Take a task only with `wp-task next --project <this repo>` (a named one: `wp-task claim --project <repo> --id <ID>`).
  Exit 0: it is yours. 3: someone else holds it, take another. 5: nothing free, stop. 4: Watchpost did not answer,
  do not start.
- You are one session, named `<tool>:<session id>`. `wp-task whoami` shows the name; if it has none, pick one once
  (for example `codex:` and 8 random letters) and pass `--agent <name>` on every call.
- Work only in the worktree and branch that `next`/`claim` printed (its `start:` line makes them), never in the main
  checkout.
- Renew while you work: `wp-task touch --project <repo> --id <ID>` at least every 10 minutes. A lease runs out after
  30 minutes; then another agent may take the task and your token stops working.
- The pull request body must hold the line `next`/`claim` printed: `Watchpost: <project>#<ID> gen <n>`. Without it,
  or after your lease passed to someone else, Assembly Line does not merge.
- Never merge, and never push to main or master. Assembly Line merges; the task closes when its change is live.
- When you stop before the end (stuck, out of tokens, session ending), give it back with where it stands:
  `wp-task release --project <repo> --id <ID> --note "<state of the work>"` (or `wp-task handoff ... --reason stuck`).
  The next agent that calls `next` gets the task with your note.
<!-- watchpost-claiming:end -->
