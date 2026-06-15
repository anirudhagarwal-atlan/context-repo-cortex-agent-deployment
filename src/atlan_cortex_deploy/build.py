"""Stage 2 — build the deployment plan (pure, no Snowflake connection).

Turns the downloaded repos + config into a :class:`DeploymentPlan`: the exact
set of files to stage, the skills corpus to index, and the SQL/specs to run.
Both the offline ``package`` stage (write everything to ``build/deploy/`` for
review) and the online ``deploy`` stage (execute it) consume this plan, so the
generated SQL is the single source of truth.

All Snowflake DDL/spec shapes here were verified against current
docs.snowflake.com (late-2025/2026 Cortex Agents, Analyst, Search).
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


@dataclasses.dataclass
class StagedModel:
    repo_slug: str
    repo_name: str
    local_path: Path          # build/deploy/semantic_models/<slug>.yaml
    staged_name: str          # <slug>.yaml
    stage_ref: str            # @DB.SCHEMA.STAGE/<slug>.yaml
    base_tables: list[str]


@dataclasses.dataclass
class SkillRow:
    doc_id: str               # <slug>/<capability>
    repo_slug: str
    repo_name: str
    capability: str
    title: str
    path: str
    content: str


@dataclasses.dataclass
class SkillsLoad:
    """The three SQL steps to load the skills corpus (order-explicit, not positional)."""
    create_table: str
    put: str                  # contains a {DEPLOY_DIR} placeholder for offline rendering
    copy: str


@dataclasses.dataclass
class AgentSpec:
    name: str                 # Snowflake object name (case-folded to upper for identifier safety)
    fqn: str                  # DB.SCHEMA.NAME
    repo_slugs: list[str]     # repos backing this agent
    spec_yaml: str            # the FROM SPECIFICATION body
    profile_json: str         # PROFILE = '...'
    create_sql: str           # full CREATE AGENT statement
    rest_payload: dict        # equivalent REST API body (for use_rest_api mode)


@dataclasses.dataclass
class DeploymentPlan:
    config: Config
    infra_sql: list[str]
    staged_models: list[StagedModel]
    skill_rows: list[SkillRow]
    skills_table_fqn: str
    search_service_fqn: str | None       # None when there are no skills to index
    skills_jsonl_path: Path
    skills_load: SkillsLoad | None       # None when there are no skills
    search_service_sql: str | None       # None when there are no skills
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

    deploy_dir.mkdir(parents=True, exist_ok=True)
    (deploy_dir / "semantic_models").mkdir(exist_ok=True)

    # ---- staged semantic models (one per repo that has a cortex/model.yaml) ----
    staged: list[StagedModel] = []
    for m in manifests:
        if not m.get("semantic_model"):
            if m.get("skills"):
                warnings.append(
                    f"Repo '{m['name']}' has skills but no cortex/model.yaml — it "
                    f"contributes skills to the search corpus but backs no Cortex "
                    f"Analyst tool"
                    + (" and yields NO agent in per_repo mode." if dep.mode == "per_repo" else ".")
                )
            else:
                warnings.append(f"Repo '{m['name']}' has no cortex/model.yaml — skipped.")
            continue
        slug = m["slug"]
        src = repos_dir / slug / m["semantic_model"]
        dst = deploy_dir / "semantic_models" / f"{slug}.yaml"
        dst.write_text(src.read_text())
        staged.append(
            StagedModel(
                repo_slug=slug,
                repo_name=m["name"],
                local_path=dst,
                staged_name=f"{slug}.yaml",
                stage_ref=f"@{sf.fqn_stage}/{slug}.yaml",
                base_tables=m.get("base_tables", []),
            )
        )

    # ---- skills corpus (one row per SKILL.md across all repos) ----
    skill_rows: list[SkillRow] = []
    for m in manifests:
        slug = m["slug"]
        for s in m.get("skills", []):
            content = (repos_dir / slug / s["path"]).read_text()
            skill_rows.append(
                SkillRow(
                    doc_id=f"{slug}/{s['capability']}",
                    repo_slug=slug,
                    repo_name=m["name"],
                    capability=s["capability"],
                    title=s.get("title") or s["capability"],
                    path=s["path"],
                    content=content,
                )
            )

    has_skills = bool(skill_rows)
    skills_table_fqn = f"{sf.database}.{sf.schema}.{dep.skills_table}"
    search_service_fqn = f"{sf.database}.{sf.schema}.{dep.search_service_name}" if has_skills else None
    skills_jsonl = deploy_dir / "skills.jsonl"
    _write_jsonl(skills_jsonl, skill_rows)

    infra_sql = _infra_sql(config)
    skills_load = _skills_load_sql(config, skills_table_fqn, skills_jsonl.name) if has_skills else None
    search_service_sql = (
        _search_service_sql(config, search_service_fqn, skills_table_fqn) if has_skills else None
    )
    if not has_skills:
        warnings.append("No skills found across the repos — the Cortex Search layer is skipped.")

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
                    search_service_fqn=search_service_fqn,
                    repo_filter=None,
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
                    search_service_fqn=search_service_fqn,
                    repo_filter=sm.repo_slug,
                )
            )

    return DeploymentPlan(
        config=config,
        infra_sql=infra_sql,
        staged_models=staged,
        skill_rows=skill_rows,
        skills_table_fqn=skills_table_fqn,
        search_service_fqn=search_service_fqn,
        skills_jsonl_path=skills_jsonl,
        skills_load=skills_load,
        search_service_sql=search_service_sql,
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
    # NOTE: we deliberately do NOT create the warehouse — sizing/auto-suspend are
    # account-policy decisions; the warehouse must already exist (see README).
    stmts = [
        f"CREATE DATABASE IF NOT EXISTS {sf.database};",
        f"CREATE SCHEMA IF NOT EXISTS {sf.database}.{sf.schema};",
        f"CREATE STAGE IF NOT EXISTS {sf.fqn_stage} DIRECTORY = (ENABLE = TRUE);",
    ]
    agent_db = sf.agent_database or sf.database
    agent_schema = sf.agent_schema or sf.schema
    if (agent_db, agent_schema) != (sf.database, sf.schema):
        stmts.append(f"CREATE DATABASE IF NOT EXISTS {agent_db};")
        stmts.append(f"CREATE SCHEMA IF NOT EXISTS {agent_db}.{agent_schema};")
    return stmts


def _skills_load_sql(config: Config, table_fqn: str, jsonl_name: str) -> SkillsLoad:
    """Create the skills table and COPY the JSONL corpus in (escaping-safe bulk load)."""
    sf = config.snowflake
    create_table = f"""CREATE OR REPLACE TABLE {table_fqn} (
    DOC_ID     STRING,
    REPO_SLUG  STRING,
    REPO_NAME  STRING,
    CAPABILITY STRING,
    TITLE      STRING,
    PATH       STRING,
    CONTENT    STRING
);"""
    put = (
        f"PUT 'file://{{DEPLOY_DIR}}/{jsonl_name}' @{sf.fqn_stage} "
        f"AUTO_COMPRESS=FALSE OVERWRITE=TRUE;"
    )
    copy = f"""COPY INTO {table_fqn}
FROM (
    SELECT
        $1:doc_id::STRING,
        $1:repo_slug::STRING,
        $1:repo_name::STRING,
        $1:capability::STRING,
        $1:title::STRING,
        $1:path::STRING,
        $1:content::STRING
    FROM @{sf.fqn_stage}/{jsonl_name}
)
FILE_FORMAT = (TYPE = JSON STRIP_OUTER_ARRAY = FALSE)
ON_ERROR = ABORT_STATEMENT
FORCE = TRUE;"""
    return SkillsLoad(create_table=create_table, put=put, copy=copy)


def _search_service_sql(config: Config, service_fqn: str, table_fqn: str) -> str:
    dep = config.deployment
    sf = config.snowflake
    embed = f"\n  EMBEDDING_MODEL = '{dep.embedding_model}'" if dep.embedding_model else ""
    return f"""CREATE OR REPLACE CORTEX SEARCH SERVICE {service_fqn}
  ON CONTENT
  ATTRIBUTES REPO_SLUG, REPO_NAME, CAPABILITY, TITLE, PATH, DOC_ID
  WAREHOUSE = {sf.warehouse}
  TARGET_LAG = '{dep.target_lag}'{embed}
AS (
  SELECT DOC_ID, REPO_SLUG, REPO_NAME, CAPABILITY, TITLE, PATH, CONTENT
  FROM {table_fqn}
);"""


def _build_agent(
    config: Config,
    agent_db: str,
    agent_schema: str,
    *,
    name: str,
    staged: list[StagedModel],
    manifests: list[dict],
    search_service_fqn: str | None,
    repo_filter: str | None,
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

    # one Cortex Search tool over the skills corpus (only if there are skills here)
    repo_has_skills = any(m.get("skills") for m in manifests)
    search_tool = "skills_search"
    if search_service_fqn and repo_has_skills:
        tools.append({
            "tool_spec": {
                "type": "cortex_search",
                "name": search_tool,
                "description": (
                    "Retrieve skill playbooks: SQL patterns, join paths, column "
                    "semantics, and business rules. Consult this BEFORE writing SQL."
                ),
            }
        })
        search_res: dict[str, Any] = {
            "name": search_service_fqn,    # SQL/YAML spec uses `name` (REST uses `search_service`)
            "id_column": "DOC_ID",
            "title_column": "TITLE",
            "max_results": 5,
        }
        if repo_filter:
            search_res["filter"] = {"@eq": {"REPO_SLUG": repo_filter}}
        tool_resources[search_tool] = search_res

    # Optional explicit SQL-execution tool. Off by default: the Cortex Analyst
    # tool already runs its SQL on the execution_environment warehouse and
    # returns rows. Enable via deployment.include_sql_exec if your account wants
    # an explicit tool (type string varies by release).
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

    spec: dict[str, Any] = {
        "instructions": {
            "response": _response_instructions(manifests),
            "orchestration": _orchestration_instructions(manifests, staged, bool(repo_filter), repo_has_skills),
            "sample_questions": _sample_questions(config.build_dir, manifests),
        },
        "tools": tools,
        "tool_resources": tool_resources,
    }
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
        spec_yaml=spec_yaml,
        profile_json=profile_json,
        create_sql=create_sql,
        rest_payload=rest_payload,
    )


def _rest_payload(name, display_name, spec, model) -> dict:
    """Translate the SQL-spec dict into the REST-API agent body.

    The structural difference verified against docs: a cortex_search tool's
    tool_resources uses `search_service` (not `name`) in REST. We key the rename
    off the tool TYPE so it is robust to tool renames / multiple search tools.
    """
    payload = json.loads(json.dumps(spec))  # deep copy
    search_tool_names = {
        t["tool_spec"]["name"]
        for t in payload.get("tools", [])
        if t["tool_spec"]["type"] == "cortex_search"
    }
    for tname, res in payload.get("tool_resources", {}).items():
        if tname in search_tool_names and "name" in res:
            res["search_service"] = res.pop("name")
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
        "the result. Always state which table(s) you used. Respect any business "
        "rules surfaced by the skills_search tool (e.g. channel restrictions, "
        "metric disambiguation, default filters). If a metric is unavailable for "
        "the requested scope, say so plainly.\n" + "\n".join(rules)
    )


def _orchestration_instructions(manifests, staged, repo_filtered: bool, repo_has_skills: bool) -> str:
    lines = ["Workflow for every question:"]
    step = 1
    if repo_has_skills:
        lines.append(f"{step}. Call skills_search to retrieve the relevant playbook "
                     "(SQL patterns, join paths, column meanings, business rules).")
        step += 1
    lines.append(f"{step}. Use the matching analyst tool to generate and run SQL; it "
                 "executes on the configured warehouse and returns rows.")
    step += 1
    lines.append(f"{step}. Summarize the rows, stating which table(s) were used.")
    lines.append("\nAvailable analysts:")
    for sm in staged:
        lines.append(f"- {_analyst_tool_name(sm.repo_slug)} → {sm.repo_name} "
                     f"({', '.join(sm.base_tables) or 'see model'})")
    if not repo_filtered and len(staged) > 1:
        lines.append("\nRoute each question to the analyst whose domain matches; if a "
                     "question spans domains, query each analyst and combine the results.")
    for m in manifests:
        caps = [s["capability"] for s in m.get("skills", [])]
        if caps:
            lines.append(f"\n{m['name']} skills: {', '.join(caps)}.")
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
# helpers
# --------------------------------------------------------------------------- #

def _analyst_tool_name(slug: str) -> str:
    """Tool name for a repo's Cortex Analyst tool (avoid a trailing '_analyst_analyst')."""
    return slug if slug.endswith("analyst") else f"{slug}_analyst"


def _sql_lit(s: str) -> str:
    """Escape a value for a single-quoted SQL string literal."""
    return s.replace("'", "''")


def _load_manifests(repos_dir: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(repos_dir.glob("*/repo.json"))]


def _write_jsonl(path: Path, rows: list[SkillRow]) -> None:
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps({
                "doc_id": r.doc_id,
                "repo_slug": r.repo_slug,
                "repo_name": r.repo_name,
                "capability": r.capability,
                "title": r.title,
                "path": r.path,
                "content": r.content,
            }) + "\n")
