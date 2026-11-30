import os

import pytest

os.environ.setdefault("DASHBOARD_PASSWORD", "test-dashboard-password")

# ── No test may ever start a real `claude` or `codex` (they run on Noam's own accounts). ──
# Layer 1: the generation runners raise unless the test replaced them. Tests that check a runner
# itself mark it `real_cli_runner` and run it against a stand-in program.
# Layer 2: whatever runs, a process whose program is `claude` or `codex` is refused.

_RUNNERS = {
    "dashboard.app": ("_generate_via_cli", "_generate_via_codex_cli"),
    "dashboard.event_picture": ("_read_with_codex", "_read_with_claude"),
}
_REAL_CLIS = {"claude", "codex"}


def pytest_configure(config):
    config.addinivalue_line("markers", "real_cli_runner: the test runs a CLI runner itself, against a stand-in program")


def _refuse(name):
    async def runner(*_a, **_k):
        raise AssertionError(f"{name} was called without being faked: a test must never reach a real AI CLI")
    return runner


@pytest.fixture(autouse=True)
def _no_real_ai_cli(request, monkeypatch):
    import asyncio
    import importlib

    if not request.node.get_closest_marker("real_cli_runner"):
        for module, names in _RUNNERS.items():
            try:
                mod = importlib.import_module(module)
            except Exception:  # a test run that never loads the dashboard
                continue
            for name in names:
                if hasattr(mod, name):
                    monkeypatch.setattr(mod, name, _refuse(f"{module}.{name}"))

    real_exec = asyncio.create_subprocess_exec

    async def guarded_exec(program, *args, **kwargs):
        if os.path.basename(str(program)) in _REAL_CLIS:
            raise AssertionError(f"a test tried to start the real {os.path.basename(str(program))} CLI")
        return await real_exec(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", guarded_exec)
    yield
