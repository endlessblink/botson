"""Botty's trivia waits for approval: the phone hears it once, and once more before the game.

Noam 1.1.2027: "אולי כדאי הלוח ישלח לי הודעה בנוטיפיקציה, אז אני אוכל לדעת על זה בלי שאתה תצטרך לענות"
"""
import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from bot.scheduler import trivia_alerts as alerts
from bot.utils import botty_api, web_push
from bot.utils.copy import load_copy

ROOT = Path(__file__).parent.parent
SETTINGS = yaml.safe_load((ROOT / "config/settings.yaml").read_text(encoding="utf-8"))
WHEN = "יום שישי 20:30"
FIRST = load_copy("phone_events", "push_trivia", when=WHEN)
AGAIN = load_copy("phone_events", "push_trivia_reminder", when=WHEN)


class World:
    def __init__(self, monkeypatch, tmp_path):
        self.status, self.phones, self.pushes, self.down = "pending", 1, [], False
        monkeypatch.setattr(alerts, "STATE_PATH", str(tmp_path / "data" / "trivia.json"))
        monkeypatch.setattr(alerts, "alerts_cfg", lambda: SETTINGS["trivia_alerts"])
        monkeypatch.setattr(alerts, "_now", lambda: self.now)
        monkeypatch.setattr(botty_api, "request", self._draft)
        monkeypatch.setattr(web_push, "notify", self._notify)

    async def _draft(self, method, path, body=None):
        assert (method, path) == ("GET", "/api/whatsapp/trivia/draft")
        if self.down:
            raise botty_api.BottyUnavailable("x")
        if self.status == "none":
            return {"status": "none", "questions": []}
        return {"status": self.status, "gameDate": "2027-01-08", "when": WHEN,
                "questions": [{"question": "סוד", "options": ["א", "ב"]}]}

    async def _notify(self, db, title, body, url="/questions", **_):
        if self.phones:
            self.pushes.append((title, body, url))
        return self.phones

    def at(self, *clocks):
        for day, hhmm in clocks:
            hour, minute = map(int, hhmm.split(":"))
            self.now = datetime(2027, 1, day, hour, minute, tzinfo=alerts._TZ)
            asyncio.run(alerts.check_trivia_approval(SimpleNamespace(bot_data={"db": object()})))
        return [body for _, body, _ in self.pushes]


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path)


def test_once_when_it_waits_and_once_before_the_game(world):
    assert world.at((7, "20:05"), (7, "20:10"), (8, "09:00"), (8, "16:25")) == [FIRST]
    assert world.at((8, "16:30"), (8, "16:35"), (8, "20:25")) == [FIRST, AGAIN]
    assert world.at((8, "20:30"), (8, "21:00")) == [FIRST, AGAIN]


@pytest.mark.parametrize("status", ["approved", "cancelled", "failed", "expired", "none"])
def test_nothing_when_nothing_waits(world, status):
    world.status = status
    assert world.at((7, "20:05"), (8, "17:00")) == []


def test_no_reminder_after_approval(world):
    world.at((7, "20:05"))
    world.status = "approved"
    assert world.at((8, "17:00")) == [FIRST]


def test_questions_that_come_late_bring_one_notification(world):
    assert world.at((8, "18:00"), (8, "18:05")) == [AGAIN]


def test_a_phone_turned_on_later_still_hears_it(world):
    world.phones = 0
    world.at((7, "20:05"))
    world.phones = 1
    assert world.at((8, "09:00"), (8, "09:05")) == [FIRST]


def test_botty_not_answering_is_quiet_and_tried_again(world):
    world.down = True
    assert world.at((7, "20:05")) == []
    world.down = False
    assert world.at((7, "20:10")) == [FIRST]


def test_the_text_is_general_and_the_tap_opens_the_trivia(world):
    world.at((7, "20:05"), (8, "17:00"))
    for title, body, url in world.pushes:
        assert "סוד" not in title + body and "missing" not in title + body
        assert url == "/questions?trivia=2027-01-08#more/trivia"


def test_saving_settings_does_not_stop_the_check(monkeypatch):
    from bot import main

    jobs = {name: MagicMock() for name in ("trivia_approval_alert", "event_pin_sync", "weekly_roundup")}
    for name, job in jobs.items():
        job.name = name
    app = SimpleNamespace(job_queue=SimpleNamespace(jobs=lambda: list(jobs.values())), bot_data={})
    monkeypatch.setattr(main, "setup_jobs", lambda app: None)
    monkeypatch.setattr(main.question_bank, "setup_jobs", lambda app: None)
    asyncio.run(main._reload_config(app))
    assert [name for name, job in jobs.items() if job.schedule_removal.called] == ["weekly_roundup"]


def test_night_notifications_have_no_sound(monkeypatch):
    from bot.utils import config

    monkeypatch.setattr(config, "get_settings", lambda: SETTINGS)
    at = lambda h, m: web_push._silent_now(datetime(2027, 1, 7, h, m))  # noqa: E731
    assert at(0, 0) and at(22, 0) and at(7, 59)
    assert not at(8, 0) and not at(20, 0) and not at(16, 30)
