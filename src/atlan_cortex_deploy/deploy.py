"""Stage 3 — deploy the plan to Snowflake.

Order matters:
  1. infrastructure (db/schema/stage)
  2. PUT each semantic-model YAML to the stage
  3. PUT each skill's SKILL.md folder to the stage
  4. CREATE AGENT per the plan (SQL DDL, or REST API if configured)

The agent's analyst tools point at the staged model YAMLs (step 2) and its
skills point at the staged SKILL.md folders (step 3), so those must exist first.
"""

from __future__ import annotations

import json
from pathlib import Path

from rich.console import Console

from .build import DeploymentPlan
from .snowflake_session import SnowflakeSession

console = Console()


def deploy_plan(plan: DeploymentPlan) -> dict:
    sf = plan.config.snowflake
    results: dict = {"created": [], "errors": []}

    with SnowflakeSession(sf) as sess:
        sess.execute(f"USE WAREHOUSE {sf.warehouse}", echo=True)

        console.rule("[bold]1) Infrastructure")
        sess.execute_script(plan.infra_sql)

        console.rule("[bold]2) Stage semantic models")
        for sm in plan.staged_models:
            sess.put_file(sm.local_path, sm.stage_dir)
            results["created"].append({"semantic_model": sm.stage_ref})

        console.rule("[bold]3) Stage agent skills")
        if plan.skills:
            for sk in plan.skills:
                sess.put_file(sk.local_md, sk.stage_dir)
                results["created"].append({"skill": sk.name, "path": sk.source_path})
        else:
            console.print("   [yellow]no skills to stage[/yellow]")

        console.rule("[bold]4) Cortex Agents")
        for ag in plan.agents:
            try:
                if plan.config.deployment.use_rest_api:
                    _create_agent_rest(sess, plan, ag)
                else:
                    try:
                        sess.execute(ag.create_sql, echo=True)
                    except Exception as e_sql:  # noqa: BLE001
                        # `skills` in CREATE ... FROM SPECIFICATION is newer/less
                        # documented than the REST PUT path. If CREATE rejects an
                        # agent that has skills, fall back to the REST API (the
                        # documented method for attaching skills).
                        if ag.skill_names:
                            console.print(
                                f"   [yellow]SQL CREATE failed ({e_sql}); retrying "
                                f"{ag.fqn} via the Cortex Agents REST API…[/yellow]"
                            )
                            _create_agent_rest(sess, plan, ag)
                        else:
                            raise
                console.print(f"   [green]✓ agent {ag.fqn}[/green]")
                results["created"].append({"agent": ag.fqn})
            except Exception as e:  # noqa: BLE001
                console.print(f"   [red]✗ agent {ag.fqn}: {e}[/red]")
                results["errors"].append({"agent": ag.fqn, "error": str(e)})

    _write_results(plan.config.build_dir / "deploy" / "deploy_result.json", results)
    return results


def _create_agent_rest(sess: SnowflakeSession, plan: DeploymentPlan, ag) -> None:
    """Create an agent via the REST API using the connector's token.

    Endpoint: POST /api/v2/databases/{db}/schemas/{schema}/agents?createMode=orReplace
    """
    import httpx

    sf = plan.config.snowflake
    agent_db = sf.agent_database or sf.database
    agent_schema = sf.agent_schema or sf.schema
    url = f"https://{sess.host()}/api/v2/databases/{agent_db}/schemas/{agent_schema}/agents"
    headers = {
        "Authorization": f'Snowflake Token="{sess.rest_token()}"',
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    r = httpx.post(url, params={"createMode": "orReplace"},
                   headers=headers, json=ag.rest_payload, timeout=120)
    if r.status_code >= 300:
        raise RuntimeError(f"REST create agent HTTP {r.status_code}: {r.text[:300]}")


def _write_results(path: Path, results: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results, indent=2))
    n_ok = len(results["created"])
    n_err = len(results["errors"])
    color = "green" if not n_err else "yellow"
    console.print(f"\n[bold {color}]Deploy complete: {n_ok} objects created, {n_err} errors.[/bold {color}]")
    console.print(f"[dim]Result → {path}[/dim]")
