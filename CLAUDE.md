# Robotnik (Botson) — Project Directives

## ⚠ DESIGN PRINCIPLE — Abstraction over enumeration (rules are SYNTHESES, not quotes)

**A rule is an abstraction over a pattern. If a "learned rule" contains a direct quote of rejected text (e.g., `אל תייצרו טקסט בסגנון: "..."`), you have built memorization, not learning. The file grows; the bot does not get smarter.**

**Required path:** LLM synthesis (`_llm_abstract_rules` in `dashboard/app.py`). The LLM sees the rejections + reasons and outputs 2–5 abstract Hebrew directives that cluster related rejections into named patterns.

**Forbidden path:** mechanical string concatenation that lists rejection reasons + quotes the bad draft text verbatim. The `_summarize_feedback_to_guidance` deterministic function was DELETED on 2026-05-16 for this reason. **Do not bring it back, even as a fallback.** When the LLM is unavailable, leave the rule unwritten and surface a retry banner. Silent fallback to mechanical concat is exactly what shipped the same anti-pattern three times in this session.

A guardian test (`tests/test_no_verbatim_quotes_in_rules.py`) makes the wrong pattern undeployable: any auto-learned rule containing >40 consecutive characters from an input draft fails CI.

**Source:** Operator pushback 2026-05-16, on commit `30b563c`: _"this is the 100th time we went in the same loophole. how do we avoid it? this shouldn't ever happen if you would have followed the direction we already established."_ My default reach was "deterministic = safe, LLM = risky." For a learning system that is **backwards**. Mechanical = wrong. LLM synthesis = correct.

## ⚠ DESIGN PRINCIPLE — Autonomous learning, not operator-as-rule-author

**The operator (Noam) wants the system to learn dynamically from feedback signals — NOT to manually propose rules one by one.** When you see an operator-action (rejection, score=1, deny+reason), the default behavior is: the system auto-extracts a rule and persists it. The operator's role is to _correct after the fact_ (one-click undo), not to _approve before the fact_.

**Anti-patterns — do NOT build these:**

- "Promote-now" checkboxes that require explicit opt-in for each rule (Gap 2 v1, 2026-05-16 — reverted).
- N=K silent-threshold banners that wait for K rejections before proposing.
- Manual diff-review UIs the operator must click through.
- Any flow whose default is "wait for the operator to formalize the rule."

**Correct patterns:**

- Auto-promote every substantive rejection (>15 chars of reason text, OR has corrected_text, OR English-mixed Hebrew commentary).
- Show a visible toast/audit after the write — visibility ≠ approval.
- Provide one-click undo on every auto-learned rule.
- Reversibility (not gate-keeping) is what addresses the research's "silent rule install" concern.

**Why this matters:** the operator explicitly said this multiple times in the 2026-05-16 unification session. The research consensus on operator-approved rule writes was applied too rigidly — it's for massive-scale RLHF, not single-operator product. For a one-operator preference loop, the operator IS the ground truth; auto-learn with undo is the right tradeoff.

If you find yourself adding a "should the operator click to confirm?" gate to any preference-learning surface, stop and re-read this section. The answer is: no, just learn, and let them undo.

## Canonical operator preferences (single source of truth)

**Learned soft rules for Hebrew-content generation live in `config/operator_prefs.md`** — symlinked to `~/.codex/skills/noam-personal-preferences/SKILL.md` and `~/.claude/skills/noam-personal-preferences/SKILL.md` so every agent (Claude Code, Codex, OpenCode, Botson dashboard) reads from the same file.

- The bot's prompt builder fetches the `### Hebrew content rules` section on every generation (60-second mtime cache). Endpoint: `GET /api/operator-prefs/hebrew`.
- Writes are explicit / HITL: `/teach-bot` skill in chat, or the dashboard proposal banner (≥5 rejections → operator clicks approve), or direct markdown edit. No silent auto-promotion.
- Removals: `/untrain-bot <substring>` skill or `POST /api/operator-prefs/untrain`.
- `config/question_quality.md` remains the immutable hard-rule spec. `config/operator_prefs.md` is the evolving soft-rule layer learned from feedback.
- Plan & research sources: `~/.claude/plans/i-need-to-understand-elegant-goblet.md`.

### ⚠ The live prefs file is `data/operator_prefs.md`, not the git-tracked one (2026-07-25)

`deploy.sh` runs `git reset --hard origin/main`. Anything the runtime writes into a **tracked** file is discarded on the next deploy — which is exactly what happened to the learning loop between 2026-05-18 and 2026-07-25: rules were extracted, written, and silently wiped, so ~2 months of rejections taught the bot nothing.

- **Live store:** `data/operator_prefs.md` (gitignored). All reads and writes go through `bot/utils/prefs_store.py:runtime_prefs_path()`.
- **Baseline:** `config/operator_prefs.md` stays tracked — it is the hand-authored seed and the cross-tool skill symlink target. On startup, baseline bullets missing from the live file are appended (additive merge), so a committed hand-edit still reaches production.
- **Removals** via `untrain` are tombstoned in `data/operator_prefs_removed.json` so the merge can't resurrect them.
- **Never** point a runtime writer at a path under `config/`. Guardian: `tests/test_prefs_deploy_durability.py`.

### ⚠ Every generation path must inject the learned rules

The materializer (`bot/scheduler/materializer.py`) writes the daily morning / evening / discussion rows — most of what the group actually reads. Until 2026-07-25 it injected `question_quality.md` and the ⭐/🚫 anchors but **not** the learned `### Hebrew content rules`, so operator rejections only steered the planner's one-off generations.

- Use `bot/utils/operator_anchors.py:render_learned_rules_block()` — the one bot-side reader — in every prompt builder. Rules go **before** the anchor examples.
- Rule lists are capped by `settings.learning.max_hebrew_rules` (default 40). Over the cap, an LLM consolidation pass merges overlapping directives down to ~60%. If that call fails, the full list is kept — **never truncate rules mechanically** (same reasoning as the "abstraction over enumeration" principle above).
- Guardian: `tests/test_learned_rules_in_bulk_fill.py`, `tests/test_rule_consolidation.py`.

## Dashboard Parity Rule

**Every bot capability that exists as a Telegram slash command MUST have a dashboard equivalent.**

The dashboard is the primary control interface. Users should never need to use Telegram commands to manage the bot. When adding any new bot feature:

1. Add the Telegram command handler (for in-group use)
2. Add the dashboard UI for the same action (for admin management)
3. Both must use the same underlying logic/database

### Command → Dashboard Mapping

| Command           | Dashboard Location                          | Status                 |
| ----------------- | ------------------------------------------- | ---------------------- |
| `/level`          | Levels page — leaderboard table             | Done                   |
| `/leaderboard`    | Levels page — full leaderboard              | Done                   |
| `/resetlevels`    | Levels page — reset button                  | Done                   |
| `/streak`         | Levels/Members page — streak column         | TODO (T-069)           |
| `/stats`          | Overview/Health page — stats cards          | TODO (T-071)           |
| `/whitelist`      | Spam page — whitelist textarea              | Partial (T-070)        |
| `/event`          | Events page — create form                   | Partial (T-072)        |
| `/events`         | Events page — events table                  | Done                   |
| `/trivia`         | Trivia page — start button                  | TODO (T-067)           |
| `/triviascore`    | Trivia page — leaderboard                   | Done                   |
| `/triviatop`      | Trivia page — leaderboard                   | Done                   |
| Send message      | Health page — send test                     | TODO (T-064)           |
| Morning prompt    | Prompts page — send now                     | TODO (T-065)           |
| Discussion prompt | Prompts page — send now                     | TODO (T-066)           |
| Weekly roundup    | Prompts page — send now                     | TODO (T-073)           |
| Topic routing     | Moderation page — observation stats + rules | Phase 0 (observe-only) |

### Dashboard-Only Features (no Telegram equivalent needed)

- Schedule configuration (times, days, topics)
- Feature toggles (on/off per feature)
- Prompt pool management (AI generate, preview)
- Spam pattern management
- Activity log viewer
- Bot health monitoring
- Config reload / bot restart

## Dashboard UI Change Guardrails

- **Disambiguate repeated UI names before editing.** In this dashboard, terms like "sidebar", "drawer", "panel", "planner", "review", and "schedule" can refer to multiple visible surfaces. Before changing UI for any ambiguous term, inspect the relevant templates/routes and confirm the exact target in one sentence, e.g. "I am changing the global dashboard sidebar in `base.html`, not the planner create drawer." If the target is still unclear, ask one short question before editing.
- **Global navigation lives in `dashboard/templates/base.html`.** The planner create side panel lives in `dashboard/templates/planner.html` and should be called the "planner drawer" or "create drawer", not the sidebar. Do not modify the planner drawer when the request is about the dashboard sidebar/navigation unless explicitly asked.
- **Preserve compactness unless the user asks for expansion.** The dashboard navigation should stay dense and scannable. Prefer grouping, ordering, and label clarity over larger cards, long descriptions, or extra vertical spacing.
- **Visually validate navigation changes before deploy.** For dashboard/sidebar/nav changes, run a headless Playwright CLI check or screenshot against the local dashboard before committing/deploying. Validate the intended labels are visible and the active route is highlighted.

## Trivia Round Scheduling

When scheduling a trivia game, follow these rules — they exist because the calendar listing must be honest about what will fire.

- **Every trivia game gets its own row** with `message_type='trivia_round'` and a `poll_options` payload like `{"pre_roll_s":30, "theme_label":"<תיוג>", "categories":["<קטגוריה>"], "question_count":5}`. Never hide a game inside a `discussion`-typed announcement and rely on the text-coercion fallback in `bot/handlers/calendar.py:_coerce_due_game_row` / `dashboard/app.py:_coerce_game_message_fields` — coercion is a safety net, not the convention.
- **Warm-up announcement runs at least 30 minutes before kickoff** (35 min is the default). Anything closer is too late. Warm-up text should contain `בעוד` or `מתחממים` so it stays a `discussion` and is not mistaken for a launcher.
- **No theme channel? Both rows live in `botson_corner` (topic 4037).** Only set a teaser in a different topic when a theme channel actually matches (e.g., movies trivia → teaser in topic 54). For music there is no dedicated channel today, so warm-up + game both stay in botson_corner.
- **Edit prod via the dashboard, never via SSH+SQL.** Calendar API is `GET/POST/PUT/DELETE /api/calendar`. To check the live schedule without SSH, fetch `GET /api/calendar?start=YYYY-MM-DD&end=YYYY-MM-DD` (currently requires session auth; a read-only token is on the TODO list).

## Schedule & Content Rules

- When updating the bot's schedule or weekly plan, **always update `pages/week-plan.html`** to reflect the changes.
- **Content review runs through the AskUserQuestion tool (HARD RULE, operator 2026-10-03; supersedes the old "/review page only" rule).** Anything Hebrew or user-facing that needs Noam's approval — discussion questions, riddles, polls, announcements, quality discussions — is shown with AskUserQuestion so he sees each item and answers it there. Never in plain chat text, never as a table in the terminal, never as the only copy on a dashboard page or artifact. See "Content review workflow" below.
- **Project layout:** `docs/` contains markdown documentation only. Hand-built HTML snapshots/visualizations (week plan, activity reports, message previews) live in `pages/`.
- Anti-spam runs in `dry_run` mode by default — detect and log only, no deletions.
- **Topic routing** (off-topic detection) runs in Phase 0 `observe` mode — classifies messages against `config/topic_rules.yaml` and logs to `topic_observations` table, no user-visible action. Controlled via `topic_routing: {enabled, mode}` in `settings.yaml` and the `/moderation` dashboard page.

## Content review workflow (HARD RULE — operator 2026-10-03)

Noam was frustrated that agents kept falling back to their defaults. Follow this every time, without being reminded:

1. **Walk the week day by day, in calendar order, starting from today.** One day per step. For each day show what is already set, then ask about the open slots. Do not dump the whole week, do not reorder, do not skip days.
2. **One item per AskUserQuestion, and the actual post text IS the question text.** Options: approve / change the wording / replace / skip. Never ask the same question twice, never re-ask what he already answered, never put the real content only in a preview.
3. **Riddles: never show the answer, the reveal text, or any hint of it.** He wants to play. Image + question + options only.
4. **Nothing is drafted or scheduled before he approves it in the tool.** Approved items are then scheduled; the server's quality review can still reject (it did for a repeated-idea question). Report that and ask for a replacement. Do not blindly retry or reword to get past it.
5. **Quality bar from his own words:** blocked questions were generic filler, forced or copywriter tone, or too much effort/too hard to answer. A good one has a concrete anchor, is fresh from what the group is actually saying (read the real chat feed first), has a real angle, and takes a one-word answer. If no strong idea exists for a slot, bring a few candidates (one AskUserQuestion), do not fill it with filler.
5a. **Don't recycle the group's own words, and don't revive finished threads** (operator 2026-10-03). Never copy a phrase or joke that was said in another channel one to one, and never build a post on a conversation that has already ended with nothing left to add. Use a topic only if it is still live; borrow the subject, not the sentence.
5b. **Volume: at least 4 content slots every day** (operator 2026-10-03). A riddle (poll + reveal) is one slot; the daily digest and free-games post don't count. Count per day before and after planning, show the count, and fill the gap with a mix of riddles, questions, polls and games. Never pad with filler to reach the number.
6. **Learn from every answer.** When he approves, rejects or rewrites something, fold the lesson into the learned Hebrew rules in the same session (`/teach-bot`, as an abstract directive, never a quote of the text). Do not leave it only in chat or memory.

## Hermes Feedback Ingestion

- When asked to "ingest Hermes feedback", "apply Hermes digests", "make Hermes learning real", or similar, implement the feedback into Botson-owned files rather than only summarizing it.
- Preferred input is structured YAML under `quality_feedback/hermes/*.yaml`. If that folder is empty, inspect Hermes Botson reference files under `~/.hermes/skills/software-development/*botson*/references/` and the current repo diff.
- Promote concrete learnings into deployable artifacts: `config/question_quality.md` for generation rules, `config/freshness.yaml` for hard runtime rejection fragments, content pools for curated facts/discussions, and focused tests proving the learning is enforced.
- Do not connect Hermes directly to production runtime. Hermes digests are candidate feedback; Botson changes must be versioned, tested, committed, pushed, and deployed through the normal flow.
- Report status precisely: local-only, tests passed, committed, pushed, deployed, and/or production verified.

## Planner AI Populate Rules

- Populate must always use the suggest+confirm modal flow: `/api/weekplan/ai-suggest` returns candidate rows and writes nothing; `/api/weekplan/ai-suggest-commit` inserts only the approved checked rows as scheduled rows.
- Populate must suggest a balanced content mix, not a flood of discussion questions. The budgets live in `config/settings.yaml:ai_populate.caps`; adjust those values before changing Python.
- Day-level Populate is intentionally free: it uses schedule-configured times but does **not** restrict candidates by `schedule.*.days`. A Friday click may suggest morning, evening, discussion, trivia, emoji, facts, and weekly rows if those types are configured, enabled, routable, and free.
- Populate must never suggest slots before the current server time. For the current day/current week, skip past dates and past times; approval should only create future scheduled rows.
- Emoji Night suggestions must include a separate announcement row before the executable `emoji_puzzle` row. The lead time and subject are admin-configurable in `schedule.emoji_puzzle.{announcement_lead_minutes,theme_label,media_types}`; the runtime must use the same payload so the actual puzzle pool matches the modal subject. **The Emoji Night announcement row uses `message_type="trivia_warmup_rsvp"` (not `discussion`) so it gets the RSVP button.**
- No hardcoded slot config in code. Times come from `schedule.*`, discussion topics from `topics.discussions`, executable bot content topics from `bot_message_routing`, and trivia poll/warm-up defaults from `trivia.populate_defaults`.
- **Defaults that steer outcomes count as hardcoded.** `value="ישראל"` on a form, sort-by-pool-size when the largest pool correlates with one topic, `media_types=["movie","tv"]` fallback in emoji schedule — all rejected. Defaults must be blank, random, or operator-configured. Use random tiebreaks (`random.random()`).
- **Verify before claiming "all X cleaned".** Grep the full codebase before reporting a category-of-fix done. If scope uncertain, say "fixed the instances I found" with an explicit list. Premature completion claims are treated as overclaim.
- A `discussion` suggestion with a category must commit only to `settings.yaml.topics.discussions[category]`; reject mismatches instead of silently inserting into the wrong topic.
- Keep regression coverage for the production failure class: the suggest engine must return mixed types and must not write to `scheduled_messages` before approval.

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

## Game category taxonomy (HARD RULE — applies to trivia, emoji, and every future game)

**Every interactive game's category/media_type values flow through `bot/utils/game_categories.py`.** That module is the single source of truth for canonical tokens, alias normalization, and dashboard ↔ pool consistency. The BUG-1 (2026-05-17) class of regression — "the announcement says music but the questions ask about movies" — happens whenever a handler hardcodes per-category Hebrew strings or branches on raw category values without normalization.

**Required when adding a new game (or new category to an existing game):**

1. Add the canonical tuple + alias dict to `bot/utils/game_categories.py` (e.g., `EMOJI_PUZZLE_TAXONOMY`, `EMOJI_PUZZLE_ALIASES`, `canonical_emoji_media_type`). Aliases handle historical data drift.
2. Put per-category user-facing wording (badge emoji, question line, headers) in `config/settings.yaml:copy.<game>.*` keyed by the canonical token. Never inline.
3. Add the new game handler's basename to `GAME_HANDLER_PATTERNS` in `tests/test_no_hardcoded_game_categories.py` so the cross-game guardian protects it.
4. At write boundaries (e.g., `POST /api/<game>s/create`), canonicalize before insert. The DB then carries only canonical tokens; the render layer's normalize is defense-in-depth.
5. If legacy rows already exist with non-canonical values, add a one-shot `normalize_<game>_categories()` DB method (idempotent UPDATE) and expose it via `POST /api/<game>s/normalize-categories`. Re-runnable; no-op once clean.

**Forbidden:**

- Hardcoded category-specific Hebrew in any `bot/handlers/<game>*.py` (`איזה סרט`, `איזו סדרה`, `איזה שיר/אמן/ספר/משחק` …). The guardian test fails CI on these.
- Per-handler duplicate alias dicts. There is exactly one alias map per game type, in `game_categories.py`.
- Branching on raw category strings (`if media_type == "music":`) — always pipe through `canonical_<game>_*()` first.

**Enforcement:** `tests/test_no_hardcoded_game_categories.py` scans every entry in `GAME_HANDLER_PATTERNS` for forbidden substrings + verifies the canonicalization helper is imported. `tests/test_emoji_puzzle_theme_routing.py` covers the render-layer alias coverage for emoji_puzzle specifically.

## Warm-up RSVP system

Trivia and Emoji Night announcements use **`message_type="trivia_warmup_rsvp"`**. Calendar dispatch attaches an inline `🙋 אני בפנים!` button (callback `trivint_<scheduled_msg_id>`). Clicks are written to `trivia_interest_responses(scheduled_msg_id, user_id)`; when the count reaches `poll_options.min_ready_players`, a confirmation message fires in the warm-up topic.

- **Topic**: warm-up topic comes from the `trivia_warmup` row in `bot_message_routing` (seeded as topic 341 — מצטרפים חדשים + עדכונים). Never hardcode 341.
- **Default lead time**: `trivia.populate_defaults.warmup_offset_min: 60` (was 35 before 2026-05-07). `warmup_reminder_offset_min: 20` is wired (T-126 ✅ 2026-05-07): a paired `warmup_reminder` row fires 20 min before kickoff, `reply_to`-anchored to the announcement; if the RSVP count already meets `min_ready_players`, dispatch marks the reminder `skipped` and sends nothing.
- **Generic confirmation copy**: `poll_options.activity_label` makes the confirmation text type-agnostic (`"הטריוויה על {theme}"`, `"Emoji Night על {theme}"`, etc.). Falls back to `"הטריוויה על {theme}"` if missing.
- **LLM prompt**: `_generate_activity_copy` instructs the model to tell users to click the button on THIS warm-up message. If you change the prompt, keep that instruction.
- **Distinct from in-game ready gate**: the warm-up RSVP fires ~60 min before the game. The pre-roll ready button on the trivia_round announcement (callback `trivready`) is a separate mechanism. Don't conflate them.
- **Code paths**: `dashboard/app.py:_ensure_trivia_announcement_scheduled` + `_ensure_warmup_reminder_scheduled` (manual schedule), `dashboard/app.py:_ai_suggest_calendar` + `_maybe_add_warmup_reminder_suggestion` (Populate), `bot/handlers/calendar.py` (dispatch branches for `trivia_warmup_rsvp` and `warmup_reminder`), `bot/handlers/trivia_interest.py` (callback handler).
- **Reminder pairing**: announcement and reminder share `poll_options.warmup_marker`. Dispatch resolves the marker → announcement row in Python (no `json_extract`) so it works on any SQLite. Reminder is sent as `reply_to_message_id` of the announcement, no extra button.
- **Dispatch-time RSVP gate (T-127 ✅ 2026-05-07)**: trivia/emoji games stamp the same `warmup_marker` on their poll_options. At dispatch, `_enforce_warmup_rsvp_gate` (`bot/handlers/calendar.py`) counts responses; if below `min_ready_players` the game row is marked `skipped` and a Hebrew cancel notice posts in the warm-up topic as a reply to the announcement. Legacy rows (no marker / threshold 0) bypass the gate.
- **RSVP is opt-in per-feature, not a default applied to every activity type.** Today it's wired for `trivia_round` and `emoji_puzzle` — synchronous, time-boxed activities where a minimum attendance materially changes whether the activity is worth running. New activity types do NOT get RSVP automatically. Add it only when (a) the activity is synchronous, (b) running it cold is meaningfully worse than skipping it, and (c) you can name the threshold. Re-use the existing primitives (`poll_options.warmup_marker`, `min_ready_players`, the dispatch gate `_enforce_warmup_rsvp_gate`) — there is no global toggle and one is not needed. T-125 was closed as won't-fix (2026-05-07) on this exact reasoning.
- **No open follow-ups in Phase 23** — see the "RSVP is opt-in per-feature" rule above.

## Deploy

**VPS is a deploy target, not a workspace.** Never edit `/opt/robotnik/*` files directly on the VPS. Every change goes through a pull request; the Assembly Line merges and releases it, and goes back by itself when the bot does not start well (`deploy/line/README.md`). Never push main or release by hand.

VPS at `/opt/robotnik` is a git checkout tracking `origin/main`, owned by `botson:botson`. By hand only to restart the version that is live (on the VPS):

```bash
/opt/robotnik/scripts/vps-admin.sh restart both
```

To go back to an older version, open a pull request that reverts the change.

`deploy.sh`, which the line runs, does `git fetch + reset --hard origin/main` as `botson`, reinstalls pinned deps, and restarts both services. Migrations self-run on bot startup via `Database._migrate()` (idempotent `CREATE TABLE IF NOT EXISTS` + `ALTER TABLE`).

Before starting a session or merging a risky PR, verify the VPS matches origin:

```bash
scripts/verify-sync.sh       # exits 0 if clean and in sync, 1 on drift
```

`media/covers/`, `data/`, `.env`, `.doppler/`, `backups/` are in `.gitignore` and never touched by deploys.

**Never use rsync from local working tree** — it captures unstaged changes and overwrites VPS file ownership (`botson` → `endlessblink`), breaking the systemd services. Releases come only from committed git state, through the line.

## Hermes Operator Alias

Hermes can be used as a local Botson operator assistant with the project-specific playbook preloaded.

Run from anywhere:

```bash
botson-hermes
```

One-off prompt example:

```bash
botson-hermes chat -q "Check Botson status. Do not deploy."
```

Alias behavior:

- Executes from the Botson repo: `/media/endlessblink/data/my-projects/ai-development/bots+automation/botson`
- Preloads Hermes skill: `botson-operator-playbook`
- Wrapper path: `~/.local/bin/botson-hermes`
- Skill path: `~/.hermes/skills/software-development/botson-operator-playbook/SKILL.md`

Operating plan:

- Use Hermes for local repo inspection, local tests, read-only diagnostics, draft code changes, and suggested verification steps.
- Require explicit approval before deploys, pushes, Telegram sends, production game starts, prod row cancellation/deletion, prod SQLite edits, secrets changes, or broad content-validator changes.
- Prefer production read-only diagnostics over SSH+SQL for verification.
- Never run `botson-hermes --yolo` for Botson production work.
- Hermes must report status precisely: local-only, tested locally, committed, pushed, deployed, verified by production diagnostics, or verified in runtime logs.
- For planner Populate work, Hermes must preserve the suggest+confirm modal invariant and run the focused Populate tests before claiming the flow works.

VPS service users:

- `botson.service` runs as `botson` (calls `run_bot.sh` → `python -m bot.main`)
- `botson-dashboard.service` runs as `botson` (calls `python -m dashboard.server` on port 8080)
- `WorkingDirectory=/opt/robotnik` for both — must be readable by `botson`

After any file change on VPS (manual edit, deploy, etc.), always: `chown -R botson:botson /opt/robotnik`.

## Tech Stack

- **Bot**: Python 3.12 + python-telegram-bot v20+
- **Dashboard**: FastAPI + Jinja2 + Tailwind CSS (CDN)
- **Database**: SQLite (shared between bot and dashboard, WAL mode)
- **Design**: shadcn/ui dark theme, Hebrew RTL
- **Config**: YAML files in `config/`, editable from dashboard

## Key Patterns

- Features can be bool or dict `{enabled, groups}` — always check both
- Hebrew week: 0=Sunday, Python weekday: 0=Monday — use `_hebrew_to_python_days()`
- Bot logs to `data/bot.log` (RotatingFileHandler)
- PID lock at `data/bot.pid`
- Version tracking at `data/bot.version`
- Hot reload via `data/reload` flag file (bot checks every 5s), triggered by dashboard on schedule save
- **Never use `drop_pending_updates=True`** — it causes the bot to miss all queued messages on restart
- **Always verify before assuming** — check logs/DB with full timestamps before claiming something did or didn't happen. Never guess from memory.
- **Always check Israel time before any date/time work** — run `date +"%Y-%m-%d %H:%M %A"` before writing schedules, checking logs, or mentioning times. System clock is IDT. Never guess.
- **Do not act on uncertain topic/channel assumptions.** If a target topic/channel is not 100% verified from the live source of truth, stop and ask. Never infer from stale notes, guessed labels, or partial memory.

## Telegram Group Info

- **Main group**: אלהוריים וזה (childfree community, 81 members)
- **Group ID**: `-1003873409631`
- **Test group**: Sherlocks Den
- **Test Group ID**: `-1003747545764`
- **Bot username**: `@thebotstonbot`
- **Bot name**: Botson

### Forum Topic IDs (main group)

**Source of truth is the `verified_forum_topics` table in `data/bot.db`**, populated by the dashboard's dot-test workflow (Settings page → "send dot"). The `forum_topics.name` column is NOT trustworthy — it can be stale, overwritten, or polluted by user message text.

#### Dot-verified (safe to use)

| Topic ID | Channel Name                      | Category Key  | Verified                                                          |
| -------- | --------------------------------- | ------------- | ----------------------------------------------------------------- |
| 7        | אל הוריים טבעונים וצמחונים        | vegan         | 2026-04-22 via dot                                                |
| 54       | סרטים סדרות וכו                   | movies        | 2026-04-22 via dot                                                |
| 59       | אל הוריים/יות פנויים פנויות       | singles       | 2026-04-22 via dot                                                |
| 153      | מצחיק / מגניב                     | funny         | 2026-04-22 via dot                                                |
| 335      | כל מה שחמוד                       | cute          | 2026-04-22 via dot                                                |
| 341      | מצטרפים חדשים + עדכונים           | welcome       | 2026-04-22 via dot                                                |
| 347      | ערוץ אומנות ויצירה                | art           | 2026-04-22 via dot                                                |
| 1431     | פוליטיקה / גיאו-פוליטיקה וכל היתר | politics      | 2026-04-22 via dot                                                |
| 1517     | גיימינג + משחקי לוח               | gaming        | 2026-04-22 via dot                                                |
| 2184     | יום יום                           | goals         | 2026-04-22 via dot                                                |
| 3113     | Ai וטכנולוגיה                     | ai_en         | 2026-04-22 via dot (renamed from "AI & Tech")                     |
| 4037     | הפינה של בוטסון                   | botson_corner | 2026-04-22 via dot (new — central home for bot-generated content) |

All 13 main-group topics were dot-verified on 2026-04-22 in a single session. The `כל מה שאין לו ערוץ` (Telegram "General") topic exists but is deliberately **not** used by the bot — there is no trusted way to target it via Bot API, and trying to use it was the root of the incident. No handler writes to General.

#### Routing table

Which handler posts to which topic is owned by the `bot_message_routing` table (one row per handler), editable live via the dashboard Settings page → "ניתוב פיצ'רים לערוצים". The DB, not code, decides where each feature lands. Seeded defaults:

| Handler                                 | Default play_topic_id |
| --------------------------------------- | --------------------- |
| `trivia_round` / `trivia_scheduled`     | `4037` botson_corner  |
| `emoji_puzzle` / `free_games`           | `4037` botson_corner  |
| `weekly_roundup` / `weekly_leaderboard` | `4037` botson_corner  |
| `events_publish` / `events_reminder`    | `341` welcome         |

`trivia_round` also supports `teaser_topic_ids` — optional short announcements in theme-matched topics (e.g., movie trivia → teaser in `movies` / 54) set per-launch from the dashboard.

#### Send guard (bot/utils/topic_guard.py)

Every outbound Telegram send goes through `safe_send`. Rules:

- DM (positive `chat_id`) → pass through.
- Test group (`TEST_GROUP_ID`) → pass through.
- Main group with `message_thread_id=None` → `UnverifiedTopicError` (no root sends).
- Main group with id not in `verified_forum_topics` → `UnverifiedTopicError`.
- `bypass_verification=True` skips the checks; only the dot-test workflow's `/api/bot/send-message?is_topic_discovery=true` path sets it.

Historical note: topic `7` was wrongly treated as the `general` / `כל מה שאין לו ערוץ` thread in earlier sessions — a dot test on 2026-04-22 revealed it is actually the vegan thread. See `docs/2026-04-22-trivia-topic-incident.md`.

### Level System

| Level | Points | Tag      | Emoji |
| ----- | ------ | -------- | ----- |
| 1     | 0      | חדש/ה    | 🌱    |
| 2     | 20     | פעיל/ה   | ⭐    |
| 3     | 50     | כוכב/ת   | 🌟    |
| 4     | 100    | סופרסטאר | 💫    |
| 5     | 250    | אגדה     | 🔥    |
| 6     | 500    | אלוף/ה   | 👑    |

### Point Values

| Action                | Points         |
| --------------------- | -------------- |
| Message in group      | 1 (max 10/day) |
| Goals channel post    | 2              |
| Reply to bot prompt   | 3              |
| Event RSVP            | 3              |
| Correct trivia answer | 5              |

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
