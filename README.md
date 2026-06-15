# atlan-cortex-deploy

Deploy one or more **Atlan Context Studio repositories** as **Snowflake Cortex Agents** — point the tool at the context repos you built in Atlan, and it downloads them, stages their semantic models and skills in your Snowflake account, and creates the Cortex Agent(s) that wire everything together.

The headline use case: **list several context repo IDs and get back one combined Cortex Agent** (`deployment.mode: unified`) — a single agent with one Cortex Analyst (text-to-SQL) tool per repo and every repo's skills attached. You can also create **one agent per repo** (`deployment.mode: per_repo`).

---

## What it does

For each context repo this tool:

1. **Downloads** every artifact from your Atlan tenant — the Cortex Analyst semantic model (`cortex/model.yaml`), the per-table models, and all skill playbooks (`skills/<capability>/SKILL.md`).
2. **Stages** each repo's `cortex/model.yaml` as a Cortex Analyst semantic model in Snowflake.
3. **Attaches** each repo's skills as native [Cortex Agent skills](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-skills): every `SKILL.md` folder is uploaded to the stage and listed in the agent's `skills` array. The agent orchestrator selects the relevant skill by name/description at query time and loads its full guidance — no Cortex Search service, no embeddings, no extra table.
4. **Creates a Cortex Agent** that wires those together: a `cortex_analyst_text_to_sql` tool over the semantic model (which generates SQL, runs it on its warehouse, and returns rows) plus the attached skills.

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

### Deployment modes

| Mode | Result |
|------|--------|
| **`unified`** (combine many repos into one agent) | **ONE** Cortex Agent with **one Cortex Analyst tool per repo** (each over its own staged `model.yaml`) and **every repo's skills attached**. Skill names are namespaced `<repo-slug>-<capability>` so they don't collide. The agent routes each question to the analyst whose domain matches, and can combine results across domains. |
| **`per_repo`** | One Cortex Agent **per repo**, named `<agent_name_prefix><repo_slug>`. Each agent gets only its own repo's analyst tool and skills. |

> A repo with skills but no `cortex/model.yaml` backs no Cortex Analyst tool: in `unified` mode its skills still attach to the combined agent; in `per_repo` mode it yields no agent. The tool warns you in either case.

---

## Prerequisites

- **Python 3.10+** and [`uv`](https://docs.astral.sh/uv/) (recommended).
- **Atlan**: your tenant URL and an Atlan API key — a Personal Access Token used as a Bearer token (Atlan → **Settings → API Keys**). The repos you want to deploy must already exist in Context Studio and have finished building (each must have an output skill / artifacts).
- **Snowflake**: an account with **Cortex Agents** and **Cortex Analyst** enabled, plus a role with the privileges listed below.
  - The **warehouse must already exist** — this tool does **not** create it (sizing and auto-suspend are account-policy decisions; `create_infra` only makes the database/schema/stage).
  - The source tables referenced by each semantic model must already exist and be readable by the deploy role.

---

## Install

```bash
git clone <this-repo-url>
cd atlan-cortex-deploy
uv sync                      # or: python -m venv .venv && pip install -e .
cp .env.template .env        # then fill in your Atlan + Snowflake credentials
```

---

## Configure

There are two files:

- **`.env`** — secrets and connection details (git-ignored).
- **`config/deployment.yaml`** — the repo list and deployment shape (safe to commit; it references secrets via `${VAR}` tokens that are substituted from the environment at load time).

### 1. Secrets — `.env`

Copy `.env.template` to `.env` and fill in your own values:

```bash
# ---- Atlan ----------------------------------------------------------------
ATLAN_BASE_URL=https://<your-tenant>.atlan.com
ATLAN_API_KEY=<your-atlan-api-key>        # Settings → API Keys (Bearer token)

# ---- Snowflake ------------------------------------------------------------
SNOWFLAKE_ACCOUNT=<SNOWFLAKE_ACCOUNT>     # e.g. ab12345.us-east-1  or  myorg-myaccount
SNOWFLAKE_USER=<service_user>
SNOWFLAKE_ROLE=<ROLE>
SNOWFLAKE_WAREHOUSE=<warehouse>           # must already exist

# Auth — choose ONE (and set `auth:` in deployment.yaml to match)
# (a) key-pair (recommended for service accounts):
SNOWFLAKE_PRIVATE_KEY_PATH=/abs/path/to/rsa_key.p8
SNOWFLAKE_PRIVATE_KEY_PASSPHRASE=         # leave blank if the key is unencrypted
# (b) password:
# SNOWFLAKE_PASSWORD=<password>
```

| Variable | Required | Notes |
|----------|----------|-------|
| `ATLAN_BASE_URL` | yes | Your Atlan tenant URL, e.g. `https://<your-tenant>.atlan.com`. |
| `ATLAN_API_KEY` | yes | Atlan Personal Access Token, sent as a Bearer token. |
| `SNOWFLAKE_ACCOUNT` | yes | Your Snowflake account identifier. |
| `SNOWFLAKE_USER` | yes | The user the tool connects as. |
| `SNOWFLAKE_ROLE` | recommended | The role used for deployment (see privileges below). |
| `SNOWFLAKE_WAREHOUSE` | yes | Must already exist. |
| `SNOWFLAKE_PRIVATE_KEY_PATH` | for keypair | Path to your PEM private key. |
| `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` | optional | Only if the key is encrypted. |
| `SNOWFLAKE_PASSWORD` | for password | Only when `auth: password`. |

### 2. Repos + deployment shape — `config/deployment.yaml`

List the context repos you want to deploy by their **Context Studio URL** or **bare GUID** — both forms work. The example below shows the headline flow: **multiple repos combined into one unified agent.**

```yaml
atlan:
  base_url: ${ATLAN_BASE_URL}        # read from .env

# Context Studio repositories to deploy.
# Either a bare GUID or the full https://<your-tenant>.atlan.com/context-studio/<repo-guid> URL works.
repos:
  - https://<your-tenant>.atlan.com/context-studio/<repo-guid-1>
  - https://<your-tenant>.atlan.com/context-studio/<repo-guid-2>
  - <repo-guid-3>                    # bare GUID is also accepted

snowflake:
  account:   ${SNOWFLAKE_ACCOUNT}
  user:      ${SNOWFLAKE_USER}
  role:      ${SNOWFLAKE_ROLE}
  warehouse: ${SNOWFLAKE_WAREHOUSE}

  # Where the deployed objects live (the stage holding model YAMLs + skill
  # SKILL.md folders, and — by default — the agents themselves).
  database: CORTEX_AGENTS
  schema:   PUBLIC
  stage:    ATLAN_SEMANTIC_MODELS

  # Auth: "keypair" (recommended for service accounts) or "password".
  auth: keypair

deployment:
  # "unified"  -> ONE agent with one Cortex Analyst tool per repo (all skills attached).
  # "per_repo" -> one agent per repo.
  mode: unified

  agent_name_prefix:  atlan_              # per_repo agents: <prefix><repo_slug>
  unified_agent_name: atlan_context_agent # the single combined agent's name

  # Orchestration model for the agent. Leave blank for the Snowflake account
  # default. Example: claude-3-5-sonnet
  orchestration_model:

  create_infra: true     # create db/schema/stage if missing (warehouse must pre-exist)
  use_rest_api: false    # false = CREATE AGENT via SQL; true = Cortex Agents REST API
  include_sql_exec: false
```

**Configuration reference**

| Key | Default | Meaning |
|-----|---------|---------|
| `atlan.base_url` | `${ATLAN_BASE_URL}` | Your tenant URL. The API key comes from `ATLAN_API_KEY`. |
| `repos` | (required) | List of Context Studio URLs or bare GUIDs to deploy. |
| `snowflake.account` / `user` / `role` / `warehouse` | from `.env` | Connection details. The warehouse must already exist. |
| `snowflake.database` | `CORTEX_AGENTS` | Target database for the stage and agents. |
| `snowflake.schema` | `PUBLIC` | Target schema. |
| `snowflake.stage` | `ATLAN_SEMANTIC_MODELS` | Internal stage holding model YAMLs and skill folders. |
| `snowflake.auth` | `keypair` | `keypair` or `password`. |
| `deployment.mode` | `per_repo` | `unified` (one combined agent) or `per_repo` (one agent each). |
| `deployment.agent_name_prefix` | `atlan_` | Prefix for per-repo agent names: `<prefix><repo_slug>`. |
| `deployment.unified_agent_name` | `atlan_context_agent` | Name of the single combined agent in `unified` mode. |
| `deployment.orchestration_model` | (account default) | Orchestration model, e.g. `claude-3-5-sonnet`. |
| `deployment.create_infra` | `true` | Create database/schema/stage if missing. Set `false` to use pre-created infra. |
| `deployment.use_rest_api` | `false` | `false` = `CREATE AGENT` via SQL; `true` = Cortex Agents REST API. |
| `deployment.include_sql_exec` | `false` | Add an explicit SQL-exec tool. Off by default — the analyst tool already runs its own SQL. |

> Repo slugs are derived from the repo name (lowercased, non-alphanumerics replaced with `_`). If two repos produce the same slug, the tool appends a short GUID fragment and warns you, so names stay collision-free.

---

## Run

You can run the whole pipeline at once, or step by step. The tool entrypoint is `atlan-cortex-deploy`, invoked via `uv run`.

```bash
# Full pipeline (prompts once before touching Snowflake):
uv run atlan-cortex-deploy all

# ...or step by step:
uv run atlan-cortex-deploy download   # → build/repos/<slug>/...        (pulls repos from Atlan)
uv run atlan-cortex-deploy package    # → build/deploy/                 (reviewable SQL + specs, OFFLINE)
uv run atlan-cortex-deploy deploy     # execute against Snowflake
uv run atlan-cortex-deploy verify     # post-deploy checks
```

**Commands**

| Command | What it does |
|---------|--------------|
| `download` | Pulls every configured repo from Atlan into `build/repos/<slug>/` (artifacts + a `repo.json` manifest). |
| `package` | Builds the reviewable deployment bundle into `build/deploy/` — **fully offline, no Snowflake connection**. |
| `deploy` | Connects to Snowflake and executes the plan (stages files, creates agents). |
| `verify` | Confirms the staged models + skills and the agents exist; optionally runs a test question. |
| `all` | `download → package → deploy → verify` in one shot. |

**Flags**

- `--config <path>` — path to `deployment.yaml` (default `config/deployment.yaml`). Global to all commands.
- `--build-dir <dir>` — working directory for downloads and generated artifacts (default `build`). Global to all commands.
- `--yes` — on `deploy` and `all`, skip the confirmation prompt (useful for CI). Without it, you'll be asked to confirm before anything is created in Snowflake:
  ```
  Deploy N agent(s) + M model(s) to <SNOWFLAKE_ACCOUNT>/CORTEX_AGENTS.PUBLIC? [y/N]
  ```
- `--ask "<question>"` — on `verify`, run one natural-language question through the first agent and print the answer:
  ```bash
  uv run atlan-cortex-deploy verify --ask "What is total ARR by region?"
  ```

### Review before deploying

`package` is fully offline. Before you deploy, inspect the generated bundle in `build/deploy/`:

- `DEPLOY.sql` — a single runnable script (infra → stage uploads → `CREATE AGENT`).
- `agents/<AGENT>.spec.yaml` — the `FROM SPECIFICATION` body for each agent.
- `agents/<AGENT>.rest.json` — the equivalent Cortex Agents REST payload.
- `manifest.json` — a summary of models, skills, agents, and any warnings.
- `stage/<slug>/...` — a local mirror of exactly what gets uploaded to the Snowflake stage.

If you'd rather not give the tool a Snowflake connection, you can run `DEPLOY.sql` yourself with SnowSQL or `snow sql -f` **from the `build/deploy/` directory** (all `PUT` paths are relative to it). Note that `PUT` is not supported in the Snowsight worksheet UI.

---

## What gets created in Snowflake

For target `DATABASE.SCHEMA` (default `CORTEX_AGENTS.PUBLIC`):

| Object | Name | Purpose |
|--------|------|---------|
| Stage | `CORTEX_AGENTS.PUBLIC.ATLAN_SEMANTIC_MODELS` (with `DIRECTORY = (ENABLE = TRUE)`) | Holds `<repo>/model.yaml` (Analyst models) and `<repo>/skills/<capability>/SKILL.md` (agent skills). |
| Agent — `unified` | `CORTEX_AGENTS.PUBLIC.ATLAN_CONTEXT_AGENT` | One combined Cortex Agent: one `cortex_analyst_text_to_sql` tool per repo + every repo's skills. |
| Agent(s) — `per_repo` | `CORTEX_AGENTS.PUBLIC.ATLAN_<REPO_SLUG>` | One Cortex Agent per repo, each with its own analyst tool + skills. |

The database, schema, and stage are created only when `create_infra: true`. **No table and no Cortex Search service are created** — skills are stage-resident `SKILL.md` files referenced directly by the agent.

### Deploy steps (in order)

1. `USE WAREHOUSE <warehouse>`.
2. Infrastructure (only if `create_infra: true`): `CREATE DATABASE / SCHEMA / STAGE IF NOT EXISTS`. The warehouse is **never** created.
3. `PUT` each repo's `model.yaml` to the stage.
4. `PUT` each repo's `skills/<capability>/SKILL.md` folder to the stage.
5. `CREATE OR REPLACE AGENT ... FROM SPECIFICATION` for each agent. If `use_rest_api: true`, the agent is created via the Cortex Agents REST API instead (`POST /api/v2/databases/{db}/schemas/{schema}/agents?createMode=orReplace`). If the SQL `CREATE` rejects the `skills` block on your account, the tool **automatically falls back to the REST API** (the documented method for attaching skills).

A `build/deploy/deploy_result.json` records what was created and any errors.

### Using the deployed agent

- **Snowflake Intelligence UI**: the agents appear under your `CORTEX_AGENTS.PUBLIC` database/schema.
- **Quick test**: `uv run atlan-cortex-deploy verify --ask "your question"` runs the question through the first agent via the run endpoint `POST /api/v2/databases/{db}/schemas/{schema}/agents/{name}:run`.

---

## Required Snowflake privileges

Granted to your deploy role (run as `ACCOUNTADMIN` or a role that can grant these — substitute your own names):

```sql
-- Cortex access:
GRANT DATABASE ROLE SNOWFLAKE.CORTEX_USER TO ROLE <ROLE>;
GRANT USAGE, OPERATE ON WAREHOUSE <warehouse> TO ROLE <ROLE>;

-- If create_infra: true (tool creates the database + schema + stage):
GRANT CREATE DATABASE ON ACCOUNT TO ROLE <ROLE>;
-- ...otherwise pre-create them and grant usage:
GRANT USAGE ON DATABASE CORTEX_AGENTS TO ROLE <ROLE>;
GRANT USAGE ON SCHEMA  CORTEX_AGENTS.PUBLIC TO ROLE <ROLE>;

-- Object-creation privileges in the target schema:
GRANT CREATE SCHEMA ON DATABASE CORTEX_AGENTS TO ROLE <ROLE>;
GRANT CREATE STAGE ON SCHEMA CORTEX_AGENTS.PUBLIC TO ROLE <ROLE>;
GRANT CREATE AGENT ON SCHEMA CORTEX_AGENTS.PUBLIC TO ROLE <ROLE>;

-- The tool PUTs files to the stage; the agent reads its model + SKILL.md from it:
GRANT READ, WRITE ON STAGE CORTEX_AGENTS.PUBLIC.ATLAN_SEMANTIC_MODELS TO ROLE <ROLE>;

-- And read access to every source table the semantic models query:
GRANT USAGE ON DATABASE <source_db> TO ROLE <ROLE>;
GRANT USAGE ON SCHEMA  <source_db>.<source_schema> TO ROLE <ROLE>;
GRANT SELECT ON ALL TABLES IN SCHEMA <source_db>.<source_schema> TO ROLE <ROLE>;
```

In short, the deploy role needs: `SNOWFLAKE.CORTEX_USER`; `USAGE`/`OPERATE` on the warehouse; `CREATE DATABASE`/`SCHEMA`/`STAGE`/`AGENT` (or pre-created infra with `create_infra: false`); `READ`/`WRITE` on the stage; and `SELECT` on the base tables the models reference.

---

## How Atlan maps to Cortex

| Atlan Context Studio | Snowflake Cortex |
|----------------------|------------------|
| `cortex/model.yaml` (assembled semantic model) | Cortex Analyst semantic model, staged at `@STAGE/<repo>/model.yaml`, used by a `cortex_analyst_text_to_sql` tool |
| `skills/<capability>/SKILL.md` | native **agent skill**: uploaded to `@STAGE/<repo>/skills/<capability>/`, listed in the agent's `skills` array (name/description frontmatter added so Cortex can register it) |
| repo description + skills | agent `instructions` (response + orchestration) |
| `simulation_golden.json` / `simulation_config.json` questions | agent `sample_questions` |

The semantic model is used **as-is** (the Atlan builder already emits the Cortex Analyst stage-YAML format), so column semantics, synonyms, relationships, verified queries, and metrics carry straight through.

---

## Troubleshooting

- **HTTP 1010 from Atlan** — your tenant is behind Cloudflare, which rejects non-browser User-Agents. The tool already sends a browser User-Agent on every call. If you still see it, double-check `ATLAN_BASE_URL` and `ATLAN_API_KEY`.
- **`<guid> is a '...', not a ContextRepository`** — use the GUID from the `/context-studio/<repo-guid>` URL, not another asset's GUID.
- **`Repo ... has no contextOutputSkill`** — the repo hasn't finished building in Context Studio. Wait for the build to complete, then retry `download`.
- **`PUT` does nothing / file not found** — `PUT` runs through the Snowflake connector (not the Snowsight worksheet UI). The tool handles this; if you run `DEPLOY.sql` by hand, use SnowSQL or `snow sql -f` **from the `build/deploy/` directory**.
- **Agent created but answers "no data"** — confirm the deploy role can `SELECT` the semantic model's base tables (listed in each repo's `repo.json` and in `build/deploy/manifest.json`).
- **`CREATE AGENT` unsupported** — your account may not have Cortex Agents enabled, or the region lacks it. Set `use_rest_api: true` to try the REST path, or contact Snowflake to enable Cortex Agents.
- **`CREATE AGENT` rejects `skills`** — attaching skills via `CREATE ... FROM SPECIFICATION` is newer than the REST path on some accounts. The `deploy` command **auto-falls back to the REST API** when a `CREATE` with skills fails. To force REST from the start, set `use_rest_api: true`. If running `DEPLOY.sql` manually and `CREATE` rejects `skills`, create the agent without the `skills:` block, then attach them with `ALTER AGENT <name> MODIFY LIVE VERSION SET SPECIFICATION = $$ <full spec incl. skills> $$;`.
- **`auth=keypair requires SNOWFLAKE_PRIVATE_KEY_PATH`** / **`auth=password requires SNOWFLAKE_PASSWORD`** — your `.env` doesn't match `snowflake.auth` in `deployment.yaml`. Set the matching credential.

---

## Project layout

```
config/deployment.yaml        # repos + deployment options (safe to commit)
.env                          # secrets (git-ignored)
src/atlan_cortex_deploy/      # download → build → package → deploy → verify
build/repos/<slug>/           # downloaded artifacts (+ repo.json manifest)
build/deploy/                 # generated SQL, agent specs, DEPLOY.sql, manifest.json
```
