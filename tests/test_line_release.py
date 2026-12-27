"""The Assembly Line release (deploy/line/), run end to end on this machine.

A stand-in ssh runs the server's commands here, against a fake server folder with a fake systemctl. The real deploy.sh and
preserve_settings.py run. No test reaches a server or Telegram.
"""

import fcntl
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
LINE = REPO / "deploy" / "line"
NOT_ROOT_TOOLS = {
    "ssh": 'while [ "$1" != h ]; do shift; done; shift; exec bash -c "$*"',
    "sudo": 'shift 3; exec "$@"',
    "chown": "exit 0",
    "curl": '[ ! -e "$BOTSON_REPO_DIR/DASHBOARD_DOWN" ]',
    # restart: the bot writes who it is, as bot/main.py does; a live `sleep` stands in for its process
    "systemctl": """S=$FAKE; echo "$*" >> $S/calls
case "$1" in
  is-active) exit 0 ;;
  show) cat $S/main-botson $S/main-botson-dashboard ;;
  restart) u=${2%.service}; echo "$RANDOM$RANDOM" > $S/main-$u; [ $u = botson ] || exit 0
    cd "$BOTSON_REPO_DIR"; kill $(cat data/bot.pid)
    sleep 300 > /dev/null 2>&1 < /dev/null & echo $! > data/bot.pid; echo $! >> $S/pids
    git rev-parse --short HEAD > data/bot.version
    [ -e CRASHES ] || echo "$(date '+%Y-%m-%d %H:%M:%S'),000 - bot - INFO - Bot initialized successfully" >> data/bot.log
    [ ! -e EDIT_AFTER_START ] || sed -i 's/^trivia: .*/trivia: changed-later/' config/settings.yaml ;;
esac""",
}


class Server:
    def __init__(self, tmp: Path):
        self.tmp, self.srv, self.fake = tmp, tmp / "srv", tmp / "fake"
        for d in ("bin", "fake", "runs", "work/config", "work/scripts"):
            (tmp / d).mkdir(parents=True)
        for name, body in NOT_ROOT_TOOLS.items():
            (tmp / "bin" / name).write_text(f"#!/bin/bash\n{body}\n")
            (tmp / "bin" / name).chmod(0o755)
        self.env = {**os.environ, "PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "FAKE": str(self.fake),
                    "BOTSON_REPO_DIR": str(self.srv), "BOTSON_KEEP_BASE": str(tmp / "keep"), "BOTSON_RUN_BASE": str(tmp / "runs"),
                    "BOTSON_TRIES": "2", "BOTSON_SLEEP": "0", "BOTSON_SETTLE": "0", "BOTSON_WAIT_SECONDS": "0.2",
                    "GIT_CONFIG_GLOBAL": str(tmp / "gitconfig")}
        (tmp / "gitconfig").write_text("[user]\nname = t\nemail = t@t\n[init]\ndefaultBranch = main\n")
        self.work = tmp / "work"
        self.git("init", "-q")
        for script in ("deploy.sh", "preserve_settings.py"):
            (self.work / "scripts" / script).write_text((REPO / "scripts" / script).read_text())
        self.v1 = self.commit({
            "app.py": "1\n", "requirements.txt": "", ".gitignore": "data/\n.venv/\n*.lock\n",
            "config/settings.yaml": yaml.safe_dump({"trivia": "on", "greeting": "old"}),
            "config/community_participation.yaml": yaml.safe_dump({"revision": 0}),
        })
        subprocess.run(["git", "clone", "-q", self.work, self.srv], check=True, env=self.env)
        (self.srv / ".venv/bin").mkdir(parents=True)
        (self.srv / ".venv/bin/python").write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n')
        (self.srv / ".venv/bin/pip").write_text(f'#!/bin/bash\necho "$*" >> {self.fake}/pip\n')
        for tool in ("python", "pip"):
            (self.srv / ".venv/bin" / tool).chmod(0o755)
        (self.srv / "data").mkdir()
        self.sql("CREATE TABLE scheduled_messages (message_type TEXT, status TEXT, scheduled_date DATE, scheduled_time TIME)")
        self.sql("CREATE TABLE emoji_puzzle_sessions (status TEXT, started_at TIMESTAMP)")
        # what people changed on the server
        (self.srv / "config/settings.yaml").write_text(yaml.safe_dump({"trivia": "off", "greeting": "old"}))
        (self.srv / "config/community_participation.yaml").write_text(yaml.safe_dump({"revision": 3}))
        process = subprocess.Popen(["sleep", "300"])
        (self.fake / "pids").write_text(f"{process.pid}\n")
        (self.srv / "data/bot.pid").write_text(str(process.pid))
        (self.srv / "data/bot.version").write_text(self.v1[:7] + "\n")
        for unit in ("botson", "botson-dashboard"):
            (self.fake / f"main-{unit}").write_text("1\n")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.work, check=True, capture_output=True, text=True, env=self.env).stdout.strip()

    def commit(self, files: dict) -> str:
        for name, text in files.items():
            (self.work / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "x")
        return self.git("rev-parse", "HEAD")

    def sql(self, statement):
        with sqlite3.connect(self.srv / "data/bot.db") as db:
            db.execute(statement)

    def release(self, sha, *args):
        done = subprocess.run(["bash", LINE / "botson.sh", "--host", "h", *args], cwd=self.work, capture_output=True,
                              text=True, timeout=60, env={**self.env, "PC_CI_SHA": sha})
        return done.returncode, done.stdout + done.stderr

    def live(self):
        return subprocess.run(["bash", LINE / "botson-live.sh", "--host", "h"], capture_output=True, text=True, env=self.env).stdout.strip()

    def head(self):
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.srv, check=True, capture_output=True, text=True).stdout.strip()

    def settings(self, name="settings"):
        return yaml.safe_load((self.srv / f"config/{name}.yaml").read_text())

    def restarted(self):
        calls = self.fake / "calls"
        return calls.exists() and "restart" in calls.read_text()

    def stop(self):
        for pid in (self.fake / "pids").read_text().split():
            subprocess.run(["kill", pid], capture_output=True)


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    yield s
    s.stop()


NEW_DEFAULT = {"config/settings.yaml": yaml.safe_dump({"trivia": "on", "greeting": "new"})}


def test_a_release_goes_live_and_keeps_what_people_changed(server):
    assert server.live() == server.v1
    v2 = server.commit({"app.py": "2\n", **NEW_DEFAULT})
    code, out = server.release(v2)
    assert code == 0, out
    assert server.live() == server.head() == v2
    assert server.settings() == {"trivia": "off", "greeting": "new"}
    assert server.settings("community_participation") == {"revision": 3}
    kept = next(p for p in (server.tmp / "keep").iterdir() if p.is_dir())
    assert (kept / "bot.db").stat().st_size > 0
    assert kept.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("fault", ["CRASHES", "DASHBOARD_DOWN"])
def test_a_version_that_is_not_healthy_is_taken_back(server, fault):
    code, out = server.release(server.commit({fault: "x", "requirements.txt": "new-lib\n", **NEW_DEFAULT}))
    assert code == 1
    assert "back on the previous version" in out
    assert server.live() == server.head() == server.v1
    assert server.settings() == {"trivia": "off", "greeting": "old"}
    assert server.settings("community_participation") == {"revision": 3}
    assert (server.fake / "pip").read_text().count("install") == 2  # the new libraries, then the old ones


def test_going_back_keeps_a_setting_changed_after_the_new_version_started(server):
    code, out = server.release(server.commit({"EDIT_AFTER_START": "x", "CRASHES": "x"}))
    assert code == 1, out
    assert server.settings()["trivia"] == "changed-later"
    assert server.live() == server.v1


def test_a_deploy_that_stops_before_the_restart_leaves_the_running_bot_alone(server):
    """deploy.sh resets the folder first and checks after; a stop there used to leave new code under the old bot."""
    broken = (REPO / "scripts/deploy.sh").read_text().replace('echo "=== Restarting services ==="', "exit 1")
    code, out = server.release(server.commit({"scripts/deploy.sh": broken, **NEW_DEFAULT}))
    assert code == 1
    assert "never restarted" in out
    assert not server.restarted()
    assert server.head() == server.v1
    assert server.settings() == {"trivia": "off", "greeting": "old"}


def test_a_deploy_cut_off_between_the_reset_and_the_settings_loses_no_setting(server):
    broken = (REPO / "scripts/deploy.sh").read_text().replace("  REQUIREMENTS_AFTER=", "  exit 1; REQUIREMENTS_AFTER=", 1)
    code, out = server.release(server.commit({"scripts/deploy.sh": broken, **NEW_DEFAULT}))
    assert code == 1, out
    assert server.head() == server.v1
    assert server.settings() == {"trivia": "off", "greeting": "old"}
    assert server.settings("community_participation") == {"revision": 3}
    assert not list((server.srv / "data").glob("*-deploy.*"))


def test_refuses_code_edited_on_the_server_without_showing_it(server):
    v2 = server.commit({"app.py": "2\n"})
    (server.srv / "app.py").write_text("SECRET=1\n")
    code, out = server.release(v2)
    assert code == 1
    assert "edited by hand on the server: app.py" in out
    assert "SECRET" not in out
    assert not server.restarted()


def test_refuses_to_write_over_a_file_only_the_server_has(server):
    (server.srv / "only-here.txt").write_text("mine\n")
    code, out = server.release(server.commit({"only-here.txt": "theirs\n"}))
    assert code == 1
    assert "already has a file of its own" in out
    assert (server.srv / "only-here.txt").read_text() == "mine\n"
    assert server.head() == server.v1


def test_refuses_code_only_the_server_has_and_ignores_its_copies(server):
    v2 = server.commit({"app.py": "2\n"})
    (server.srv / "config/settings.yaml..bak").write_text("old\n")
    assert server.release(v2, "--check")[0] == 0
    (server.srv / "hotfix.py").write_text("SECRET = 1\n")
    code, out = server.release(v2)
    assert code == 1
    assert "code only the server has: hotfix.py" in out
    assert "SECRET" not in out
    assert server.head() == server.v1


def test_refuses_to_go_back_to_a_commit_without_the_live_one(server):
    v2 = server.commit({"app.py": "2\n"})
    assert server.release(v2)[0] == 0
    server.git("reset", "-q", "--hard", server.v1)
    code, out = server.release(server.commit({"app.py": "3\n"}))
    assert code == 1
    assert "is not part of" in out
    assert server.live() == server.head() == v2


@pytest.mark.parametrize("moment", ["while the database is copied", "right before the reset"])
def test_an_edit_made_during_the_release_stops_it_and_stays(server, moment):
    edit = f"echo BY_HAND >> {server.srv}/app.py"
    files = {"app.py": "2\n"}
    if moment == "right before the reset":
        files["scripts/deploy.sh"] = (REPO / "scripts/deploy.sh").read_text().replace('echo "Commits to apply:"', edit, 1)
    else:  # deploy.sh is never reached
        python = server.srv / ".venv/bin/python"
        python.write_text(python.read_text().replace("exec ", f'case "$*" in *backup*) {edit};; esac\nexec '))
    code, out = server.release(server.commit(files))
    assert code == 1, out
    assert "edited by hand" in out
    assert "BY_HAND" in (server.srv / "app.py").read_text()
    assert server.head() == server.v1
    assert not server.restarted()


@pytest.mark.parametrize(("minutes", "status", "refused"), [
    (-30, "sent", True), (10, "scheduled", True), (-300, "sent", False), (90, "scheduled", False), (10, "cancelled", False)])
def test_waits_for_a_game(server, minutes, status, refused):
    at = datetime.now() + timedelta(minutes=minutes)
    server.sql(f"INSERT INTO scheduled_messages VALUES ('trivia_round', '{status}', '{at:%Y-%m-%d}', '{at:%H:%M}')")
    code, out = server.release(server.commit({"app.py": "2\n"}), "--check")
    assert code == (75 if refused else 0), out
    assert ("a game is on" in out) is refused


@pytest.mark.parametrize(("session", "log", "waits"), [
    (("active", -7), "", True), (("completed", -7), "", False), (("active", -600), "", False),   # left open by a crash long ago
    (None, "trivia_round: trigger launching round chat=1", True), (None, "trivia_round: handlers registered", False)])
def test_waits_for_a_game_the_calendar_does_not_show(server, session, log, waits):
    now = datetime.now()
    if session:
        server.sql(f"INSERT INTO emoji_puzzle_sessions VALUES ('{session[0]}', '{now + timedelta(minutes=session[1]):%Y-%m-%d %H:%M:%S}')")
    if log:
        with open(server.srv / "data/bot.log", "a") as f:
            f.write(f"{now - timedelta(minutes=5):%Y-%m-%d %H:%M:%S},000 - bot - INFO - {log}\n")
    code, out = server.release(server.commit({"app.py": "2\n"}))
    assert code == (75 if waits else 0), out
    assert (server.head() == server.v1) is waits
    assert server.restarted() is not waits


def test_waits_while_another_release_runs(server):
    (server.tmp / "keep").mkdir()
    with open(server.tmp / "keep/.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        code, out = server.release(server.commit({"app.py": "2\n"}))
    assert code == 75, out
    assert "another release is running; nothing was changed" in out
    assert server.head() == server.v1 and not server.restarted()


def test_check_changes_nothing_and_only_limits_the_release(server):
    v2 = server.commit({"app.py": "2\n"})
    assert server.release(v2, "--check")[0] == 0
    code, out = server.release(v2, "--only", server.v1)
    assert code == 75
    assert "not now: only" in out
    assert not (server.tmp / "keep").exists()
    assert not list((server.tmp / "runs").iterdir())
    assert server.head() == server.v1
    assert server.release(v2, "--only", v2)[0] == 0


# scripts/deploy.sh run by hand on the server, as CLAUDE.md describes it: it may only add to what is live.
def by_hand(server):
    done = subprocess.run(["bash", server.srv / "scripts/deploy.sh"], cwd=server.srv, capture_output=True, text=True, timeout=60,
                          env={**server.env, "SKIP_HARDCODED_GUARDIAN": "1"})
    return done.returncode, done.stdout + done.stderr


def refused_by_hand(server, reason):
    before, settings = server.head(), server.settings()
    code, out = by_hand(server)
    assert code == 1, out
    assert reason in out and "Assembly Line" in out, out
    assert server.head() == before and server.settings() == settings and not server.restarted()
    assert not list((server.srv / "config").glob("*.lock")), "refused before it touched anything"


def test_by_hand_goes_out_when_everything_live_is_in_it(server):
    v2 = server.commit({"app.py": "2\n"})
    code, out = by_hand(server)
    assert code == 0, out
    assert server.head() == v2 and server.restarted()


def test_by_hand_refuses_when_the_live_commit_is_not_in_main(server):
    (server.srv / "app.py").write_text("only here\n")
    subprocess.run(["git", "commit", "-qam", "x"], cwd=server.srv, check=True, env=server.env)
    (server.srv / "data/bot.version").write_text(server.head()[:7] + "\n")
    server.commit({"app.py": "2\n"})
    refused_by_hand(server, "is not part of")


def test_by_hand_refuses_when_the_running_bot_is_on_a_commit_that_is_not_in_main(server):
    server.git("checkout", "-qb", "other")
    other = server.commit({"app.py": "other\n"})
    server.git("checkout", "-q", "main")
    server.commit({"app.py": "2\n"})
    subprocess.run(["git", "fetch", "-q", "origin", "other"], cwd=server.srv, check=True, env=server.env)
    (server.srv / "data/bot.version").write_text(other[:7] + "\n")
    refused_by_hand(server, "is not part of")


@pytest.mark.parametrize("version", [None, "", "unknown\n"])
def test_by_hand_refuses_when_it_cannot_tell_what_runs(server, version):
    server.commit({"app.py": "2\n"})
    record = server.srv / "data/bot.version"
    record.unlink() if version is None else record.write_text(version)
    refused_by_hand(server, "does not say which commit runs")


def test_by_hand_refuses_edited_code_and_a_file_only_the_server_has(server):
    server.commit({"app.py": "2\n", "new.py": "from git\n"})
    (server.srv / "new.py").write_text("only here\n")
    refused_by_hand(server, "new.py")
    (server.srv / "new.py").unlink()
    (server.srv / "app.py").write_text("edited here\n")
    refused_by_hand(server, "app.py")


def test_by_hand_the_same_version_can_always_be_started_again(server):
    (server.srv / "app.py").write_text("edited here\n")
    (server.srv / "data/bot.version").unlink()
    code, out = by_hand(server)
    assert code == 0, out
    assert server.restarted() and (server.srv / "app.py").read_text() == "edited here\n"
