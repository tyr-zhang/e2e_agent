"""The execution runner (design §5.4 + §7.2).

Runs the generated pytest-playwright suite as a subprocess (zero LLM cost),
then reruns failures up to 2 more times to separate consistent failures
from flaky ones. Retries are always visible in the report — flaky tests are
isolated, never silently forgiven (§7.2).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from ..schemas import RunResult, TestOutcome
from .process import run_cancellable


def run_suite(tests_dir: Path, run_dir: Path, base_url: str,
              markers: str = "not destructive",
              reruns: int = 2, timeout: int = 600,
              paths: list[Path] | None = None, read_only: bool = False,
              read_only_exempt_paths: list[str] | None = None) -> RunResult:
    run_dir.mkdir(parents=True, exist_ok=True)
    run_dir = run_dir.resolve()
    # the subprocess runs with cwd=tests_dir, so every path it receives must be absolute
    tests_dir = tests_dir.resolve()
    paths = [p.resolve() for p in paths] if paths else None
    (run_dir / "results.jsonl").write_text("", encoding="utf-8")
    env = dict(os.environ)
    env["WEBPROBE_TARGET_BASE_URL"] = base_url
    env["WEBPROBE_RUN_DIR"] = str(run_dir)
    env["WEBPROBE_READ_ONLY"] = "1" if read_only else "0"
    env["WEBPROBE_READ_ONLY_EXEMPT"] = json.dumps(read_only_exempt_paths or [])
    env["PYTEST_ADDOPTS"] = ""  # do not inherit the host's pytest options
    output_dir = run_dir / "test-results"
    started = time.monotonic()
    targets = [str(p) for p in (paths or [tests_dir])]
    # run from the tests dir: rootdir config there is the project's own,
    # not the host repo's (asyncio auto-mode would break sync fixtures)

    base_cmd = [
        sys.executable, "-m", "pytest", *targets,
        "-p", "webprobe.execute.plugin",
        "--tracing", "on",
        "--video", "retain-on-failure",
        "--output", str(output_dir),
        "-m", markers,
        "-o", "asyncio_mode=strict",
        "-q", "--no-header", "--tb=short",
    ]
    proc = run_cancellable(base_cmd, env=env, cwd=str(tests_dir), run_dir=run_dir,
                           timeout=timeout)
    note = ""
    if proc.cancelled:
        note = "\n[webprobe] 运行已被取消\n"
    elif proc.timed_out:
        note = f"\n[webprobe] 运行超过 {timeout}s 被终止\n"
    (run_dir / "pytest.log").write_text(proc.stdout + "\n--- stderr ---\n" + proc.stderr + note,
                                        encoding="utf-8")
    first = _read_results(run_dir)
    if proc.cancelled or proc.timed_out:
        # an interrupted run is incomplete: report what finished, mark the rest
        # as not run, and do not start reruns
        return _finish(first, run_dir, started,
                       interrupted="cancelled" if proc.cancelled else "timeout",
                       returncode=proc.returncode)
    if proc.returncode not in (0, 1):
        # collection/import/internal pytest error (exit 2..5): zero outcomes
        # is NOT a clean pass — surface it as an incomplete, failed execution
        tail = (proc.stdout or "") + "\n" + (proc.stderr or "")
        return _finish(first, run_dir, started, interrupted="error",
                       returncode=proc.returncode,
                       error_summary=_pytest_error_line(tail) or f"pytest 退出码 {proc.returncode}")

    # rerun failures to classify flaky (§7.2) — never to mask them
    failed_nodeids = [r["nodeid"] for r in first
                      if any(rec["outcome"] != "passed"
                             for rec in by_node_records(first, r["nodeid"]))]
    attempts: dict[str, list[str]] = {}
    interrupted: str | None = None
    error_summary: str = ""

    def _record_attempts(records: list[dict]) -> None:
        # one entry per test per attempt: a teardown-phase invariant failure
        # counts as a failed attempt just like a call-phase assertion failure
        for nodeid in {r["nodeid"] for r in records}:
            failed = any(rec["outcome"] != "passed" for rec in records
                         if rec["nodeid"] == nodeid)
            attempts.setdefault(nodeid, []).append("failed" if failed else "passed")

    _record_attempts(first)
    for attempt in range(reruns):
        if not failed_nodeids:
            break
        (run_dir / "results.jsonl").write_text("", encoding="utf-8")
        rerun_cmd = [
            sys.executable, "-m", "pytest", *failed_nodeids,
            "-p", "webprobe.execute.plugin",
            "--tracing", "off", "--video", "off",
            "--output", str(output_dir / f"rerun{attempt}"),
            "-o", "asyncio_mode=strict",
            "-q", "--no-header", "--tb=short",
        ]
        rerun = run_cancellable(rerun_cmd, env=env, cwd=str(tests_dir), run_dir=run_dir,
                                timeout=timeout)
        round_results = _read_results(run_dir)
        if rerun.cancelled or rerun.timed_out:
            interrupted = "cancelled" if rerun.cancelled else "timeout"
            break
        _record_attempts(round_results)
        failed_nodeids = [r["nodeid"] for r in round_results
                          if any(rec["outcome"] != "passed"
                                 for rec in by_node_records(round_results, r["nodeid"]))]

    return _finish(first, run_dir, started, attempts=attempts, interrupted=interrupted,
                   error_summary=error_summary)


def _pytest_error_line(text: str) -> str:
    diagnostics = ("ImportError", "ModuleNotFoundError", "SyntaxError",
                   "internal error", "no tests ran", "usage error", "ERROR collecting")
    for marker in diagnostics:
        for line in text.splitlines():
            if marker in line:
                return line.strip()[:300]
    return ""


def _finish(first: list[dict], run_dir: Path, started: float,
            attempts: dict[str, list[str]] | None = None,
            interrupted: str | None = None,
            returncode: int | None = None,
            error_summary: str = "") -> RunResult:
    attempts = attempts or {}
    outcomes = []
    by_node: dict[str, list[dict]] = {}
    for record in first:
        by_node.setdefault(record["nodeid"], []).append(record)
    for nodeid, records in by_node.items():
        attempt_list = attempts.get(nodeid, [records[0]["outcome"]])
        failed_record = next((r for r in records if r["outcome"] != "passed"), None)
        if failed_record is None:
            final = "passed"
        elif "passed" in attempt_list:
            final = "flaky"
        else:
            final = "failed"
        source = failed_record or records[0]
        outcomes.append(TestOutcome(
            spec_id=source["spec_id"], test_node_id=nodeid,
            outcome=final, attempts=attempt_list,
            message=source.get("message", ""),
            invariant_violations=source.get("invariant_violations", []),
        ))
    return RunResult(
        run_id=run_dir.name,
        specs_run=[o.spec_id for o in outcomes],
        outcomes=outcomes,
        duration_s=round(time.monotonic() - started, 1),
        cost_usd=0.0,
        interrupted=interrupted,
        error_summary=error_summary,
    )


def by_node_records(records: list[dict], nodeid: str) -> list[dict]:
    return [r for r in records if r["nodeid"] == nodeid]


def _read_results(run_dir: Path) -> list[dict]:
    path = run_dir / "results.jsonl"
    if not path.exists():
        return []
    records = []
    seen = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        key = (record["nodeid"], record.get("when"))
        if key in seen:
            continue  # keep the first report per phase
        seen.add(key)
        records.append(record)
    return records
