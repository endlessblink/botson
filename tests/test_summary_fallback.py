"""WhatsApp summary: Codex first with a short budget, then the Claude CLI, and a timed-out CLI
leaves nothing running (2026-11-30: Codex answered after 5 minutes, its child outlived the kill).
No live model calls: the providers are fakes or local shell scripts."""

import asyncio
import os
import stat
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from bot.utils import config
from dashboard import app as dash


def test_the_budgets_fit_inside_what_botty_waits():
    budgets = dash._summary_budgets()
    assert [p for p, _ in budgets] == ["codex", "claude"]
    botty_wait_s = 240  # Botty: botsonSummarizer maxWaitMs
    assert sum(s for _, s in budgets) <= botty_wait_s - 30
    assert dict(budgets)["codex"] < (config.get_settings()["llm"]["cli_timeouts"]["codex_seconds"])


def test_a_slow_codex_falls_back_to_claude_in_time(monkeypatch):
    calls = []

    async def slow_codex(prompt, *, timeout, context):
        calls.append(("codex", timeout, context))
        await asyncio.sleep(0.2)
        raise RuntimeError(f"Codex CLI timed out after {timeout}s")

    async def claude(prompt, *, timeout, context):
        calls.append(("claude", timeout, context))
        return "• סיכום"

    monkeypatch.setattr(dash, "_generate_via_codex_cli", slow_codex)
    monkeypatch.setattr(dash, "_generate_via_cli", claude)
    started = time.monotonic()
    summary, provider, attempts = asyncio.run(dash._summarize_with_fallback("x"))
    assert (summary, provider) == ("• סיכום", "claude") and time.monotonic() - started < 2
    assert [c[0] for c in calls] == ["codex", "claude"] and calls[0][1] == dict(dash._summary_budgets())["codex"]
    assert calls[1][2] == "whatsapp-summary" and attempts[0].startswith("codex ") and "timed out" in attempts[0]


def test_codex_answering_in_time_is_used(monkeypatch):
    monkeypatch.setattr(dash, "_generate_via_codex_cli", AsyncMock(return_value="• מקודקס"))
    claude = AsyncMock(return_value="x")
    monkeypatch.setattr(dash, "_generate_via_cli", claude)
    assert asyncio.run(dash._summarize_with_fallback("x"))[:2] == ("• מקודקס", "codex")
    claude.assert_not_awaited()


def test_when_both_fail_the_admin_alert_names_both_with_their_times(monkeypatch):
    monkeypatch.setattr(dash, "_generate_via_codex_cli", AsyncMock(side_effect=RuntimeError("Codex CLI timed out after 75s")))
    monkeypatch.setattr(dash, "_generate_via_cli", AsyncMock(side_effect=RuntimeError("CLI error (rc=1)")))
    alert = AsyncMock()
    monkeypatch.setattr("bot.utils.admin_alerts.notify_admins", alert)
    dash._WA_SUMMARY_JOBS["j1"] = {"status": "pending", "created": time.time()}
    asyncio.run(dash._run_whatsapp_summary_job("j1", "x"))
    job = dash._WA_SUMMARY_JOBS.pop("j1")
    assert job["status"] == "failed" and "codex" in job["error"] and "claude" in job["error"]
    text = alert.await_args.args[1]
    assert "codex 0s: Codex CLI timed out after 75s" in text and "claude 0s: CLI error" in text


def test_the_job_records_which_provider_wrote_it(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(dash, "_generate_via_codex_cli", AsyncMock(side_effect=RuntimeError("timed out")))
    monkeypatch.setattr(dash, "_generate_via_cli", AsyncMock(return_value="• ok"))
    dash._WA_SUMMARY_JOBS["j2"] = {"status": "pending", "created": time.time()}
    info = []
    monkeypatch.setattr(dash.logger, "info", lambda msg, *args: info.append(msg % args))
    asyncio.run(dash._run_whatsapp_summary_job("j2", "x"))
    job = dash._WA_SUMMARY_JOBS.pop("j2")
    assert job["status"] == "done" and job["provider"] == "claude" and job["summary"] == "• ok"
    assert any("done by claude in" in line and "codex 0s: timed out" in line for line in info)


# ── a timed-out CLI leaves no process behind ──

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers kill(0): it is dead for our purpose
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split()[2] != "Z"
    except OSError:
        return False


@pytest.fixture
def wrapper(tmp_path):
    """A fake 'codex' / 'claude': a wrapper that starts a long child (like the node wrapper) and waits."""
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "fake-cli"
    script.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script, pidfile


@pytest.mark.real_cli_runner
def test_a_codex_timeout_kills_the_child_too(monkeypatch, wrapper, tmp_path):
    script, pidfile = wrapper
    monkeypatch.setattr(dash, "_codex_binary_path", lambda: str(script))
    monkeypatch.setattr(dash, "_ensure_codex_home_dir", lambda *a, **k: None)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out after 1s"):
        asyncio.run(dash._generate_via_codex_cli("x", timeout=1))
    assert time.monotonic() - started < 10
    child = int(pidfile.read_text())
    time.sleep(0.2)
    assert not _alive(child), "the CLI's child kept running after the timeout"


@pytest.fixture
def where_codex_runs(monkeypatch, tmp_path):
    """A stand-in codex that answers with its --cd folder, its own folder, and the names of the files in both."""
    script = tmp_path / "fake-codex"
    script.write_text(
        "#!/bin/sh\n"
        'while [ $# -gt 0 ]; do case "$1" in --cd) cd_dir=$2; shift 2 ;; --output-last-message) out=$2; shift 2 ;; *) shift ;; esac; done\n'
        'cat > /dev/null\n'
        '{ echo "$cd_dir"; pwd; ls -A "$cd_dir" .; } > "$out"\n')
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(dash, "_codex_binary_path", lambda: str(script))
    monkeypatch.setattr(dash, "_ensure_codex_home_dir", lambda *a, **k: None)
    monkeypatch.setattr(dash, "_generate_via_cli", AsyncMock(side_effect=AssertionError("codex should have answered")))


@pytest.mark.real_cli_runner
def test_bottys_requests_run_codex_away_from_this_repos_agent_rules(where_codex_runs):
    """24-25.12.2026: Codex started in the repo, obeyed AGENTS.md ("read the real chat before any group-content
    proposal") and refused to write Botty's trivia."""
    answer, provider, _ = asyncio.run(dash._summarize_with_fallback("x"))
    cd_dir, cwd, *files = answer.splitlines()
    repo = dash.BASE_DIR.parent.resolve()
    for folder in (cd_dir, cwd):
        assert repo not in [Path(folder), *Path(folder).parents], f"codex ran inside the repo: {folder}"
        assert not Path(folder).exists(), "the empty folder was left behind"
    assert provider == "codex" and not {"AGENTS.md", "CLAUDE.md", "config"} & set(files)


@pytest.mark.real_cli_runner
def test_the_dashboards_own_generation_still_runs_codex_in_the_repo(where_codex_runs):
    answer = asyncio.run(dash._generate_via_codex_cli("x", timeout=10))
    assert Path(answer.splitlines()[0]).resolve() == dash.BASE_DIR.parent.resolve() and "AGENTS.md" in answer


@pytest.mark.real_cli_runner
def test_a_claude_timeout_kills_the_child_too(monkeypatch, wrapper):
    script, pidfile = wrapper
    real = asyncio.create_subprocess_exec

    async def as_fake(cmd, *args, **kw):  # run the fake instead of the real claude
        return await real(str(script), **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", as_fake)
    with pytest.raises(RuntimeError, match="timed out after 1s"):
        asyncio.run(dash._generate_via_cli("x" * 70_000, timeout=1))  # long: goes in on stdin
    child = int(pidfile.read_text())
    time.sleep(0.2)
    assert not _alive(child)
