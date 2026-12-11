# Software Factory on Databricks

An SDLC board where a human states an intent, a **requirements agent** turns it into a spec through
conversation, a human **signs off**, a **build agent** implements it in a Databricks Sandbox, CI and a
deterministic gate check the PR, a human merges, and **CI releases**.

**App:** https://software-factory-7474656642956236.aws.databricksapps.com · **How it works:** `/overview`
(also `docs/software-factory-overview.html`)

```
 Intent ──► Requirements ──► Sign-off ──► Build ──► Review ──► Release ──► Done
 (chat box)  agent ⇄ human     human       agent     CI + gate   CI workflow
             writes specs/…    pins commit  opens PR  human merges
```

| Piece | Where |
|---|---|
| Orchestrator + board (Databricks App, FastAPI) | `controller/app.py`, `controller/factory/service.py` |
| State only (Lakebase project `software-factory`, schema `sdlc`) | changes, agent sessions, sign-offs, PR links, audit events |
| Specs (content) | `specs/<change-id>/requirements.md` in the project's primary repo |
| Conversation (content) | the agent's Omnigent session transcript (relayed live, never stored) |
| Agents | `agents/requirements.yaml`, `agents/builder.yaml` — Claude Code in Omnigent managed sandboxes, run as the app's service principal |
| Policies | `policies/guardrails.yaml` → Omnigent CEL session policies + cost budget (`controller/factory/policies.py`) |
| Scheduler | in-app loop every 30 s (`FACTORY_TICK_SECONDS`), one leader via Postgres advisory lock |
| Review gate | spec unchanged since sign-off · PR within scope · CI green → commit status `factory/gate` |
| Release | `.github/workflows/release.yml` on `main` (bundle deploy) |

## Setup
1. **GitHub token for the agents** (the app's service principal pushes branches and posts `factory/gate`):
   `databricks secrets put-secret software-factory github-token` with a token that can push to the project repos.
   On start the app registers it as the service principal's Git credential.
2. **Release credentials** in the GitHub repo secrets: `DATABRICKS_HOST`, `DATABRICKS_CLIENT_ID`,
   `DATABRICKS_CLIENT_SECRET` (a service principal with CAN_MANAGE on the app and on `/Workspace/software-factory`).
3. Optional: branch protection on `main` requiring `factory/gate` and `ci / tests`.

## Develop
```bash
uv venv -p 3.11 .venv && uv pip install -p .venv -r requirements-dev.txt
.venv/bin/python -m pytest
databricks bundle deploy && databricks bundle run software_factory
```

## Limits
- One GitHub token for all agent sessions (the service principal's Git credential).
- Chat is the only intake channel today; Jira and others are planned as additional channels to the same agent session.
- The app's sessions belong to its service principal, so they show in the factory chat, not in your Omnigent sidebar.
