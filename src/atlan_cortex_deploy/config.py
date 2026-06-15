"""Configuration loading and validation.

Config comes from two places:

* ``config/deployment.yaml`` — the repo list and deployment shape (checked in,
  safe to share).
* environment variables (``.env``) — secrets and connection details.

Any ``${VAR}`` token in the YAML is substituted from the environment, so the
YAML can reference secrets without containing them.
"""

from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

_ENV_TOKEN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclasses.dataclass
class AtlanConfig:
    base_url: str
    api_key: str


@dataclasses.dataclass
class SnowflakeConfig:
    account: str
    user: str
    role: str | None
    warehouse: str
    database: str
    schema: str
    stage: str
    auth: str = "keypair"            # "keypair" | "password"
    password: str | None = None
    private_key_path: str | None = None
    private_key_passphrase: str | None = None
    # Cortex Agents object location (defaults to database/schema above)
    agent_database: str | None = None
    agent_schema: str | None = None

    @property
    def fqn_stage(self) -> str:
        return f"{self.database}.{self.schema}.{self.stage}"


@dataclasses.dataclass
class DeploymentConfig:
    mode: str = "per_repo"                  # "per_repo" | "unified"
    agent_name_prefix: str = "atlan_"
    unified_agent_name: str = "atlan_context_agent"
    search_service_name: str = "atlan_skills_search"
    skills_table: str = "ATLAN_SKILLS"
    orchestration_model: str | None = None  # None -> Snowflake account default
    target_lag: str = "1 hour"
    embedding_model: str | None = None      # None -> Cortex Search default
    create_infra: bool = True               # create db/schema/stage if absent (warehouse must pre-exist)
    use_rest_api: bool = False              # CREATE AGENT via SQL (False) or REST (True)
    # The Cortex Analyst tool already executes its generated SQL on its
    # execution_environment warehouse and returns rows, so a separate SQL-exec
    # tool is off by default (and its exact type string varies by Snowflake
    # release). Enable only if you want an explicit tool; set the type to match
    # your account ("cortex_analyst_sql_exec" or "sql_exec").
    include_sql_exec: bool = False
    sql_exec_tool_type: str = "cortex_analyst_sql_exec"


@dataclasses.dataclass
class Config:
    atlan: AtlanConfig
    snowflake: SnowflakeConfig
    deployment: DeploymentConfig
    repos: list[str]
    build_dir: Path

    @staticmethod
    def load(config_path: str | Path, *, build_dir: str | Path = "build") -> "Config":
        load_dotenv()  # picks up ./.env if present
        raw = yaml.safe_load(Path(config_path).read_text())
        raw = _interpolate_env(raw)

        atlan_raw = raw.get("atlan", {})
        atlan = AtlanConfig(
            base_url=_require(atlan_raw, "base_url", "atlan.base_url / ATLAN_BASE_URL"),
            api_key=atlan_raw.get("api_key") or os.environ.get("ATLAN_API_KEY", ""),
        )
        if not atlan.api_key:
            raise ConfigError("Atlan API key missing. Set ATLAN_API_KEY in .env.")

        sf_raw = raw.get("snowflake", {})
        snowflake = SnowflakeConfig(
            account=_require(sf_raw, "account", "snowflake.account / SNOWFLAKE_ACCOUNT"),
            user=_require(sf_raw, "user", "snowflake.user / SNOWFLAKE_USER"),
            role=sf_raw.get("role"),
            warehouse=_require(sf_raw, "warehouse", "snowflake.warehouse"),
            database=_require(sf_raw, "database", "snowflake.database"),
            schema=_require(sf_raw, "schema", "snowflake.schema"),
            stage=sf_raw.get("stage", "ATLAN_SEMANTIC_MODELS"),
            auth=sf_raw.get("auth", "keypair"),
            password=sf_raw.get("password") or os.environ.get("SNOWFLAKE_PASSWORD"),
            private_key_path=sf_raw.get("private_key_path")
            or os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH"),
            private_key_passphrase=sf_raw.get("private_key_passphrase")
            or os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"),
            agent_database=sf_raw.get("agent_database"),
            agent_schema=sf_raw.get("agent_schema"),
        )

        dep_raw = raw.get("deployment", {})
        deployment = DeploymentConfig(
            mode=dep_raw.get("mode", "per_repo"),
            agent_name_prefix=dep_raw.get("agent_name_prefix", "atlan_"),
            unified_agent_name=dep_raw.get("unified_agent_name", "atlan_context_agent"),
            search_service_name=dep_raw.get("search_service_name", "atlan_skills_search"),
            skills_table=dep_raw.get("skills_table", "ATLAN_SKILLS"),
            orchestration_model=dep_raw.get("orchestration_model"),
            target_lag=dep_raw.get("target_lag", "1 hour"),
            embedding_model=dep_raw.get("embedding_model"),
            create_infra=bool(dep_raw.get("create_infra", True)),
            use_rest_api=bool(dep_raw.get("use_rest_api", False)),
            include_sql_exec=bool(dep_raw.get("include_sql_exec", False)),
            sql_exec_tool_type=dep_raw.get("sql_exec_tool_type", "cortex_analyst_sql_exec"),
        )

        repos = raw.get("repos") or []
        if not repos:
            raise ConfigError("No repos listed under `repos:` in the config.")
        repos = [_repo_guid(r) for r in repos]

        if deployment.mode not in ("per_repo", "unified"):
            raise ConfigError("deployment.mode must be 'per_repo' or 'unified'.")
        if snowflake.auth not in ("keypair", "password"):
            raise ConfigError("snowflake.auth must be 'keypair' or 'password'.")

        return Config(
            atlan=atlan,
            snowflake=snowflake,
            deployment=deployment,
            repos=repos,
            build_dir=Path(build_dir),
        )


class ConfigError(RuntimeError):
    pass


def _require(d: dict[str, Any], key: str, label: str) -> str:
    val = d.get(key)
    if not val:
        raise ConfigError(f"Missing required config: {label}")
    return str(val)


def _interpolate_env(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _interpolate_env(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_interpolate_env(v) for v in obj]
    if isinstance(obj, str):
        def repl(m: re.Match) -> str:
            return os.environ.get(m.group(1), "")
        return _ENV_TOKEN.sub(repl, obj)
    return obj


def _repo_guid(entry: Any) -> str:
    """Accept a bare GUID or a full /context-studio/<guid> URL."""
    s = str(entry).strip()
    if "/context-studio/" in s:
        s = s.split("/context-studio/", 1)[1]
    return s.strip("/").split("?")[0].split("/")[0]
