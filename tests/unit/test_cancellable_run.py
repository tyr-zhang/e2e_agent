"""Cancellation and timeout kill the whole process group, and a normal exit is
never mistaken for an interruption. Uses real child processes, no browser."""

from __future__ import annotations

import sys
import threading
import time

from webprobe.execute.process import request_cancel, run_cancellable


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_normal_exit_is_not_interrupted(tmp_path):
    done = run_cancellable(_py("print('ok')"), env={}, cwd=str(tmp_path),
                           run_dir=tmp_path, timeout=20)
    assert done.returncode == 0
    assert done.cancelled is False and done.timed_out is False
    assert "ok" in done.stdout


def test_cancel_marker_stops_a_running_child(tmp_path):
    threading.Timer(1.0, lambda: request_cancel(tmp_path)).start()
    started = time.monotonic()
    done = run_cancellable(_py("import time; time.sleep(60)"), env={}, cwd=str(tmp_path),
                           run_dir=tmp_path, timeout=120)
    assert done.cancelled is True
    assert time.monotonic() - started < 30  # well before the child would have finished


def test_timeout_stops_a_running_child(tmp_path):
    done = run_cancellable(_py("import time; time.sleep(60)"), env={}, cwd=str(tmp_path),
                           run_dir=tmp_path, timeout=2)
    assert done.timed_out is True and done.cancelled is False


def test_stale_cancel_marker_from_earlier_run_is_cleared(tmp_path):
    request_cancel(tmp_path)  # left over from a previous, already-finished run
    done = run_cancellable(_py("print('fresh')"), env={}, cwd=str(tmp_path),
                           run_dir=tmp_path, timeout=20)
    assert done.cancelled is False and done.returncode == 0


def test_child_process_group_is_killed(tmp_path):
    """Regression for orphaned browsers: the grandchild must die with the group."""
    import os

    pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time, pathlib;"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"pathlib.Path(r'{pid_file}').write_text(str(p.pid));"
        "time.sleep(60)"
    )
    run_cancellable(_py(code), env={}, cwd=str(tmp_path), run_dir=tmp_path, timeout=3)
    grandchild = int(pid_file.read_text())
    time.sleep(0.5)
    try:
        os.kill(grandchild, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert alive is False
