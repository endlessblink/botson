#!/bin/bash
# The server's half of Botson's release (sent by botson.sh). Never prints a setting or a secret, only names of files.
#   botson-remote.sh check <sha> <live sha>   may it go out? changes nothing (exit 75: not now, a game is on)
#   botson-remote.sh go <sha> <live sha>      check again, copy the database and the settings, run deploy.sh beside this
#                                             file, watch the bot, and put the previous version back if it is not healthy
# Going back restores the code, the libraries and the settings. It does not restore the database: messages and points that
# came in meanwhile stay, and the copy is there for a person.
set -euo pipefail
export LC_ALL=C GIT_OPTIONAL_LOCKS=0   # root reads the bot's repository without rewriting its index
MODE=$1 SHA=$2 LIVE=$3
ROOT=${BOTSON_REPO_DIR:-/opt/robotnik}
KEEP_BASE=${BOTSON_KEEP_BASE:-/var/backups/botson}
DASHBOARD=${BOTSON_DASHBOARD_URL:-http://127.0.0.1:8080/health}
SETTINGS=(config/settings.yaml config/community_participation.yaml)   # the tracked files the running bot writes
HERE=$(pwd)
cd "$ROOT"
refuse() { echo "botson: REFUSED: $*"; exit 1; }
g() { git -c safe.directory='*' "$@"; }
as_bot() { sudo -u botson -H "$@"; }
pids() { systemctl show -p MainPID --value botson botson-dashboard | tr '\n' ' '; }

check() {
  local edited extra games
  [ "$(g rev-parse HEAD)" = "$LIVE" ] || refuse "the folder is on another commit than the bot that runs"
  edited=$(g status --porcelain --untracked-files=no | cut -c4- | grep -vxF "$(printf '%s\n' "${SETTINGS[@]}")" || true)
  [ -z "$edited" ] || refuse "edited by hand on the server: $edited"
  # Ignored files count too. Not code: locks, and the copies that people and earlier deploys left (.bak, .before-deploy).
  extra=$(g ls-files --others -- bot dashboard scripts config services deploy ':(glob)*.py' ':(glob)*.sh' \
    | grep -vE '(^|/)(__pycache__|node_modules)/|\.lock$|\.bak|\.before-deploy-' || true)
  [ -z "$extra" ] || refuse "code only the server has: $extra"
  systemctl is-active --quiet botson && systemctl is-active --quiet botson-dashboard || refuse "a service is already down"
  # A game lives in the bot's memory: a restart in the middle ends it without a winner.
  # The calendar alone is not enough: a game started by hand is "cancelled" there (20.12, a puzzle game of 19 minutes). So also
  # an open puzzle session, and a trivia round in the bot's log.
  games=$(.venv/bin/python -c 'import sqlite3, sys
print(sqlite3.connect("file:data/bot.db?mode=ro", uri=True).execute(sys.argv[1]).fetchone()[0])' "SELECT (SELECT count(*) FROM scheduled_messages
    WHERE message_type IN ('trivia_round', 'emoji_puzzle') AND status IN ('scheduled', 'sending', 'sent')
    AND datetime(scheduled_date || ' ' || scheduled_time)
        BETWEEN datetime('now', 'localtime', '-120 minutes') AND datetime('now', 'localtime', '+20 minutes'))
    + (SELECT count(*) FROM emoji_puzzle_sessions WHERE status = 'active' AND started_at > datetime('now', 'localtime', '-120 minutes'))") \
    || refuse "the game calendar could not be read"
  [ "$games" != 0 ] || games=$({ cat data/bot.log.1 data/bot.log 2>/dev/null || true; } \
    | awk -v t="$(date -d '-120 minutes' '+%Y-%m-%d %H:%M:%S')" 'substr($0, 1, 19) >= t && /trivia_round: / && !/handlers registered/ {n++} END {print n + 0}')
  [ "$games" = 0 ] || { echo "botson: a game is on, or starts within 20 minutes; the line asks again later"; exit 75; }
}

# systemd says "active" even while the supervisor restarts a bot that keeps crashing, so the bot's own words count:
# its commit, "initialized" (it reached Telegram), and the same process still there a while later.
healthy() {   # <sha> <since>
  local pid
  for _ in $(seq 1 "${BOTSON_TRIES:-30}"); do
    pid=$(cat data/bot.pid 2>/dev/null || true)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null \
        && [[ "$1" == "$(head -1 data/bot.version)"* ]] \
        && { cat data/bot.log.1 data/bot.log 2>/dev/null || true; } | awk -v t="$2" 'substr($0, 1, 19) >= t && /Bot initialized successfully/ {f = 1} END {exit !f}' \
        && curl -fsS -m 10 -o /dev/null "$DASHBOARD"; then
      sleep "${BOTSON_SETTLE:-40}"
      [ "$(cat data/bot.pid 2>/dev/null)" = "$pid" ] && kill -0 "$pid" && systemctl is-active --quiet botson-dashboard && return 0
    fi
    sleep "${BOTSON_SLEEP:-3}"
  done
  return 1
}

back() {
  local since f
  trap '' HUP INT TERM; set +e
  echo "botson: ROLLBACK to ${LIVE:0:8}"
  since=$(date '+%Y-%m-%d %H:%M:%S')
  exec 9<>config/.weekly-checkin.lock 8<>config/community_participation.lock
  flock -w 60 9; flock -w 60 8
  g diff HEAD > "$KEEP/code-when-going-back.patch"   # whatever was edited meanwhile is kept, for a person
  if [ ! -e "$KEEP/resetting" ]; then
    echo "botson: the folder was not touched"
  elif [ -e "$KEEP/applied" ]; then   # the new version ran: also keep what people changed since
    .venv/bin/python scripts/preserve_settings.py save "$KEEP/changes"
    g diff --quiet HEAD -- "${SETTINGS[1]}" || cp -p "${SETTINGS[1]}" "$KEEP/participation-now"
    as_bot git reset --hard --quiet "$LIVE"
    .venv/bin/python scripts/preserve_settings.py apply "$KEEP/changes"
    [ ! -e "$KEEP/participation-now" ] || cp -p "$KEEP/participation-now" "${SETTINGS[1]}"
  else
    as_bot git reset --hard --quiet "$LIVE"
    for f in "${SETTINGS[@]}"; do [ ! -e "$KEEP/${f##*/}" ] || cp -p "$KEEP/${f##*/}" "$f"; done
  fi
  chown botson:botson "${SETTINGS[@]}"
  exec 9>&- 8>&-
  find data -maxdepth 1 -name '*-deploy.*' -newer "$KEEP/start" -delete   # deploy.sh's own snapshots, cut off halfway
  g diff --quiet "$LIVE" "$SHA" -- requirements.txt || as_bot .venv/bin/pip install --quiet -r requirements.txt
  if [ "$(pids)" = "$PIDS" ]; then
    echo "botson: back on ${LIVE:0:8}; the bot was never restarted"
  else
    systemctl restart botson; systemctl restart botson-dashboard
    if healthy "$LIVE" "$since"; then echo "botson: back on the previous version ${LIVE:0:8}, healthy"
    else echo "botson: THE PREVIOUS VERSION IS NOT HEALTHY EITHER; a person is needed. Copies: $KEEP"; fi
  fi
}

check
[ "$MODE" = go ] || exit 0

umask 077; mkdir -p "$KEEP_BASE"
exec 7> "$KEEP_BASE/.lock"; flock -n 7 || { echo "botson: another release is running; nothing was changed"; exit 75; }
as_bot git fetch --quiet origin main
[ "$(g rev-parse origin/main)" = "$SHA" ] || refuse "main is no longer ${SHA:0:8}"
while IFS= read -r f; do
  [ ! -e "$f" ] || refuse "the release adds $f, and the server already has a file of its own there"
done < <(g diff --name-only --diff-filter=A "$LIVE" "$SHA")
KEEP=$KEEP_BASE/$(date +%Y%m%d-%H%M%S)-$$-${SHA:0:8}; mkdir "$KEEP"; touch "$KEEP/start"
.venv/bin/python -c 'import sqlite3, sys
copy = sqlite3.connect(sys.argv[1]); sqlite3.connect("file:data/bot.db?mode=ro", uri=True).backup(copy)
sys.exit(copy.execute("PRAGMA quick_check").fetchone()[0] != "ok")' "$KEEP/bot.db" || refuse "the copy of the database is not readable"
echo "botson: database copied to $KEEP"

# The fetch and the copy took a while. deploy.sh looks once more, right before it resets the folder.
check
PIDS=$(pids) SINCE=$(date '+%Y-%m-%d %H:%M:%S')
trap 'back; exit 1' EXIT
trap 'exit 1' HUP INT TERM
umask 022   # deploy.sh writes the bot's own files
DEPLOY_EXPECTED_SHA=$SHA DEPLOY_KEEP=$KEEP bash "$HERE/deploy.sh" 7>&-
healthy "$SHA" "$SINCE" || { echo "botson: ${SHA:0:8} did not come up healthy"; exit 1; }
trap - EXIT
echo "botson: ${SHA:0:8} is live and healthy"
