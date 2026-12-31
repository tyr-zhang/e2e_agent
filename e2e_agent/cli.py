"""Command-line entry point for the P0 kernel."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import typer

from .engine.orchestrator import Runtime
from .models import Budget, Platform
from .storage import Store

app = typer.Typer(help="E2E Agent — dual-graph autonomous end-to-end testing")


@app.command()
def run(
    product: str = typer.Option("demo", help="product name"),
    url: str = typer.Option("http://127.0.0.1:8766", help="target entry URL"),
    env: str = typer.Option("test", help="environment level: local|test|staging|production"),
    goal: str = typer.Option("验证首页、订单、商品页面可用且无控制台错误", help="test goal"),
    role: str = typer.Option("customer"),
    db: str = typer.Option("e2e_agent.db"),
    evidence_dir: str | None = typer.Option(None),
    max_tokens: int = typer.Option(200000),
    max_turns: int = typer.Option(60),
    workers: int = typer.Option(1),
    roles_json: str | None = typer.Option(None, help="JSON map of role -> {username,password}"),
    json_out: str | None = typer.Option(None, help="write report JSON to this path"),
):
    """Run a complete exploration task and print the report."""
    store = Store(db)
    rt = Runtime(store, evidence_dir=evidence_dir)
    roles = json.loads(roles_json) if roles_json else {}
    target_id = asyncio.run(rt.app.ensure_target(
        product, Platform.WEB, env, url, scope=[url], roles=roles,
    ))
    task_id = asyncio.run(rt.manager.create_task(
        goal=goal, description="", target_id=target_id, role=role,
        budget=Budget(max_tokens=max_tokens, max_turns=max_turns),
    ))
    report = asyncio.run(rt.run_task_until_done(task_id, workers=workers))
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if json_out:
        Path(json_out).write_text(text, encoding="utf-8")
    typer.echo(text)
    store.close()


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8767),
    db: str = typer.Option("e2e_agent.db"),
):
    """Start the FastAPI + SSE server."""
    import uvicorn

    from .web import create_app

    store = Store(db)
    uvicorn.run(create_app(Runtime(store)), host=host, port=port)


@app.command()
def demo(
    url: str = typer.Option("http://127.0.0.1:8766"),
    db: str = typer.Option(":memory:"),
):
    """Run a short demo against the built-in demo_target (start it separately)."""
    run(product="demo", url=url, db=db, goal="验证首页、订单与商品页面")
