"""CI acceptance runner for E2E Agent (design §14 / §17).

Runs, in order:
  1. ruff lint on the new package and P0/P1 tests
  2. node --check on the static UI script
  3. pytest unit + P0/P1 suites with JUnit XML and Markdown summary
  4. P1 end-to-end acceptance (browser-driven operator workflow)

Exit codes follow the design's CI gate convention:
  0 — all checks passed
  1 — a check failed or was flaky
  2 — inconclusive (missing tool/dependency, or no tests collected)
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNIT_AND_P0 = ["tests/unit", "tests/p0"]
P1_ACCEPTANCE = "tests/p0/test_p1_acceptance.py"


def run(cmd: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> tuple[int, str]:
    e = os.environ.copy()
    if env:
        e.update(env)
    try:
        proc = subprocess.run(cmd, cwd=cwd, env=e, capture_output=True, text=True)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except OSError as exc:
        return 2, str(exc)


def check_tools(python: str) -> list[str]:
    missing = []
    if not Path(python).exists() and shutil.which(python) is None:
        missing.append(f"python: {python}")
    for tool in ("node",):
        if shutil.which(tool) is None:
            missing.append(tool)
    code, _ = run([python, "-c", "import pytest, playwright, fastapi, uvicorn"])
    if code != 0:
        missing.append("python dependencies (run `uv sync`)")
    return missing


def main() -> int:
    ap = argparse.ArgumentParser(description="E2E Agent CI acceptance runner")
    ap.add_argument("--python", default=str(ROOT / ".venv/bin/python"))
    ap.add_argument("--junit", default="results.xml")
    ap.add_argument("--summary", default="summary.md")
    ap.add_argument("--skip-e2e", action="store_true",
                    help="skip browser-dependent tests (still checks static syntax)")
    args = ap.parse_args()

    missing = check_tools(args.python)
    if missing:
        print("INCONCLUSIVE: missing tools: " + ", ".join(missing), file=sys.stderr)
        return 2

    started = time.monotonic()
    results: list[tuple[str, int, str]] = []

    def step(name: str, cmd: list[str]) -> None:
        code, out = run(cmd)
        results.append((name, code, out))
        status = "PASS" if code == 0 else "FAIL"
        print(f"[{status}] {name}")
        if code != 0:
            print(out[-4000:], file=sys.stderr)

    step("ruff lint", [args.python, "-m", "ruff", "check", "e2e_agent", "tests/p0"])
    step("static UI syntax", ["node", "--check", "e2e_agent/web/static/app.js"])

    pytest_cmd = [
        args.python, "-m", "pytest", *UNIT_AND_P0, "-q",
        "--ignore", "tests/p0/test_ci_runner.py",  # avoid recursive CI invocation
        "--junitxml", args.junit,
    ]
    if args.skip_e2e:
        pytest_cmd += ["-m", "not e2e"]
    step("unit + P0/P1 tests", pytest_cmd)
    if not args.skip_e2e:
        step("P1 end-to-end acceptance",
             [args.python, "-m", "pytest", P1_ACCEPTANCE, "-q"])

    elapsed = time.monotonic() - started
    failed = [r for r in results if r[1] != 0]
    summary_lines = [
        "# E2E Agent CI 验收结果",
        "",
        f"耗时: {elapsed:.1f}s",
        "",
        "| 检查 | 结果 |",
        "|---|---|",
        *[f"| {name} | {'通过' if code == 0 else '失败'} |" for name, code, _ in results],
        "",
        f"结论: {'通过' if not failed else '失败（' + str(len(failed)) + ' 项）'}",
    ]
    Path(args.summary).write_text("\n".join(summary_lines) + "\n", encoding="utf-8")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
