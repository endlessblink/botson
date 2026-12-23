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

## What a release does

- Refuses, before changing anything, when code was edited on the server, a service is down, main has moved on, or a game is
  on or starts within 20 minutes (a restart ends a running game).
- Restarts the bot and the dashboard. The arcade is a separate service and is not touched.
- Keeps `config/settings.yaml` and `config/community_participation.yaml` as people changed them on the server. Going back
  keeps them too, also changes made after the new version came up.
- Goes back by itself when the bot does not say it started on the new commit, keeps crashing, or the dashboard does not answer.
- Keeps a copy of the database in `/var/backups/botson/<time>`. Going back does not restore it by itself.
