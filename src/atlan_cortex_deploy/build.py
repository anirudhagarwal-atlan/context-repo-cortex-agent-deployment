"""Stage 2 — build the deployment plan (pure, no Snowflake connection).

Turns the downloaded repos + config into a :class:`DeploymentPlan`: the files to
stage and the agent specs to run. Both the offline ``package`` stage (write
everything to ``build/deploy/`` for review) and the online ``deploy`` stage
(execute it) consume this plan, so the generated SQL is the single source of
truth.

Skills are deployed as **native Cortex Agent skills**: each repo's
``skills/<capability>/SKILL.md`` folder is uploaded to a stage and referenced in
the agent spec's top-level ``skills`` array. The agent orchestrator selects the
relevant skill by name/description at query time and loads the full SKILL.md —
no Cortex Search service required. (See docs: Agent skills.)

All Snowflake DDL/spec shapes here were verified against current
docs.snowflake.com (late-2025/2026 Cortex Agents, Analyst, Agent skills).
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console

from .config import Config

console = Console()

# Local mirror of the stage layout, written under build/deploy/.
_STAGE_DIR = "stage"


@dataclasses.dataclass
class StagedModel:
    repo_slug: str
    repo_name: str
    local_path: Path          # build/deploy/stage/<slug>/model.yaml
    stage_dir: str            # DB.SCHEMA.STAGE/<slug>           (PUT target dir, no @)
    stage_ref: str            # @DB.SCHEMA.STAGE/<slug>/model.yaml (semantic_model_file)
    base_tables: list[str]


@dataclasses.dataclass
class Skill:
    name: str                 # unique skill identifier (== SKILL.md frontmatter name)
    repo_slug: str
    repo_name: str
    capability: str
    description: str
    local_md: Path            # build/deploy/stage/<slug>/skills/<cap>/SKILL.md (frontmatter-wrapped)
    stage_dir: str            # DB.SCHEMA.STAGE/<slug>/skills/<cap>   (PUT target dir, no @)
    source_path: str          # @DB.SCHEMA.STAGE/<slug>/skills/<cap>  (skills[].source.path)


@dataclasses.dataclass
class AgentSpec:
    name: str                 # Snowflake object name (upper-cased for identifier safety)
    fqn: str                  # DB.SCHEMA.NAME
    repo_slugs: list[str]
    skill_names: list[str]
    spec_yaml: str            # the FROM SPECIFICATION body
    profile_json: str
    create_sql: str
    rest_payload: dict


@dataclasses.dataclass
class DeploymentPlan:
    config: Config
    infra_sql: list[str]
    staged_models: list[StagedModel]
    skills: list[Skill]
    agents: list[AgentSpec]
    warnings: list[str]


# --------------------------------------------------------------------------- #
# Plan construction
# --------------------------------------------------------------------------- #

def build_plan(config: Config, repos_dir: Path, deploy_dir: Path) -> DeploymentPlan:
    sf = config.snowflake
    dep = config.deployment
    agent_db = sf.agent_database or sf.database
    agent_schema = sf.agent_schema or sf.schema
    warnings: list[str] = []

    manifests = _load_manifests(repos_dir)
    if not manifests:
        raise RuntimeError(f"No repos found under {repos_dir}. Run `download` first.")

    stage_root = deploy_dir / _STAGE_DIR
    stage_root.mkdir(parents=True, exist_ok=True)

    # ---- staged semantic models (one per repo that has a cortex/model.yaml) ----
    staged: list[StagedModel] = []
    for m in manifests:
        if not m.get("semantic_model"):
            if m.get("skills"):
                warnings.append(
                    f"Repo '{m['name']}' has skills but no cortex/model.yaml — its "
                    f"skills attach to the unified agent but it backs no Cortex Analyst "
                    f"tool" + (" and yields NO agent in per_repo mode." if dep.mode == "per_repo" else ".")
                )
            else:
                warnings.append(f"Repo '{m['name']}' has no cortex/model.yaml — skipped.")
            continue
        slug = m["slug"]
        src = repos_dir / slug / m["semantic_model"]
        dst = stage_root / slug / "model.yaml"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(src.read_text())
        staged.append(
            StagedModel(
                repo_slug=slug,
                repo_name=m["name"],
                local_path=dst,
                stage_dir=f"{sf.fqn_stage}/{slug}",
                stage_ref=f"@{sf.fqn_stage}/{slug}/model.yaml",
                base_tables=m.get("base_tables", []),
            )
        )

    # ---- skills: wrap each SKILL.md with frontmatter, mirror into the stage dir ----
    skills: list[Skill] = []
    for m in manifests:
        slug = m["slug"]
        for s in m.get("skills", []):
            cap = s["capability"]
            body = (repos_dir / slug / s["path"]).read_text()
            name = cap if dep.mode == "per_repo" else f"{slug}-{cap}"
            description = _derive_description(body, s.get("title") or cap)
            md = _skill_md(name, description, body)
            local_md = stage_root / slug / "skills" / cap / "SKILL.md"
            local_md.parent.mkdir(parents=True, exist_ok=True)
            local_md.write_text(md)
            skills.append(
                Skill(
                    name=name,
                    repo_slug=slug,
                    repo_name=m["name"],
                    capability=cap,
                    description=description,
                    local_md=local_md,
                    stage_dir=f"{sf.fqn_stage}/{slug}/skills/{cap}",
                    source_path=f"@{sf.fqn_stage}/{slug}/skills/{cap}",
                )
            )

    infra_sql = _infra_sql(config)
    if not skills:
        warnings.append("No skills found across the repos — agents will have no skills attached.")

    # ---- agents ----
    agents: list[AgentSpec] = []
    by_slug = {m["slug"]: m for m in manifests}
    if dep.mode == "unified":
        if staged:
            agents.append(
                _build_agent(
                    config, agent_db, agent_schema,
                    name=dep.unified_agent_name.upper(),
                    staged=staged,
                    manifests=[by_slug[sm.repo_slug] for sm in staged],
                    skills=skills,            # unified agent gets every repo's skills
                )
            )
        else:
            warnings.append("No semantic models across the repos — no agent created.")
    else:  # per_repo
        for sm in staged:
            agents.append(
                _build_agent(
                    config, agent_db, agent_schema,
                    name=f"{dep.agent_name_prefix}{sm.repo_slug}".upper(),
                    staged=[sm],
                    manifests=[by_slug[sm.repo_slug]],
                    skills=[s for s in skills if s.repo_slug == sm.repo_slug],
                )
            )

    return DeploymentPlan(
        config=config,
        infra_sql=infra_sql,
        staged_models=staged,
        skills=skills,
        agents=agents,
        warnings=warnings,
    )


# --------------------------------------------------------------------------- #
# SQL / spec generators
# --------------------------------------------------------------------------- #

def _infra_sql(config: Config) -> list[str]:
    sf = config.snowflake
    if not config.deployment.create_infra:
        return []
    # We do NOT create the warehouse — sizing/auto-suspend are account-policy
    # decisions; the warehouse must already exist (see README).
    stmts = [
        f"CREATE DATABASE IF NOT EXISTS {sf.database};",
        f"CREATE SCHEMA IF NOT EXISTS {sf.database}.{sf.schema};",
        # One internal stage holds both the semantic-model YAMLs and the skill folders.
        f"CREATE STAGE IF NOT EXISTS {sf.fqn_stage} DIRECTORY = (ENABLE = TRUE);",
    ]
    agent_db = sf.agent_database or sf.database
    agent_schema = sf.agent_schema or sf.schema
    if (agent_db, agent_schema) != (sf.database, sf.schema):
        stmts.append(f"CREATE DATABASE IF NOT EXISTS {agent_db};")
        stmts.append(f"CREATE SCHEMA IF NOT EXISTS {agent_db}.{agent_schema};")
    return stmts


def _build_agent(
    config: Config,
    agent_db: str,
    agent_schema: str,
    *,
    name: str,
    staged: list[StagedModel],
    manifests: list[dict],
    skills: list[Skill],
) -> AgentSpec:
    sf = config.snowflake
    dep = config.deployment
    fqn = f"{agent_db}.{agent_schema}.{name}"

    tools: list[dict] = []
    tool_resources: dict[str, Any] = {}

    # one Cortex Analyst tool per staged semantic model
    for sm in staged:
        tname = _analyst_tool_name(sm.repo_slug)
        tools.append({
            "tool_spec": {
                "type": "cortex_analyst_text_to_sql",
                "name": tname,
                "description": (
                    f"Generate SQL over the {sm.repo_name} semantic model. "
                    f"Base tables: {', '.join(sm.base_tables) or 'see model'}."
                ),
            }
        })
        tool_resources[tname] = {
            "semantic_model_file": sm.stage_ref,
            "execution_environment": {
                "type": "warehouse",
                "warehouse": sf.warehouse,
                "query_timeout": 60,
            },
        }

    # Optional explicit SQL-execution tool (off by default; analyst tool already
    # runs SQL via its execution_environment).
    if dep.include_sql_exec:
        exec_tool = "sql_exec"
        tools.append({
            "tool_spec": {
                "type": dep.sql_exec_tool_type,
                "name": exec_tool,
                "description": "Execute analyst-generated SQL and return the result rows.",
            }
        })
        tool_resources[exec_tool] = {
            "read_only": True,
            "query_timeout": 600,
            "warehouse": sf.warehouse,
        }

    # native Cortex Agent skills (stage-sourced SKILL.md folders).
    # The documented skill-object schema is {name, source} only — the description
    # is read by the orchestrator from the SKILL.md frontmatter (which we write),
    # so we deliberately do NOT put `description` in the spec.
    skills_block = [
        {
            "name": s.name,
            "source": {"type": "STAGE", "path": s.source_path},
        }
        for s in skills
    ]

    spec: dict[str, Any] = {
        "instructions": {
            "response": _response_instructions(manifests),
            "orchestration": _orchestration_instructions(staged, skills, len(staged) > 1),
            "sample_questions": _sample_questions(config.build_dir, manifests),
        },
        "tools": tools,
        "tool_resources": tool_resources,
    }
    if skills_block:
        spec["skills"] = skills_block
    if dep.orchestration_model:
        spec["models"] = {"orchestration": dep.orchestration_model}

    spec_yaml = yaml.safe_dump(spec, sort_keys=False, width=100, allow_unicode=True)

    display_name = manifests[0]["name"] if len(manifests) == 1 else "Atlan Context Agent"
    profile_json = json.dumps({"display_name": display_name})

    create_sql = (
        f"CREATE OR REPLACE AGENT {fqn}\n"
        f"  PROFILE = '{_sql_lit(profile_json)}'\n"
        f"  COMMENT = '{_sql_lit('Deployed by atlan-cortex-deploy from Atlan Context Studio')}'\n"
        f"  FROM SPECIFICATION\n$$\n{spec_yaml}$$;"
    )

    rest_payload = _rest_payload(name, display_name, spec, dep.orchestration_model)

    return AgentSpec(
        name=name,
        fqn=fqn,
        repo_slugs=[m["slug"] for m in manifests],
        skill_names=[s.name for s in skills],
        spec_yaml=spec_yaml,
        profile_json=profile_json,
        create_sql=create_sql,
        rest_payload=rest_payload,
    )


def _rest_payload(name, display_name, spec, model) -> dict:
    """Translate the SQL-spec dict into the REST-API agent body.

    The tools, tool_resources, and skills blocks are identical in the SQL and
    REST forms, so this only adds the top-level name/profile/models.
    """
    payload = json.loads(json.dumps(spec))  # deep copy
    payload["name"] = name
    payload["profile"] = {"display_name": display_name}
    if model:
        payload.setdefault("models", {})["orchestration"] = model
    return payload


def _response_instructions(manifests: list[dict]) -> str:
    rules = [
        f"- For {m['name']}, answer over: {', '.join(m.get('base_tables', [])) or 'its semantic model'}."
        for m in manifests
    ]
    return (
        "You are a data analyst. Answer business questions with concrete numbers "
        "by generating SQL through the analyst tool, executing it, and summarizing "
        "the result. Always state which table(s) you used. Apply the guidance in "
        "the relevant skill (SQL patterns, join paths, column semantics, business "
        "rules such as channel restrictions or metric disambiguation). If a metric "
        "is unavailable for the requested scope, say so plainly.\n" + "\n".join(rules)
    )


def _orchestration_instructions(staged, skills, multi: bool) -> str:
    lines = [
        "Workflow for every question:",
        "1. Select the relevant skill(s) by their name/description and follow the "
        "SKILL.md guidance (tables, join paths, SQL patterns, business rules).",
        "2. Use the matching analyst tool to generate and run SQL grounded in that "
        "guidance; it executes on the configured warehouse and returns rows.",
        "3. Summarize the rows, stating which table(s) were used.",
        "",
        "Available analysts:",
    ]
    for sm in staged:
        lines.append(f"- {_analyst_tool_name(sm.repo_slug)} → {sm.repo_name} "
                     f"({', '.join(sm.base_tables) or 'see model'})")
    if multi:
        lines.append("\nRoute each question to the analyst whose domain matches; if a "
                     "question spans domains, query each analyst and combine the results.")
    if skills:
        lines.append("\nAvailable skills: " + ", ".join(s.name for s in skills) + ".")
    return "\n".join(lines)


def _sample_questions(build_dir: Path, manifests: list[dict]) -> list[dict]:
    out: list[dict] = []
    repos_dir = build_dir / "repos"
    for m in manifests:
        for fname in ("simulation_golden.json", "simulation_config.json"):
            p = repos_dir / m["slug"] / fname
            if not p.exists():
                continue
            try:
                data = json.loads(p.read_text())
            except Exception:
                continue
            for q in _find_questions(data):
                out.append({"question": q})
                if len(out) >= 6:
                    return out
            if out:
                break
    return out


def _find_questions(data: Any) -> list[str]:
    found: list[str] = []

    def walk(node):
        if len(found) >= 6:
            return
        if isinstance(node, dict):
            for key in ("question", "query", "nl_question", "text"):
                v = node.get(key)
                if isinstance(v, str) and len(v) > 8:
                    found.append(v.strip())
                    break
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    seen, uniq = set(), []
    for q in found:
        if q not in seen:
            seen.add(q)
            uniq.append(q)
    return uniq


# --------------------------------------------------------------------------- #
# skill helpers
# --------------------------------------------------------------------------- #

def _skill_md(name: str, description: str, body: str) -> str:
    """Wrap an Atlan SKILL.md body with the frontmatter Cortex skills require.

    If the body already has YAML frontmatter, it is preserved as the instructions
    and we still prepend a canonical name/description block (Cortex reads the
    first frontmatter block).
    """
    fm = yaml.safe_dump(
        {"name": name, "description": description},
        sort_keys=False, default_flow_style=False, allow_unicode=True,
    )
    return f"---\n{fm}---\n\n{body.lstrip()}"


def _derive_description(content: str, fallback: str) -> str:
    """Build a one-line description for orchestration from a SKILL.md body."""
    lines = content.splitlines()
    title = None
    for ln in lines:
        if ln.strip().startswith("# "):
            title = ln.strip()[2:].strip()
            break
    trigger = None
    keys = ("when to load", "when to use", "purpose", "trigger")
    for i, ln in enumerate(lines):
        low = ln.strip().lower().lstrip("#").strip().rstrip(":")
        if any(low == k or low.startswith(k) for k in keys):
            for nxt in lines[i + 1:]:
                if nxt.strip() and not nxt.strip().startswith("#"):
                    trigger = nxt.strip()
                    break
            if trigger:
                break
    base = title or fallback
    desc = f"{base} — {trigger}" if trigger else base
    return desc[:480].replace("\n", " ").strip()


# --------------------------------------------------------------------------- #
# misc helpers
# --------------------------------------------------------------------------- #

def _analyst_tool_name(slug: str) -> str:
    """Tool name for a repo's Cortex Analyst tool (avoid a trailing '_analyst_analyst')."""
    return slug if slug.endswith("analyst") else f"{slug}_analyst"


def _sql_lit(s: str) -> str:
    """Escape a value for a single-quoted SQL string literal."""
    return s.replace("'", "''")


def _load_manifests(repos_dir: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(repos_dir.glob("*/repo.json"))]
