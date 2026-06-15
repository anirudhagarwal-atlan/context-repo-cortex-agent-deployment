# atlan-cortex-deploy

Deploy **Atlan Context Studio repositories** as **Snowflake Cortex Agents**.

For each context repo this tool:

1. **Downloads** every artifact from Atlan (the Cortex Analyst semantic model,
   the per-table models, and all skill playbooks).
2. **Stages** the repo's `cortex/model.yaml` as a Cortex Analyst semantic model
   in Snowflake.
3. **Attaches** the repo's skills (`skills/<capability>/SKILL.md`) as **native
   [Cortex Agent skills](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-skills)** —
   each `SKILL.md` folder is uploaded to the stage and listed in the agent's
   `skills` array; the agent orchestrator selects the relevant skill by
   name/description at query time and loads its full guidance.
4. **Creates a Cortex Agent** that wires those together: a text-to-SQL tool over
   the semantic model (which runs the SQL on its warehouse and returns rows) plus
   the attached skills.

It does this for any number of repos at once.

```
Atlan Context Studio repo                  Snowflake
┌─────────────────────────┐                ┌─────────────────────────────────────────┐
│ cortex/model.yaml        │ ── PUT ───▶    │ @STAGE/<repo>/model.yaml  (Analyst model)│
│ skills/*/SKILL.md        │ ── PUT ───▶    │ @STAGE/<repo>/skills/*/SKILL.md          │
│ semantic_models/*.yaml   │                │                                          │
└─────────────────────────┘                │ CREATE AGENT <repo>                      │
                                            │   ├─ tool:  cortex_analyst_text_to_sql   │
                                            │   │         (runs SQL on its warehouse)  │
                                            │   └─ skills: [ <capability> @STAGE/… ]   │
                                            └─────────────────────────────────────────┘
```

Skills are plain `SKILL.md` files on a stage — no Cortex Search service, no
embeddings, no extra table.

---

## Prerequisites

- **Python 3.10+** and (recommended) [`uv`](https://docs.astral.sh/uv/).
- **Atlan**: tenant URL + an API key (Settings → API Keys).
- **Snowflake**: an account with **Cortex Agents / Cortex Analyst / Cortex
  Search** enabled, and a role with privileges to create the objects below.
  - The **warehouse must already exist** — this tool does *not* create it
    (`create_infra` only makes the database/schema/stage; warehouse sizing is an
    account-policy decision).
  - The source tables referenced by each semantic model
    (e.g. `GTM_OPERATIONS_PROD.MARTS.DIM_ACCOUNTS`, listed in each repo's
    `repo.json` / `manifest.json`) must already exist and be readable by the role.

Minimum Snowflake privileges (adjust names):

```sql
-- Run as ACCOUNTADMIN (or a role that can grant these)
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_USER TO ROLE <deploy_role>;
GRANT USAGE, OPERATE ON WAREHOUSE <wh> TO ROLE <deploy_role>;

-- If create_infra: true (tool creates the database + schema + stage):
GRANT CREATE DATABASE ON ACCOUNT TO ROLE <deploy_role>;
-- otherwise pre-create them and grant usage:
GRANT USAGE ON DATABASE <db> TO ROLE <deploy_role>;
GRANT USAGE ON SCHEMA <db>.<schema> TO ROLE <deploy_role>;

-- Object-creation privileges in the target schema:
GRANT CREATE SCHEMA ON DATABASE <db> TO ROLE <deploy_role>;
GRANT CREATE STAGE ON SCHEMA <db>.<schema> TO ROLE <deploy_role>;
GRANT CREATE AGENT ON SCHEMA <db>.<schema> TO ROLE <deploy_role>;
-- The agent reads its semantic model + skill SKILL.md files from the stage:
GRANT READ, WRITE ON STAGE <db>.<schema>.<stage> TO ROLE <deploy_role>;  -- WRITE for PUT

-- And read access to every source table the semantic models query:
GRANT USAGE ON DATABASE <source_db> TO ROLE <deploy_role>;
GRANT USAGE ON SCHEMA   <source_db>.<source_schema> TO ROLE <deploy_role>;
GRANT SELECT ON ALL TABLES IN SCHEMA <source_db>.<source_schema> TO ROLE <deploy_role>;
```

---

## Install

```bash
git clone <this repo> && cd atlan-cortex-deploy
uv sync                      # or: python -m venv .venv && pip install -e .
cp .env.template .env        # fill in Atlan + Snowflake credentials
```

## Configure

1. **Secrets** → `.env` (see `.env.template`).
2. **Repos + deployment shape** → `config/deployment.yaml`. List the repos by
   their Context Studio URL or GUID:

   ```yaml
   repos:
     - https://eops1.atlan.com/context-studio/c3518bd4-9c42-41f4-becf-e50cfa673d9e
     - afd7f592-85bf-4b64-b813-8b1c0d51bbf2
   ```

   Key options under `deployment:`:

   | Option | Default | Meaning |
   |--------|---------|---------|
   | `mode` | `per_repo` | `per_repo` = one agent per repo; `unified` = one agent with one analyst tool per repo (all skills attached) |
   | `agent_name_prefix` | `atlan_` | per-repo agent name = `<prefix><repo_slug>` |
   | `orchestration_model` | (account default) | e.g. `claude-3-5-sonnet` |
   | `create_infra` | `true` | create DB/schema/stage if missing (warehouse must pre-exist) |
   | `use_rest_api` | `false` | `false` = `CREATE AGENT` SQL; `true` = Cortex Agents REST API |

## Run

```bash
# Full pipeline (prompts before touching Snowflake):
uv run atlan-cortex-deploy all
#   or step by step:
uv run atlan-cortex-deploy download   # → build/repos/<slug>/...
uv run atlan-cortex-deploy package    # → build/deploy/  (review SQL + specs, no Snowflake)
uv run atlan-cortex-deploy deploy     # execute against Snowflake
uv run atlan-cortex-deploy verify     # checks; add --ask "your question" to test an agent
```

`package` is fully offline — inspect `build/deploy/DEPLOY.sql`, the per-agent
`build/deploy/agents/*.spec.yaml`, and `build/deploy/manifest.json` before
deploying. You can also run `build/deploy/DEPLOY.sql` yourself with SnowSQL or
`snow sql -f` if you prefer not to grant the tool a connection.

---

## What gets created in Snowflake

For target `DB.SCHEMA` (default `CORTEX_AGENTS.PUBLIC`):

| Object | Name | Purpose |
|--------|------|---------|
| Stage | `DB.SCHEMA.ATLAN_SEMANTIC_MODELS` | holds `<repo>/model.yaml` (Analyst models) and `<repo>/skills/<cap>/SKILL.md` (agent skills) |
| Agent(s) | `DB.SCHEMA.ATLAN_<REPO_SLUG>` (per_repo) or `DB.SCHEMA.ATLAN_CONTEXT_AGENT` (unified) | the deployable Cortex Agent(s), each with a Cortex Analyst tool + attached skills |

No table or Cortex Search service is created — skills are stage-resident
`SKILL.md` files referenced directly by the agent.

## Using the deployed agent

- **Snowflake Intelligence UI**: the agents appear under your database/schema.
- **REST run** (what `verify --ask` uses):
  `POST /api/v2/databases/{db}/schemas/{schema}/agents/{name}:run`.
- **Quick test**: `uv run atlan-cortex-deploy verify --ask "What is total ARR by region?"`

---

## How Atlan maps to Cortex

| Atlan Context Studio | Snowflake Cortex |
|----------------------|------------------|
| `cortex/model.yaml` (assembled semantic model) | Cortex Analyst semantic model, staged at `@STAGE/<repo>/model.yaml`, used by a `cortex_analyst_text_to_sql` tool |
| `skills/<capability>/SKILL.md` | native **agent skill**: uploaded to `@STAGE/<repo>/skills/<capability>/`, listed in the agent's `skills` array (frontmatter `name`/`description` added so Cortex can register it) |
| repo description + skill index | agent `instructions` (response + orchestration + sample questions) |
| `simulation_golden.json` questions | agent `sample_questions` |

The semantic model is used **as-is** (the Atlan builder already emits the Cortex
Analyst stage-YAML format), so column semantics, synonyms, relationships,
verified queries, and metrics carry straight through.

## Troubleshooting

- **HTTP 1010 from Atlan** — the tenant is behind Cloudflare; this tool already
  sends a browser User-Agent. If you still see it, your API key/tenant URL is
  wrong.
- **`PUT` does nothing / file not found** — `PUT` runs through the connector
  (not the Snowsight worksheet UI). The tool handles this; if running
  `DEPLOY.sql` manually, use SnowSQL or `snow sql -f`.
- **Agent created but answers "no data"** — confirm the deploy role can
  `SELECT` the semantic model's base tables (listed in each repo's `repo.json`
  and in `manifest.json`).
- **`CREATE AGENT` unsupported** — your account may not have Cortex Agents
  enabled, or the region lacks it. Set `use_rest_api: true` to try the REST
  path, or contact Snowflake to enable Cortex Agents.
- **`CREATE AGENT` rejects `skills`** — attaching skills via `CREATE … FROM
  SPECIFICATION` is newer than the REST `PUT` / `ALTER AGENT … MODIFY LIVE
  VERSION` paths. The `deploy` command **auto-falls back to the REST API**
  (the documented method for skills) if the SQL CREATE fails on an agent that
  has skills. To force REST from the start, set `use_rest_api: true`. If running
  `DEPLOY.sql` manually and CREATE rejects `skills`, create the agent without the
  `skills:` block, then run `ALTER AGENT <name> MODIFY LIVE VERSION SET
  SPECIFICATION = $$ <full spec incl. skills> $$;`.

## Layout

```
config/deployment.yaml        # repos + deployment options
src/atlan_cortex_deploy/      # download → build → package → deploy → verify
build/repos/<slug>/           # downloaded artifacts (+ repo.json)
build/deploy/                 # generated SQL, agent specs, DEPLOY.sql, manifest.json
```
