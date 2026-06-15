"""Stage 1 — download.

Pull every artifact of every configured repo into
``build/repos/<repo_slug>/`` preserving the canonical layout::

    build/repos/<slug>/
        cortex/model.yaml              <- Cortex Analyst semantic model
        semantic_models/<TABLE>.yaml   <- per-table models (reference)
        skills/<capability>/SKILL.md   <- skill playbooks
        skills/skill_index.md
        simulation_config.json
        simulation_golden.json
        quality-report.md
        repo.json                      <- our manifest for this repo

The per-repo ``repo.json`` records identity, the semantic-model path, the list
of skill docs, and the Snowflake base tables referenced by the model — enough
for the later stages to run without re-reading Atlan.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path, PurePosixPath

import yaml
from rich.console import Console

from .atlan import AtlanClient, Repo

console = Console()


def download_all(client: AtlanClient, repo_guids: list[str], build_dir: Path) -> list[dict]:
    repos_dir = build_dir / "repos"
    repos_dir.mkdir(parents=True, exist_ok=True)

    # Resolve first so we can guarantee unique, collision-free slugs.
    resolved = [client.resolve_repo(g) for g in repo_guids]
    slugs = _unique_slugs(resolved)

    manifests = [
        _download_repo(client, repo, slug, repos_dir)
        for repo, slug in zip(resolved, slugs)
    ]
    index = {
        "repos": [
            {k: m[k] for k in ("guid", "name", "slug", "semantic_model")}
            for m in manifests
        ]
    }
    (repos_dir / "index.json").write_text(json.dumps(index, indent=2))
    return manifests


def _download_repo(client: AtlanClient, repo: Repo, slug: str, repos_dir: Path) -> dict:
    dest = repos_dir / slug
    dest.mkdir(parents=True, exist_ok=True)

    console.print(
        f"[bold]{repo.name}[/bold] [dim]({repo.guid})[/dim] "
        f"→ {len(repo.artifacts)} artifacts → [cyan]{dest}[/cyan]"
    )

    skill_docs: list[dict] = []
    semantic_model_path: str | None = None
    per_table_models: list[str] = []

    for art in repo.artifacts:
        rel = art.relative_path
        try:
            out_path = _safe_join(dest, rel)
        except ValueError as e:
            console.print(f"   [yellow]⚠ skipped unsafe artifact path {rel!r}: {e}[/yellow]")
            continue
        out_path.parent.mkdir(parents=True, exist_ok=True)
        content = client.download(art)
        out_path.write_text(content)

        parts = PurePosixPath(rel).parts
        if rel == "cortex/model.yaml":
            semantic_model_path = rel
        elif rel.startswith("semantic_models/"):
            per_table_models.append(rel)
        elif rel.startswith("skills/") and rel.endswith("SKILL.md") and len(parts) >= 3:
            # capability is the folder under skills/  (skills/<capability>/SKILL.md)
            capability = parts[1]
            skill_docs.append({
                "capability": capability,
                "path": rel,
                "title": _first_heading(content) or capability,
                "chars": len(content),
            })
        console.print(f"   [green]✓[/green] {rel} [dim]({len(content)} chars)[/dim]")

    base_tables = _extract_base_tables(dest, semantic_model_path)

    manifest = {
        "guid": repo.guid,
        "name": repo.name,
        "slug": slug,
        "qualified_name": repo.qualified_name,
        "description": repo.description,
        "output_skill_guid": repo.output_skill_guid,
        "semantic_model": semantic_model_path,
        "per_table_models": sorted(per_table_models),
        "skills": sorted(skill_docs, key=lambda s: s["path"]),
        "base_tables": base_tables,
        "artifacts": [asdict(a) for a in repo.artifacts],
    }
    (dest / "repo.json").write_text(json.dumps(manifest, indent=2))

    if not semantic_model_path:
        console.print(
            f"   [yellow]⚠ no cortex/model.yaml — repo '{repo.name}' cannot back a "
            "Cortex Analyst tool.[/yellow]"
        )
    return manifest


def _unique_slugs(repos: list[Repo]) -> list[str]:
    """Return a collision-free slug per repo, in input order."""
    seen: dict[str, int] = {}
    out: list[str] = []
    for repo in repos:
        base = repo.slug
        if base not in seen:
            seen[base] = 1
            out.append(base)
        else:
            seen[base] += 1
            suffix = repo.guid.replace("-", "")[:8]
            cand = f"{base}_{suffix}"
            console.print(
                f"   [yellow]⚠ slug collision on '{base}' — using '{cand}' for "
                f"{repo.name} ({repo.guid}).[/yellow]"
            )
            out.append(cand)
    return out


def _safe_join(dest: Path, rel: str) -> Path:
    """Join an artifact-supplied relative path under ``dest``, rejecting escapes."""
    p = PurePosixPath(rel)
    if p.is_absolute() or any(part == ".." for part in p.parts):
        raise ValueError("absolute path or parent traversal")
    out = (dest / rel).resolve()
    if not out.is_relative_to(dest.resolve()):
        raise ValueError("resolves outside the repo directory")
    return out


def _first_heading(markdown: str) -> str | None:
    for line in markdown.splitlines():
        line = line.strip()
        if line.startswith("# "):
            return line[2:].strip()
    return None


def _extract_base_tables(repo_dir: Path, semantic_model_rel: str | None) -> list[str]:
    """Return the fully-qualified Snowflake base tables in the Cortex model."""
    if not semantic_model_rel:
        return []
    try:
        doc = yaml.safe_load((repo_dir / semantic_model_rel).read_text())
    except Exception:
        return []
    out: list[str] = []
    for tbl in (doc or {}).get("tables", []) or []:
        bt = tbl.get("base_table") or {}
        db, sch, t = bt.get("database"), bt.get("schema"), bt.get("table")
        if db and sch and t:
            out.append(f"{db}.{sch}.{t}")
    return sorted(set(out))
