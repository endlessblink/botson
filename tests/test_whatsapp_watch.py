"""Botty is down: said once, on the right things, and never for nothing.

Asked for 25.12.2026: no false alarms (quiet groups, nights, Shabbat, reconnects of a few minutes),
no repeated spam, and one "back to normal" notice.
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from bot.scheduler import whatsapp_watch as watch
from bot.utils import web_push
from bot.utils.copy import load_copy

ROOT = Path(__file__).parent.parent
SHIPPED = yaml.safe_load((ROOT / "config/settings.yaml").read_text(encoding="utf-8"))["whatsapp_watch"]
STEP = SHIPPED["interval_s"]


def working(account="111", connected=True):
    return {"status": "WORKING", "me": {"id": f"{account}:7@c.us"}, "engine": {"gows": {"found": True, "connected": connected}}}


SCAN = {"status": "SCAN_QR_CODE", "engine": {"gows": {"connected": False}}}
FAILED = {"status": "FAILED"}


class World:
    """Runs the job every STEP seconds on a fake clock and records what reached the operator."""

    def __init__(self, monkeypatch, tmp_path):
        self.now, self.session, self.app_up, self.pushes = 1_800_000_000.0, working(), True, []
        self.restart = AsyncMock()
        self.dm = AsyncMock()
        monkeypatch.setattr(watch, "STATE_PATH", str(tmp_path / "data" / "watch.json"))
        monkeypatch.setattr(watch, "_state", None)
        monkeypatch.setattr(watch, "watch_cfg", lambda: SHIPPED)
        monkeypatch.setattr(watch, "session_info", self._session)
        monkeypatch.setattr(watch, "restart_session", self.restart)
        monkeypatch.setattr(watch, "_app_answers", self._app)
        monkeypatch.setattr(watch, "time", SimpleNamespace(time=lambda: self.now))
        monkeypatch.setattr(watch.config, "ADMIN_IDS", [1])
        monkeypatch.setattr(web_push, "notify", self._notify)
        self.context = SimpleNamespace(bot=MagicMock(send_message=self.dm), bot_data={"db": object()})

    async def _session(self):
        if isinstance(self.session, Exception):
            raise self.session
        return self.session

    async def _app(self, url):
        assert url == SHIPPED["app_health_url"]
        return self.app_up

    async def _notify(self, db, title, body, url="/questions", **_):
        self.pushes.append(title)
        return 1

    def run(self, minutes, session=None):
        if session is not None:
            self.session = session

        async def checks():
            for _ in range(int(minutes * 60 / STEP)):
                self.now += STEP
                await watch.check_whatsapp_session(self.context)

        asyncio.run(checks())
        return self


@pytest.fixture
def world(monkeypatch, tmp_path):
    return World(monkeypatch, tmp_path).run(10)


def restart_botson(monkeypatch):
    monkeypatch.setattr(watch, "_state", None)


def titles(*keys):
    return [load_copy("phone_events", f"push_botti_{k}") for k in keys]


def test_a_logout_is_said_within_a_quarter_of_an_hour_and_once_when_back(world):
    world.run(14, SCAN)
    assert world.pushes == titles("title")
    world.run(60 * 5)
    assert world.pushes == titles("title")
    world.run(30, working())
    assert world.pushes == titles("title", "back_title")
    assert world.dm.await_count == 2


def test_two_days_down_is_one_alert_and_a_reminder_a_day(world):
    world.run(60 * 24 * 2, SCAN)
    assert world.pushes == titles("title", "title")


@pytest.mark.parametrize("bad", [SCAN, FAILED, {"status": "STARTING"}, OSError("refused"), working(connected=False)])
def test_a_short_reconnect_is_silent(world, bad):
    for _ in range(5):
        world.run(8, bad).run(20, working())
    assert world.pushes == [] and world.dm.await_count == 0


def test_days_without_any_message_are_silent(world):
    world.run(60 * 72)
    assert world.pushes == [] and world.dm.await_count == 0


def test_a_connection_that_keeps_dropping_is_said_once(world):
    """One good check between bad ones is not "back"."""
    for _ in range(20):
        world.run(6, SCAN).run(STEP / 60, working())
    assert world.pushes == titles("title")


def test_connected_on_paper_only_is_down(world):
    world.run(14, working(connected=False))
    assert world.pushes == titles("title")


def test_another_account_is_never_announced_as_back(world):
    world.run(20, SCAN).run(20, working("222"))
    assert world.pushes == titles("title", "wrong_title")
    world.run(10, working("111"))
    assert world.pushes == titles("title", "wrong_title", "back_title")


def test_a_wrong_account_after_a_botson_restart_is_still_wrong(world, monkeypatch):
    restart_botson(monkeypatch)
    world.run(20, working("222"))
    assert world.pushes == titles("wrong_title")


def test_bottys_app_down_is_said_and_a_release_is_not(world):
    world.app_up = False
    world.run(6)
    world.app_up = True
    world.run(10)
    assert world.pushes == []
    world.app_up = False
    world.run(20)
    assert world.pushes == titles("app_title")
    world.restart.assert_not_awaited()


def test_a_botson_restart_mid_outage_neither_repeats_nor_loses_back(world, monkeypatch):
    world.run(20, SCAN)
    restart_botson(monkeypatch)
    world.run(60)
    restart_botson(monkeypatch)
    world.run(10, working())
    assert world.pushes == titles("title", "back_title")


def test_after_a_server_restart_the_wait_starts_over(world, monkeypatch):
    """Trouble that was never announced is forgotten, however long Botson itself was off."""
    world.run(6, SCAN)
    world.now += 5 * 3600
    restart_botson(monkeypatch)
    world.run(6)
    assert world.pushes == []


def test_failed_is_restarted_once_then_the_alert_has_the_link_and_the_recovery_the_minutes(world, monkeypatch):
    monkeypatch.setattr(watch.config, "PUBLIC_DASHBOARD_URL", "https://botson.example")
    world.run(2, FAILED)
    assert world.restart.await_count == 0
    world.run(2)
    assert world.restart.await_count == 1
    world.run(10, SCAN)
    sent = world.dm.await_args.kwargs
    assert sent["chat_id"] == 1 and "https://botson.example/whatsapp" in sent["text"]
    world.run(4, working())
    assert world.dm.await_count == 2 and "16" in world.dm.await_args.kwargs["text"]
    assert world.restart.await_count == 1


def test_the_session_is_restarted_once_per_outage(world):
    world.run(60, FAILED)
    assert world.restart.await_count == 1
    assert world.pushes == titles("title")


def test_an_unreadable_or_unwritable_state_never_stops_the_alert(world, monkeypatch, tmp_path):
    Path(watch.STATE_PATH).write_text("{broken")
    restart_botson(monkeypatch)
    world.run(4)
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(watch, "STATE_PATH", str(tmp_path / "file" / "x.json"))
    world.run(20, SCAN)
    assert world.pushes == titles("title")


def test_only_the_needed_fields_are_kept(world):
    world.run(20, SCAN)
    assert set(json.loads(Path(watch.STATE_PATH).read_text())) == {"account", "alerted_at", "down_since", "told"}


def test_every_text_exists():
    keys = [k for k, *_ in watch._TEXTS.values()] + ["recovered"]
    assert not [k for k in keys if "missing" in load_copy("whatsapp_watch", k, status="X", url="u", minutes=1)]
    keys = [k for _, *push in watch._TEXTS.values() for k in push] + ["push_botti_back_title", "push_botti_back"]
    assert not [k for k in keys if "missing" in load_copy("phone_events", k)]


def test_the_app_check_reads_a_real_answer(monkeypatch):
    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url):
            if "dead" in url:
                raise OSError("refused")
            return SimpleNamespace(status_code=500 if "broken" in url else 200)

    monkeypatch.setattr(watch.httpx, "AsyncClient", Client)
    assert [asyncio.run(watch._app_answers(f"http://{h}/health")) for h in ("ok", "broken", "dead")] == [True, False, False]
