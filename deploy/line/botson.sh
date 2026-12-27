#!/bin/bash
# Botson's release for the Assembly Line. Runs on the PC, in a checkout of the exact green commit (PC_CI_SHA),
# after the line's never-back.sh found the live commit inside it.
#   botson.sh --host <ssh target> [--only <sha>] [--check]
# 1. Asks the server (changes nothing) and refuses when its code was edited by hand; exit 75 (asked again later) when a game is on or about to start.
# 2. Sends botson-remote.sh and this commit's scripts/deploy.sh and runs them there. The way back is on the server too, and
#    it all runs detached, so a lost connection cannot stop it halfway; this script waits for the answer.
# --only: this commit and no other may go out (one approved release). --check stops after 1.
set -euo pipefail
export LC_ALL=C
HOST="" CHECK=0 ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --host) HOST=$2; shift 2 ;;
    --only) ONLY=$2; shift 2 ;;
    --check) CHECK=1; shift ;;
    *) echo "release: unknown argument $1" >&2; exit 2 ;;
  esac
done
[ -n "$HOST" ] || { echo "release: --host is required" >&2; exit 2; }
SHA=${PC_CI_SHA:-}
[[ "$SHA" =~ ^[0-9a-f]{40}$ ]] || { echo "release: PC_CI_SHA is not a full commit sha" >&2; exit 2; }
[ "$(git rev-parse HEAD)" = "$SHA" ] || { echo "release: the checkout is not $SHA" >&2; exit 2; }
if [ -n "$ONLY" ] && [ "$ONLY" != "$SHA" ]; then
  echo "release: not now: only ${ONLY:0:12} is approved to go out, this is ${SHA:0:12}; nothing was changed" >&2; exit 75   # not a failure: asked again (AL-84)
fi
HERE=$(cd "$(dirname "$0")" && pwd)
SSH=(ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30 "$HOST")
refuse() { echo "release: REFUSED: $*" >&2; exit 1; }


PROBE=$HERE/botson-live.sh; [ -f "$PROBE" ] || PROBE=$HERE/../live/botson-live.sh   # beside it here, in deploy/live/ on the line
LIVE=$(bash "$PROBE" --host "$HOST") || refuse "the server does not say which commit is live"
git cat-file -e "$LIVE^{commit}" 2>/dev/null || refuse "live $LIVE is not in this repository"
git merge-base --is-ancestor "$LIVE" "$SHA" || refuse "live ${LIVE:0:8} is not part of ${SHA:0:8}; put it on main first"
may=0; "${SSH[@]}" "bash -s check $SHA $LIVE" < "$HERE/botson-remote.sh" || may=$?
[ "$may" != 75 ] || exit 75   # a game is on: the line asks again in half an hour (runner.py IN_USE); nothing was changed
[ "$may" = 0 ] || refuse "nothing was changed; the reason is above"
echo "release: live is ${LIVE:0:8}, exactly as in git; ${SHA:0:8} may go out"
[ "$CHECK" = 0 ] || exit 0

RUN=${BOTSON_RUN_BASE:-/root}/botson-release-$(date +%Y%m%d-%H%M%S)-$$-${SHA:0:8}
"${SSH[@]}" "umask 077 && mkdir $RUN && cat > $RUN/remote.sh" < "$HERE/botson-remote.sh"
"${SSH[@]}" "cat > $RUN/deploy.sh" < scripts/deploy.sh
"${SSH[@]}" "cd $RUN && setsid nohup sh -c 'bash remote.sh go $SHA $LIVE > log 2>&1; echo \$? > code.new; mv code.new code' > /dev/null 2>&1 < /dev/null &" < /dev/null
code=""
for _ in $(seq 1 "${BOTSON_WAIT_TRIES:-120}"); do   # 20 minutes; a lost ssh is just asked again
  code=$("${SSH[@]}" "cat $RUN/code 2>/dev/null" < /dev/null || true)
  [ -z "$code" ] || break
  sleep "${BOTSON_WAIT_SECONDS:-10}"
done
"${SSH[@]}" "tail -n 60 $RUN/log" < /dev/null || true
[ -n "$code" ] || { echo "release: no answer from the server in time; it may still be running, see $RUN/log there" >&2; exit 1; }
[ "$code" != 75 ] || exit 75   # a game began meanwhile; said before anything was changed
[ "$code" = 0 ] || { echo "release: failed on the server (exit $code); it says above what is live now" >&2; exit 1; }
now=$(bash "$PROBE" --host "$HOST") || now=unknown
[ "$now" = "$SHA" ] || { echo "release: the server said yes but live is $now, not $SHA" >&2; exit 1; }
echo "release: live is $SHA"
