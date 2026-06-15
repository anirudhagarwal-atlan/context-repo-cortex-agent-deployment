"""Stage 2b — write the plan to ``build/deploy/`` for review (no Snowflake needed).

Produces a fully self-describing, reviewable bundle:

    build/deploy/
        stage/<slug>/model.yaml                  <- Cortex Analyst semantic model
        stage/<slug>/skills/<cap>/SKILL.md        <- frontmatter-wrapped agent skill
        sql/01_infra.sql
        sql/02_stage_upload.sql                   <- PUTs (models + skill folders)
        sql/03_agents.sql                         <- CREATE AGENT (tools + skills)
        agents/<agent>.spec.yaml                  <- agent FROM SPECIFICATION body
        agents/<agent>.rest.json                  <- equivalent REST API payload
        DEPLOY.sql                                <- single runnable script (run from this dir)
        manifest.json

The local ``stage/`` directory mirrors the Snowflake stage exactly, and all
``PUT`` paths in the SQL are RELATIVE to ``build/deploy/`` — so the bundle is
portable: run the SQL from here with SnowSQL / ``snow sql -f`` (PUT is not
supported in the Snowsight worksheet UI), or use the ``deploy`` command.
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

    # 02 stage uploads (relative PUTs; run from build/deploy/)
    puts = _put_statements(plan)
    _write(sql_dir / "02_stage_upload.sql",
           "\n".join(puts) if puts else "-- nothing to stage\n")

    # 03 agents
    agent_sql = []
    for ag in plan.agents:
        agent_sql.append(
            f"-- agent: {ag.fqn}  (repos: {', '.join(ag.repo_slugs)}; "
            f"skills: {', '.join(ag.skill_names) or 'none'})"
        )
        agent_sql.append(ag.create_sql)
        (agents_dir / f"{ag.name}.spec.yaml").write_text(ag.spec_yaml)
        (agents_dir / f"{ag.name}.rest.json").write_text(json.dumps(ag.rest_payload, indent=2))
    _write(sql_dir / "03_agents.sql",
           ("\n\n".join(agent_sql) + "\n") if agent_sql else "-- no agents (no semantic models)\n")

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
        "\n-- 2) Stage the semantic models + skill folders",
        "\n".join(puts) or "-- (nothing to stage)",
        "\n-- 3) Cortex Agents (Cortex Analyst tool(s) + native skills)",
        "-- NOTE: if CREATE ... FROM SPECIFICATION rejects the `skills:` block on",
        "-- your account, create the agent without skills then attach them via:",
        "--   ALTER AGENT <name> MODIFY LIVE VERSION SET SPECIFICATION = $$ ...with skills... $$;",
        "-- (the `atlan-cortex-deploy deploy` command auto-falls back to the REST API.)",
        "\n\n".join(ag.create_sql for ag in plan.agents) or "-- (no agents)",
    ]
    _write(deploy_dir / "DEPLOY.sql", "\n".join(parts) + "\n")

    manifest = _manifest(plan)
    (deploy_dir / "manifest.json").write_text(json.dumps(manifest, indent=2))

    _print_summary(plan, deploy_dir)
    return manifest


def _put_statements(plan: DeploymentPlan) -> list[str]:
    """Relative PUT statements mirroring build/deploy/stage/ → the Snowflake stage."""
    out: list[str] = []
    for sm in plan.staged_models:
        rel = sm.local_path.relative_to(plan.config.build_dir / "deploy")
        out.append(
            f"PUT 'file://./{rel}' @{sm.stage_dir}/ AUTO_COMPRESS=FALSE OVERWRITE=TRUE;"
        )
    for sk in plan.skills:
        rel = sk.local_md.relative_to(plan.config.build_dir / "deploy")
        out.append(
            f"PUT 'file://./{rel}' @{sk.stage_dir}/ AUTO_COMPRESS=FALSE OVERWRITE=TRUE;"
        )
    return out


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
        "skills": [
            {"name": s.name, "repo": s.repo_slug, "source_path": s.source_path,
             "description": s.description}
            for s in plan.skills
        ],
        "agents": [
            {"name": ag.name, "fqn": ag.fqn, "repos": ag.repo_slugs, "skills": ag.skill_names}
            for ag in plan.agents
        ],
        "warnings": plan.warnings,
    }


def _print_summary(plan: DeploymentPlan, deploy_dir: Path) -> None:
    console.print(f"\n[bold green]Package written → {deploy_dir}[/bold green]")
    console.print(f"  semantic models : {len(plan.staged_models)}")
    console.print(f"  agent skills    : {len(plan.skills)}")
    console.print(f"  agents          : {len(plan.agents)} ({plan.config.deployment.mode})")
    for ag in plan.agents:
        console.print(
            f"     • {ag.fqn}  [dim]({len(ag.skill_names)} skills, "
            f"{', '.join(ag.repo_slugs)})[/dim]"
        )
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
