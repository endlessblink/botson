# Botson through the Assembly Line

Prepared 24.12.2026. Until someone adds the entry below, nothing here runs.

| File | What it does |
|---|---|
| `botson.sh` | on the PC: asks the server whether a release may go out, then sends it. `--check` only asks |
| `botson-remote.sh` | on the server: copies the database and settings, runs `scripts/deploy.sh`, watches the bot, goes back if needed |
| `botson-live.sh` | prints the commit the running bot says it runs |

Tests: `pytest tests/test_line_release.py`.

## To switch it on (each step is the owner's decision)

1. The line runs only its own copy: `botson.sh` and `botson-remote.sh` go to its `deploy/release/`, `botson-live.sh` to `deploy/live/`.
2. In `repos.json`, under `endlessblink/botson`: `"dry_run": false` (today the line checks but never merges), and:

       "release": {"cmd": "bash ~/.local/share/merge-guard/app/deploy/release/botson.sh --host <ssh target>", "limit_min": 30},
       "live": {"cmd": "bash ~/.local/share/merge-guard/app/deploy/live/botson-live.sh --host <ssh target>", "project": "<Botson folder>"}

For one approved release only: add `--only <full sha of the merge commit>`, and remove the `release` entry afterwards.

| Exit | Release |
|---|---|
| 0 | live and healthy on the commit; with `--check`: it may go out |
| 1 | refused, nothing changed; or it went back and the old version runs; or a person is needed. The last lines say which |
| 2 | wrong use: an unknown option, no `--host`, no `PC_CI_SHA`, or another checkout |
| 75 | not now, nothing changed: a game, another release is running, or another commit than the one in `--only` |

After 75 the line asks again every half hour, for as long as it hears 75.

## What a release does

- Refuses, before changing anything, when code was edited on the server, a service is down, or main has moved on.
- Says "not now" (75), before changing anything, when a game is on or starts within 20 minutes (a restart ends a running game).
  A game started by hand counts too: an open puzzle session, or a trivia round in the bot's log of the last two hours.
- Restarts the bot and the dashboard. The arcade is a separate service and is not touched.
- Keeps `config/settings.yaml` and `config/community_participation.yaml` as people changed them on the server. Going back
  keeps them too, also changes made after the new version came up.
- Goes back by itself when the bot does not say it started on the new commit, keeps crashing, or the dashboard does not answer.
- Keeps a copy of the database in `/var/backups/botson/<time>`. Going back does not restore it by itself.
