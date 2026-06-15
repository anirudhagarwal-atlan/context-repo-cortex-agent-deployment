"""Stage 4 — post-deploy verification.

Confirms the staged model + skill files and the agents exist, and optionally
runs one natural-language question through the first agent via the Cortex Agents
run REST endpoint.
"""

from __future__ import annotations

from rich.console import Console

from .build import DeploymentPlan
from .snowflake_session import SnowflakeSession

console = Console()


def verify_deployment(plan: DeploymentPlan, *, ask: str | None = None) -> dict:
    sf = plan.config.snowflake
    report: dict = {"checks": []}

    with SnowflakeSession(sf) as sess:
        sess.execute(f"USE WAREHOUSE {sf.warehouse}", echo=False)

        console.rule("[bold]Stage files (models + skills)")
        files = sess.execute(f"LIST @{sf.fqn_stage}", echo=False)
        # LIST returns stage-relative paths like '<stage>/<slug>/model.yaml'.
        listed = {str(r[0]) for r in files}

        def _present(suffix: str) -> bool:
            return any(p.endswith(suffix) for p in listed)

        for sm in plan.staged_models:
            _check(report, f"model {sm.repo_slug}/model.yaml", _present(f"{sm.repo_slug}/model.yaml"))
        for sk in plan.skills:
            _check(report, f"skill {sk.name}", _present(f"{sk.repo_slug}/skills/{sk.capability}/SKILL.md"))

        console.rule("[bold]Agents")
        agent_db = sf.agent_database or sf.database
        agent_schema = sf.agent_schema or sf.schema
        shown = sess.execute(f"SHOW AGENTS IN SCHEMA {agent_db}.{agent_schema}", echo=False)
        existing = {str(r[1]).upper() for r in shown} if shown else set()
        for ag in plan.agents:
            _check(report, f"agent {ag.name}", ag.name.upper() in existing)

        if ask and plan.agents:
            console.rule(f"[bold]Test question → {plan.agents[0].name}")
            answer = _run_agent(sess, plan, plan.agents[0], ask)
            console.print(answer[:2000])
            report["test_answer"] = answer

    n_pass = sum(1 for c in report["checks"] if c["ok"])
    n_fail = len(report["checks"]) - n_pass
    color = "green" if not n_fail else "yellow"
    console.print(f"\n[bold {color}]Verify: {n_pass} passed, {n_fail} failed.[/bold {color}]")
    return report


def _run_agent(sess: SnowflakeSession, plan: DeploymentPlan, ag, question: str) -> str:
    import json
    import httpx

    sf = plan.config.snowflake
    agent_db = sf.agent_database or sf.database
    agent_schema = sf.agent_schema or sf.schema
    # ag.name is already upper-cased at generation so it matches the identifier
    # Snowflake stores for an unquoted CREATE AGENT.
    url = (
        f"https://{sess.host()}/api/v2/databases/{agent_db}/schemas/{agent_schema}"
        f"/agents/{ag.name}:run"
    )
    headers = {
        "Authorization": f'Snowflake Token="{sess.rest_token()}"',
        "Content-Type": "application/json",
        "Accept": "application/json",  # request a single JSON object, not an SSE stream
    }
    body = {
        "messages": [{"role": "user", "content": [{"type": "text", "text": question}]}],
        "stream": False,
    }
    r = httpx.post(url, headers=headers, json=body, timeout=300)
    if r.status_code >= 300:
        return f"[run failed HTTP {r.status_code}] {r.text[:400]}"
    # Extract the assistant text from the response content blocks.
    try:
        data = r.json()
        texts = []
        for msg in _as_list(data.get("messages") or data.get("response") or data):
            for block in _as_list(msg.get("content") if isinstance(msg, dict) else None):
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(block.get("text", ""))
        return "\n".join(t for t in texts if t) or json.dumps(data)[:1500]
    except Exception:
        return r.text[:1500]


def _as_list(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def _check(report: dict, label: str, ok: bool, detail: str = "") -> None:
    mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
    console.print(f"  {mark} {label}" + (f" [dim]{detail}[/dim]" if detail else ""))
    report["checks"].append({"label": label, "ok": ok, "detail": detail})
