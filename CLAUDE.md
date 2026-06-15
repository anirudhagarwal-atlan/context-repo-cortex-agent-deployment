# CLAUDE.md — atlan-cortex-deploy operating playbook

This repo is a CLI that downloads one or more **Atlan Context Studio** repositories and deploys them as **Snowflake Cortex Agent(s)**. Each Context repo carries a Cortex Analyst semantic model (`cortex/model.yaml`) plus skill playbooks (`skills/<capability>/SKILL.md`); the tool stages those to Snowflake and creates agents from a spec. The headline capability is **multi-repo → one unified agent**: in `unified` mode it builds a single Cortex Agent that gets one `cortex_analyst_text_to_sql` tool per repo (each over that repo's own staged `model.yaml`) plus every repo's skills attached (skill names namespaced `<repo-slug>-<capability>`). In `per_repo` mode it builds one agent per repo instead. Customers run this against **their own** Atlan tenant + PAT and **their own** Snowflake account.

When the customer says something like *"deploy these context repos as a Cortex agent: `<id1> <id2>`"*, follow the runbook below.

---

## Runbook

### 0. Confirm prerequisites
- Python 3.10+ and `uv` installed (`uv --version`). Dependencies install via `uv sync`.
- An Atlan tenant with the Context Studio repos already **finished building** (each repo must have a `contextOutputSkill` and a `cortex/model.yaml`, or it cannot back an analyst tool).
- A Snowflake account with **Cortex Agents / Cortex Analyst enabled**, and the target **warehouse already created** (this tool never creates the warehouse).
- The Snowflake role needs: `SNOWFLAKE.CORTEX_USER`; `CREATE DATABASE` / `CREATE SCHEMA` / `CREATE STAGE` / `CREATE AGENT` (or pre-create infra and set `create_infra: false`); READ/WRITE on the stage; and `SELECT` on the base tables the semantic models reference.

### 1. Fill `.env` (copy from `.env.template`)
`.env` is gitignored and holds all secrets. Every required variable:

| Variable | Where the customer gets it |
|---|---|
| `ATLAN_BASE_URL` | Their tenant URL, e.g. `https://<tenant>.atlan.com` |
| `ATLAN_API_KEY` | Atlan **Settings → API Keys** (Personal Access Token, used as a Bearer token) |
| `SNOWFLAKE_ACCOUNT` | Snowflake account identifier, e.g. `ab12345.us-east-1` or `myorg-myaccount` |
| `SNOWFLAKE_USER` | Snowflake username (a service user is recommended) |
| `SNOWFLAKE_ROLE` | Role with the privileges in step 0 |
| `SNOWFLAKE_WAREHOUSE` | An existing warehouse |

Then pick **one** auth method (must match `snowflake.auth` in the config):
- **keypair** (recommended for service accounts): `SNOWFLAKE_PRIVATE_KEY_PATH=/abs/path/to/rsa_key.p8` and `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` (leave blank if the key is unencrypted).
- **password**: `SNOWFLAKE_PASSWORD=<password>`.

### 2. Put the customer's repo IDs into `config/deployment.yaml`
Edit the `repos:` list. Each entry can be a **bare GUID** or a full `https://<tenant>/context-studio/<guid>` URL (the tool strips it to the GUID either way):

```yaml
repos:
  - https://<tenant>.atlan.com/context-studio/<id1>
  - <id2>
```

Set the deployment shape:
```yaml
deployment:
  mode: unified        # combine all repos into ONE agent (the multi-repo headline)
  # mode: per_repo     # one agent per repo instead
```

Confirm the Snowflake target block (defaults: `database: CORTEX_AGENTS`, `schema: PUBLIC`, `stage: ATLAN_SEMANTIC_MODELS`). Other keys: `agent_name_prefix` (`atlan_`, used for per_repo agent names `<prefix><repo_slug>`), `unified_agent_name` (`atlan_context_agent`), `orchestration_model` (blank = account default), `create_infra` (`true`), `use_rest_api` (`false`), `include_sql_exec` (`false`).

### 3. Download → Package → Review → Deploy → Verify
```bash
uv run atlan-cortex-deploy download   # pull repos into build/repos/<slug>/
uv run atlan-cortex-deploy package    # build reviewable SQL + specs into build/deploy/ (OFFLINE)
```
**Review `build/deploy/` before deploying** — nothing has touched Snowflake yet:
- `build/deploy/DEPLOY.sql` — the full runnable script.
- `build/deploy/sql/01_infra.sql`, `02_stage_upload.sql` (PUTs), `03_agents.sql` (CREATE AGENT).
- `build/deploy/agents/<AGENT>.spec.yaml` and `.rest.json` — the agent spec (tools, tool_resources, skills, instructions).
- `build/deploy/manifest.json` — summary of models, skills, agents, and any **warnings** (e.g. a repo with skills but no `model.yaml`). Surface warnings to the user.

Then deploy and verify:
```bash
uv run atlan-cortex-deploy deploy     # WRITES to Snowflake — see guardrails
uv run atlan-cortex-deploy verify --ask "what were total sales last quarter?"
```
`deploy` order: `USE WAREHOUSE` → create db/schema/stage (if `create_infra`) → PUT each `model.yaml` and each `skills/<cap>/SKILL.md` folder to the stage → `CREATE OR REPLACE AGENT ... FROM SPECIFICATION` (auto REST fallback if `use_rest_api: true` or if the SQL CREATE rejects the `skills:` block). `verify` checks staged files + `SHOW AGENTS`, and `--ask "<q>"` runs one question through the first agent. Results land in `build/deploy/deploy_result.json`.

> `uv run atlan-cortex-deploy all` runs download → package → deploy → verify in one shot (still prompts before writing). Global flags on every command: `--config` (default `config/deployment.yaml`), `--build-dir` (default `build`).

---

## Guardrails for Claude
- `download`, `package`, and `verify` are **safe** to run on your own.
- `deploy` (and `all`) **WRITE to Snowflake** — they create databases/schemas/stages, PUT files, and create/replace agents. **Confirm with the user before running `deploy`.** Always show the planned agent count and the target `account/database.schema` first.
- `deploy --yes` and `all --yes` **skip the confirmation prompt**. **Never pass `--yes` to auto-bypass confirmation** unless the user has explicitly told you to. Default to running without `--yes` so the CLI's own prompt also fires.
- `CREATE OR REPLACE AGENT` **replaces** an existing agent of the same name — call this out if redeploying.
- **Never commit or push** `.env`, `secrets/`, or `*.p8` files (they are gitignored — keep it that way). Never print secret values back to the user.
- `build/` is gitignored; it is scratch/review output, not committed artifacts.

---

## Troubleshooting

| Symptom | Cause & fix |
|---|---|
| `Insufficient privileges to operate on ...` (database/schema/stage/agent) | Role is missing DDL grants. Grant `CREATE DATABASE`/`CREATE SCHEMA`/`CREATE STAGE`/`CREATE AGENT` to `SNOWFLAKE_ROLE`, or pre-create the infra and set `create_infra: false`. Also grant `SNOWFLAKE.CORTEX_USER`. |
| `Role '<role>' ... not granted to user` / connection role error | The role isn't granted to `SNOWFLAKE_USER`. Run `GRANT ROLE <role> TO USER <user>;`, or correct `SNOWFLAKE_ROLE`. |
| `CREATE AGENT ... FROM SPECIFICATION` fails / skills block rejected / Cortex not available on this account | Set `deployment.use_rest_api: true` to create agents via the Cortex Agents REST API (the documented path for skills). The tool also auto-falls back to REST when a SQL CREATE with skills is rejected. Confirm Cortex Agents/Analyst are enabled for the account/region. |
| Agent answers "no data" / analyst returns nothing | The role lacks `SELECT` on the model's base tables. Grant `SELECT` on the fully-qualified base tables (see `base_tables` in `manifest.json` / each repo's `repo.json`). |
| `Repo ... has no contextOutputSkill` / `is a '...', not a ContextRepository` | The GUID isn't a finished Context Studio repo. Use the GUID from the `/context-studio/<guid>` URL and ensure the repo finished building. |
| `auth=keypair requires SNOWFLAKE_PRIVATE_KEY_PATH` / `auth=password requires SNOWFLAKE_PASSWORD` | `.env` auth vars don't match `snowflake.auth` in the config. Set the matching variable. |
| `No REST session token on the Snowflake connection` (during REST create / `--ask`) | The session isn't token-authenticated as REST needs. Use keypair or password auth that yields a session token; re-run. |
| Warning: repo has skills but no `model.yaml` | That repo backs no analyst tool. In `unified` its skills still attach to the agent; in `per_repo` it yields no agent. Confirm the repo finished building if a model was expected. |

---

## Repo map (where things live)
- `src/atlan_cortex_deploy/cli.py` — Click entrypoint (`download` / `package` / `deploy` / `verify` / `all`).
- `config.py` — loads `config/deployment.yaml` + `.env`; substitutes `${VAR}` tokens; validates `mode` and `auth`.
- `atlan.py` — resolves a Context repo GUID → output Skill → artifacts; downloads via presigned URLs.
- `download.py` — writes `build/repos/<slug>/` and a per-repo `repo.json` (incl. `base_tables`).
- `build.py` — pure planner: staged models, skills, and agent specs (`DeploymentPlan`).
- `package.py` — writes the reviewable `build/deploy/` bundle.
- `deploy.py` — executes the plan against Snowflake (with REST fallback).
- `verify.py` — post-deploy checks + optional `--ask` run.
- `snowflake_session.py` — connector, keypair/password auth, `PUT`, REST token/host.
