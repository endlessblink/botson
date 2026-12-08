"""Bot-side Codex CLI call (read-only, non-interactive).

The dashboard has its own runner (dashboard/app.py:_generate_via_codex_cli); the
bot process does not import the dashboard, so this is the same invocation for
bot jobs. Returns None on any failure so callers can try the next provider.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from .cli_home import codex_cli_env, kill_process_tree, log_cli_timing
from .redaction import redact_sensitive

logger = logging.getLogger(__name__)


def codex_binary() -> str | None:
    system = "/usr/bin/codex"  # the host install; the botson user's npm copy can lag behind
    if os.path.isfile(system) and os.access(system, os.X_OK):
        return system
    return shutil.which("codex")


async def run_codex(prompt: str, *, timeout: int, context: str) -> str | None:
    binary = codex_binary()
    if not binary:
        logger.warning("[%s] codex CLI not installed", context)
        return None
    fd, output_path = tempfile.mkstemp(prefix="botson-codex-", suffix=".txt")
    os.close(fd)
    # An empty folder, not the repo: Codex loads the repo's AGENTS.md, whose rules for
    # interactive agents ("no copy without a verified chat feed") made it return nothing.
    workdir = tempfile.mkdtemp(prefix="botson-codex-cwd-")
    cmd = [binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--cd", workdir,
           "--output-last-message", output_path, "-"]
    model = os.getenv("BOTSON_CODEX_MODEL", "").strip()
    if model:
        cmd[2:2] = ["--model", model]
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=codex_cli_env(), start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(prompt.encode("utf-8")), timeout=timeout)
        except asyncio.TimeoutError:
            kill_process_tree(proc)
            await proc.wait()
            log_cli_timing("codex", "TIMEOUT", time.monotonic() - started, context)
            return None
        log_cli_timing("codex", "ok" if proc.returncode == 0 else "error", time.monotonic() - started, context)
        if proc.returncode != 0:
            logger.warning("[%s] codex CLI failed rc=%s: %s", context, proc.returncode,
                           redact_sensitive(stderr.decode(errors="replace"))[:300])
            return None
        out = Path(output_path).read_text(encoding="utf-8").strip() or stdout.decode(errors="replace").strip()
        return out or None
    except Exception as error:  # noqa: BLE001 - a failed provider hands over to the next one
        logger.warning("[%s] codex CLI error: %s", context, redact_sensitive(str(error))[:300])
        return None
    finally:
        Path(output_path).unlink(missing_ok=True)
        shutil.rmtree(workdir, ignore_errors=True)
