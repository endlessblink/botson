"""Phone settings and games (Noam 2026-12-11: he hardly uses the desktop dashboard)."""

import copy as _copy
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from bot.utils import phone_admin
from scripts import preserve_settings

SETTINGS = {
    "features": {"trivia": {"enabled": True, "groups": ["main", "test"]}, "discussions": True,
                 "emoji_puzzle": {"enabled": True, "groups": ["main"]}, "roundup": {"enabled": False, "groups": ["test"]}},
    "gamification": {"prompt_reply": 3, "streak_milestones": [7, 14]},
    "schedule": {"free_games": {"time": "10:00"}},
}
ALLOWED = {"trivia", "discussions", "emoji_puzzle", "roundup"}


@pytest.mark.parametrize("raw,state", [
    (True, "main"), (False, "off"), (None, "off"), ({"enabled": False, "groups": ["main"]}, "off"),
    ({"enabled": True}, "main"), ({"enabled": True, "groups": ["test"]}, "test"), ({"enabled": True, "groups": ["main", "test"]}, "main"),
])
def test_state_matches_how_the_bot_reads_a_feature(raw, state):
    assert phone_admin.feature_state(raw) == state


@pytest.mark.parametrize("state", phone_admin.STATES)
def test_changing_one_feature_keeps_all_the_others(state):
    before = _copy.deepcopy(SETTINGS)
    after = phone_admin.set_feature(SETTINGS, "discussions", state, ALLOWED)
    assert phone_admin.feature_state(after["features"]["discussions"]) == state
    assert {k: v for k, v in after["features"].items() if k != "discussions"} == \
        {k: v for k, v in before["features"].items() if k != "discussions"}
    assert SETTINGS == before


def test_jobs_that_ignore_the_group_offer_no_test_option():
    """Weekly summary set to the test group would still go out to everyone."""
    live = {**SETTINGS, "features": {"roundup": {"enabled": True, "groups": ["test"]}}}
    row = phone_admin.build(settings=live, copy={"features": {"roundup": "R"}}, routings=[], topics=[], messages=[],
                            stock={}, today=date(2026, 12, 11))["features"][0]
    assert (row["state"], row["choices"]) == ("main", ["off", "main"])
    with pytest.raises(ValueError):
        phone_admin.set_feature(SETTINGS, "roundup", "test", ALLOWED)


def test_points_merge_and_refuse_unknown_or_bad_values():
    after = phone_admin.set_points(SETTINGS, {"prompt_reply": 4}, {"prompt_reply"})
    assert after["gamification"] == {"prompt_reply": 4, "streak_milestones": [7, 14]}
    for bad in ({"other": 1}, {"prompt_reply": -1}, {"prompt_reply": "4"}, {"prompt_reply": True}):
        with pytest.raises(ValueError):
            phone_admin.set_points(SETTINGS, bad, {"prompt_reply"})


def test_games_show_state_stock_and_the_next_game():
    copy = {"games": {"trivia_round": {"name": "T", "stock": "{n} ready"}, "free_games": {"name": "F", "note": "at {time}"}}}
    rows = [{"message_type": "trivia_round", "status": "cancelled", "id": 1}, {"message_type": "trivia_round", "status": "scheduled", "id": 2}]
    games = phone_admin.build(settings=SETTINGS, copy=copy, routings=[], topics=[], messages=rows,
                              stock={"trivia_round": 65}, today=date(2026, 12, 11))["games"]
    assert (games[0]["stock"], games[0]["feature"], games[0]["next"]["id"]) == ("65 ready", None, 2)
    assert (games[1]["state"], games[1]["next"], games[1]["note"], games[1]["planned"]) == ("off", None, "at 10:00", False)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from dashboard import app as dash
    (tmp_path / "settings.yaml").write_text(yaml.safe_dump(SETTINGS))
    monkeypatch.setattr(dash, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(dash, "RELOAD_FLAG", tmp_path / "reload")
    monkeypatch.setattr(dash, "DASHBOARD_PASSWORD", "test-only")
    with TestClient(dash.app) as c:
        yield c, tmp_path / "settings.yaml"


def test_phone_changes_need_a_login(client):
    c, file = client
    assert c.post("/api/phone/feature", json={"key": "trivia", "state": "off"}).status_code == 401
    assert c.post("/api/phone/points", json={"prompt_reply": 4}).status_code == 401
    assert yaml.safe_load(file.read_text()) == SETTINGS


def test_saving_from_phone_or_desktop_never_drops_other_features(client):
    c, file = client
    c.post("/login", data={"password": "test-only"})
    assert c.post("/api/phone/feature", json={"key": "free_games", "state": "test"}).status_code == 200
    assert c.post("/api/phone/feature", json={"key": "nope", "state": "off"}).status_code == 400
    assert c.post("/api/settings/features", json={"roundup": {"enabled": True, "groups": ["main"]}}).status_code == 200
    assert c.post("/api/settings/gamification", json={"prompt_reply": 9}).status_code == 200
    saved = yaml.safe_load(file.read_text())
    assert saved["features"]["free_games"] == {"enabled": True, "groups": ["test"]}
    assert saved["features"]["trivia"] == SETTINGS["features"]["trivia"]
    assert saved["features"]["emoji_puzzle"] == SETTINGS["features"]["emoji_puzzle"]
    assert saved["features"]["roundup"]["enabled"] is True
    assert saved["gamification"] == {"prompt_reply": 9, "streak_milestones": [7, 14]}


def test_a_release_keeps_what_was_changed_on_the_server(tmp_path):
    """Runs the real script the way deploy.sh does: save, git reset --hard, apply."""
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=tmp_path, check=True, capture_output=True)

    def script(action):
        subprocess.run([sys.executable, Path(preserve_settings.__file__).resolve(), action, tmp_path / "c"], cwd=tmp_path, check=True)

    file = tmp_path / "config" / "settings.yaml"
    file.parent.mkdir()
    git("init", "-q")
    file.write_text(yaml.safe_dump({**SETTINGS, "new_default": 1}))
    git("add", "config"); git("commit", "-qm", "next release")
    git("branch", "next")
    file.write_text(yaml.safe_dump(SETTINGS))
    git("commit", "-qam", "running release")
    live = phone_admin.set_feature(SETTINGS, "trivia", "off", ALLOWED)
    live["holiday_blackouts"] = [{"date": "2026-12-25", "name": "x"}]
    file.write_text(yaml.safe_dump(live))
    script("save")
    git("reset", "--hard", "next")
    script("apply")
    assert yaml.safe_load(file.read_text()) == {**live, "new_default": 1}


def test_deploy_saves_before_the_reset_and_applies_after():
    text = Path("scripts/deploy.sh").read_text()
    assert text.index("preserve_settings.py save") < text.index("git reset --hard origin/main --quiet") \
        < text.index("preserve_settings.py apply") < text.index("systemctl restart")
