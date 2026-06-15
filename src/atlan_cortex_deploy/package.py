"""Stage 2b — write the plan to ``build/deploy/`` for review (no Snowflake needed).

Produces a fully self-describing, reviewable bundle:

    build/deploy/
        semantic_models/<slug>.yaml      <- staged Cortex Analyst models
        skills.jsonl                     <- skills corpus (one row per SKILL.md)
        sql/01_infra.sql
        sql/02_skills_table.sql
        sql/03_search_service.sql
        sql/04_agents.sql
        agents/<agent>.spec.yaml         <- agent FROM SPECIFICATION body
        agents/<agent>.rest.json         <- equivalent REST API payload
        DEPLOY.sql                       <- single runnable script (run from this dir)
        manifest.json                    <- summary of everything to be created

All ``PUT`` paths in the generated SQL are RELATIVE to this directory, so the
bundle is portable: run the SQL from ``build/deploy/`` with SnowSQL or
``snow sql -f`` (PUT is not supported in the Snowsight worksheet UI), or use the
``deploy`` command which PUTs files directly.
"""

from __future__ import annotations

import json
from pathlib import Path

from rich.console import Console

from .build import DeploymentPlan

console = Console()


def write_package(plan: DeploymentPlan, deploy_dir: Path) -> dict:
    sql_dir = deploy_dir / "sql"
    agents_dir = deploy_dir / "agents"
    sql_dir.mkdir(parents=True, exist_ok=True)
    agents_dir.mkdir(parents=True, exist_ok=True)

    # 01 infra
    _write(sql_dir / "01_infra.sql", _join(plan.infra_sql) or "-- create_infra: false\n")

    # 02 skills table + load (relative PUT path; run from build/deploy/)
    if plan.skills_load:
        skills_block = "\n".join([
            plan.skills_load.create_table,
            _rel_put(plan.skills_load.put),
            plan.skills_load.copy,
        ])
    else:
        skills_block = "-- no skills found across the repos — skills layer skipped\n"
    _write(sql_dir / "02_skills_table.sql", skills_block)

    # 03 search service
    _write(
        sql_dir / "03_search_service.sql",
        (plan.search_service_sql + "\n") if plan.search_service_sql
        else "-- no skills — Cortex Search service skipped\n",
    )

    # 04 agents
    agent_sql = []
    for ag in plan.agents:
        agent_sql.append(f"-- agent: {ag.fqn}  (repos: {', '.join(ag.repo_slugs)})")
        agent_sql.append(ag.create_sql)
        (agents_dir / f"{ag.name}.spec.yaml").write_text(ag.spec_yaml)
        (agents_dir / f"{ag.name}.rest.json").write_text(json.dumps(ag.rest_payload, indent=2))
    _write(sql_dir / "04_agents.sql", ("\n\n".join(agent_sql) + "\n") if agent_sql
           else "-- no agents (no semantic models found)\n")

    # PUT statements for the staged semantic models — RELATIVE to build/deploy/
    put_models = [
        f"PUT 'file://./semantic_models/{sm.staged_name}' @{plan.config.snowflake.fqn_stage} "
        f"AUTO_COMPRESS=FALSE OVERWRITE=TRUE;"
        for sm in plan.staged_models
    ]

    # DEPLOY.sql — single runnable script (run from build/deploy/ with SnowSQL / snow CLI)
    parts = [
        "-- ============================================================",
        "-- atlan-cortex-deploy — full deployment script",
        "-- RUN FROM THIS DIRECTORY (build/deploy/) with SnowSQL or",
        "--   snow sql -f DEPLOY.sql",
        "-- PUT is not supported in the Snowsight worksheet UI. Alternatively:",
        "--   atlan-cortex-deploy deploy",
        "-- ============================================================\n",
        f"USE WAREHOUSE {plan.config.snowflake.warehouse};\n",
        "-- 1) Infrastructure (warehouse must already exist)",
        _join(plan.infra_sql) or "-- (create_infra: false — skipped)",
        "\n-- 2) Stage the Cortex Analyst semantic models",
        _join(put_models) or "-- (no semantic models)",
        "\n-- 3) Skills table + corpus load",
        skills_block.rstrip(),
        "\n-- 4) Cortex Search service over the skills corpus",
        plan.search_service_sql or "-- (no skills — skipped)",
        "\n-- 5) Cortex Agents",
        "\n\n".join(ag.create_sql for ag in plan.agents) or "-- (no agents)",
    ]
    _write(deploy_dir / "DEPLOY.sql", "\n".join(parts) + "\n")

    manifest = _manifest(plan)
    (deploy_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))

    _print_summary(plan, deploy_dir)
    return manifest


def _rel_put(put_sql: str) -> str:
    """Render the {DEPLOY_DIR}-templated PUT as a path relative to build/deploy/."""
    return put_sql.replace("file://{DEPLOY_DIR}/", "file://./")


def _manifest(plan: DeploymentPlan) -> dict:
    sf = plan.config.snowflake
    return {
        "snowflake": {
            "account": sf.account,
            "database": sf.database,
            "schema": sf.schema,
            "stage": sf.fqn_stage,
            "warehouse": sf.warehouse,
        },
        "mode": plan.config.deployment.mode,
        "semantic_models": [
            {"repo": sm.repo_slug, "stage_ref": sm.stage_ref, "base_tables": sm.base_tables}
            for sm in plan.staged_models
        ],
        "skills": {
            "table": plan.skills_table_fqn,
            "search_service": plan.search_service_fqn,
            "doc_count": len(plan.skill_rows),
            "docs": [r.doc_id for r in plan.skill_rows],
        },
        "agents": [
            {"name": ag.name, "fqn": ag.fqn, "repos": ag.repo_slugs} for ag in plan.agents
        ],
        "warnings": plan.warnings,
    }


def _print_summary(plan: DeploymentPlan, deploy_dir: Path) -> None:
    console.print(f"\n[bold green]Package written → {deploy_dir}[/bold green]")
    console.print(f"  semantic models : {len(plan.staged_models)}")
    svc = plan.search_service_fqn or "(none)"
    console.print(f"  skill docs      : {len(plan.skill_rows)} → search service {svc}")
    console.print(f"  agents          : {len(plan.agents)} ({plan.config.deployment.mode})")
    for ag in plan.agents:
        console.print(f"     • {ag.fqn}  [dim]({', '.join(ag.repo_slugs)})[/dim]")
    for w in plan.warnings:
        console.print(f"  [yellow]⚠ {w}[/yellow]")


def _write(path: Path, content: str) -> None:
    path.write_text(content)


def _join(stmts: list[str]) -> str:
    out = []
    for s in stmts:
        s = s.rstrip()
        out.append(s if s.endswith(";") else s + ";")
    return "\n".join(out)
