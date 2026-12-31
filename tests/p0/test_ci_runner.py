"""CI acceptance runner contract: exit codes 0/1/2 and artifacts."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci_acceptance.py"


def test_missing_tool_is_inconclusive(tmp_path):
    r = subprocess.run(
        [sys.executable, str(RUNNER), "--python", "/nonexistent/python",
         "--junit", str(tmp_path / "results.xml"), "--summary", str(tmp_path / "summary.md")],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert r.returncode == 2
    assert "INCONCLUSIVE" in r.stderr


def test_full_ci_run_passes_and_writes_artifacts(tmp_path):
    junit = tmp_path / "results.xml"
    summary = tmp_path / "summary.md"
    r = subprocess.run(
        [sys.executable, str(RUNNER), "--python", sys.executable,
         "--junit", str(junit), "--summary", str(summary)],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[PASS] ruff lint" in r.stdout
    assert "[PASS] static UI syntax" in r.stdout
    assert "[PASS] unit + P0/P1 tests" in r.stdout
    assert "[PASS] P1 end-to-end acceptance" in r.stdout
    assert junit.exists() and "<testsuite" in junit.read_text(encoding="utf-8")
    assert "结论: 通过" in summary.read_text(encoding="utf-8")
