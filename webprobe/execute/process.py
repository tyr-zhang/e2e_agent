"""Run a pytest subprocess that can be cancelled or timed out (README §已知限制).

Cancellation is a marker file, not shared state: the job thread and the web
request may live in different processes, and a marker survives a restart. The
child runs in its own process group, so a kill reaches the Chromium instances
pytest-playwright starts, not only pytest itself.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

CANCEL_FILE = "CANCEL"
POLL_S = 0.5


@dataclass
class Completed:
    returncode: int | None
    stdout: str
    stderr: str
    cancelled: bool = False
    timed_out: bool = False


def request_cancel(run_dir: Path) -> None:
    (run_dir / CANCEL_FILE).write_text("cancel requested\n", encoding="utf-8")


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()


def run_cancellable(cmd: list[str], *, env: dict, cwd: str, run_dir: Path,
                    timeout: float) -> Completed:
    (run_dir / CANCEL_FILE).unlink(missing_ok=True)
    proc = subprocess.Popen(cmd, env=env, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = proc.communicate(timeout=POLL_S)
            return Completed(proc.returncode, out or "", err or "")
        except subprocess.TimeoutExpired:
            pass
        if (run_dir / CANCEL_FILE).exists():
            _kill_group(proc)
            out, err = proc.communicate()
            return Completed(proc.returncode, out or "", err or "", cancelled=True)
        if time.monotonic() > deadline:
            _kill_group(proc)
            out, err = proc.communicate()
            return Completed(proc.returncode, out or "", err or "", timed_out=True)
