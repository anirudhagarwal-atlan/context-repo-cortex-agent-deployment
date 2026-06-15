"""Command-line interface.

    atlan-cortex-deploy download   # pull repos from Atlan into build/repos/
    atlan-cortex-deploy package    # build reviewable SQL/specs into build/deploy/
    atlan-cortex-deploy deploy     # execute against Snowflake
    atlan-cortex-deploy verify     # post-deploy sanity checks
    atlan-cortex-deploy all        # download → package → deploy → verify
"""

from __future__ import annotations

from pathlib import Path

import click
from rich.console import Console

from .config import Config
from .atlan import AtlanClient
from .download import download_all
from .build import build_plan
from .package import write_package
from .deploy import deploy_plan
from .verify import verify_deployment

console = Console()

_config_opt = click.option(
    "--config", "config_path", default="config/deployment.yaml",
    show_default=True, help="Path to deployment.yaml",
)
_build_opt = click.option(
    "--build-dir", default="build", show_default=True,
    help="Working directory for downloads and generated artifacts",
)


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="atlan-cortex-deploy")
def cli():
    """Deploy Atlan Context Studio repositories as Snowflake Cortex Agents."""


@cli.command()
@_config_opt
@_build_opt
def download(config_path: str, build_dir: str):
    """Download all configured repos from Atlan into build/repos/."""
    cfg = Config.load(config_path, build_dir=build_dir)
    with AtlanClient(cfg.atlan.base_url, cfg.atlan.api_key) as client:
        download_all(client, cfg.repos, cfg.build_dir)


@cli.command()
@_config_opt
@_build_opt
def package(config_path: str, build_dir: str):
    """Build reviewable SQL + agent specs into build/deploy/ (no Snowflake needed)."""
    cfg = Config.load(config_path, build_dir=build_dir)
    plan = build_plan(cfg, cfg.build_dir / "repos", cfg.build_dir / "deploy")
    write_package(plan, cfg.build_dir / "deploy")


@cli.command()
@_config_opt
@_build_opt
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
def deploy(config_path: str, build_dir: str, yes: bool):
    """Execute the deployment against Snowflake."""
    cfg = Config.load(config_path, build_dir=build_dir)
    plan = build_plan(cfg, cfg.build_dir / "repos", cfg.build_dir / "deploy")
    write_package(plan, cfg.build_dir / "deploy")
    if not yes:
        click.confirm(
            f"Deploy {len(plan.agents)} agent(s) + {len(plan.staged_models)} model(s) "
            f"to {cfg.snowflake.account}/{cfg.snowflake.database}.{cfg.snowflake.schema}?",
            abort=True,
        )
    deploy_plan(plan)


@cli.command()
@_config_opt
@_build_opt
@click.option("--ask", default=None, help="Run one question through the first agent.")
def verify(config_path: str, build_dir: str, ask: str | None):
    """Post-deploy checks: stage files, search service, agents (+ optional test question)."""
    cfg = Config.load(config_path, build_dir=build_dir)
    plan = build_plan(cfg, cfg.build_dir / "repos", cfg.build_dir / "deploy")
    verify_deployment(plan, ask=ask)


@cli.command(name="all")
@_config_opt
@_build_opt
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
def all_(config_path: str, build_dir: str, yes: bool):
    """download → package → deploy → verify in one shot."""
    cfg = Config.load(config_path, build_dir=build_dir)
    with AtlanClient(cfg.atlan.base_url, cfg.atlan.api_key) as client:
        download_all(client, cfg.repos, cfg.build_dir)
    plan = build_plan(cfg, cfg.build_dir / "repos", cfg.build_dir / "deploy")
    write_package(plan, cfg.build_dir / "deploy")
    if not yes:
        click.confirm(
            f"Deploy {len(plan.agents)} agent(s) to "
            f"{cfg.snowflake.account}/{cfg.snowflake.database}.{cfg.snowflake.schema}?",
            abort=True,
        )
    deploy_plan(plan)
    verify_deployment(plan, ask=None)


if __name__ == "__main__":
    cli()
