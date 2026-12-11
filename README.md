# Software Factory on Databricks (v1, self-hosting)

An agentic SDLC control plane: **specs are the control plane**, agents get **bounded work orders**,
run in **Databricks Sandboxes via Omnigent**, and nothing merges or releases without **evidence and a
human**. The factory's own requirements live in the factory, so it improves itself through its own UI.

Concept and decisions: [`docs/concept/software-factory-summary.md`](docs/concept/software-factory-summary.md),
[`docs/adr/0001-initial-decisions.md`](docs/adr/0001-initial-decisions.md).

**App:** https://software-factory-7474656642956236.aws.databricksapps.com (workspace `supertelco-fevm`)

## How it works

```
Requirement (DRAFT) ──human approves──► APPROVED vN ─┐
Work item (intake, rule-based risk tier) ────────────┴─► Work order (pins REQ@vN)
  DRAFT ─human─► SPEC_APPROVED ─► COMPILED (spec + CEL policies + policy hash)
  ─human "Dispatch"─► dispatch REQUESTED ─► reconcile job (runs as dispatch identity)
  ─► Omnigent managed sandbox session (title = WO id, repo cloned, policies attached, work order = 1st message)
  ─► DISPATCHED ─► RUNNING ─► PR_OPEN (branch wo/<WO>) ─► evidence gate ─► VERIFIED
  ─human review─► APPROVED ─codeowner merges on GitHub─► MERGED ─human─► RELEASED
  side states: BLOCKED_EVIDENCE · ESCALATED · STALE (requirement changed) · CANCELLED
```

| Component | Where |
|---|---|
| Controller (stateless Databricks App, FastAPI) | `controller/app.py`, core in `controller/factory/` |
| Operational state (only state store) | Lakebase project `software-factory`, Postgres schema `factory` (`controller/factory/migrations/`) |
| Traceability/history | Lakehouse Sync → `supertelco_us_east_2_catalog.software_factory` + views in `schemas/uc/` |
| Reconciliation + dispatcher | Lakeflow Job `software-factory-reconcile` (every 15 min + on demand) — `jobs/reconcile.py` |
| Agents | Omnigent managed sessions (native Claude Code), role definitions in `agents/` |
| Guardrails | Policy sets `policies/{auto,supervised,propose-only}.yaml` → Omnigent CEL session policies (`compiler.py`); server-side `scope_check` of PR files; `CODEOWNERS` |
| Evidence gate | `controller/factory/gate.py` (deterministic, no LLM); `GET /api/work-orders/{id}/gate`; CI posts evidence via `scripts/post_evidence.py` |
| Requirements | Lakebase is the system of record (schema `schemas/requirement.schema.json`); `specs/factory/requirements.yaml` is an optional seed. The v1 requirements are archived in `docs/archive/factory-requirements-v1.yaml`. |

Risk tier → policy set: small → `auto` (merge gate only, auto-dispatch), medium → `supervised`
(spec + merge gates), large/legacy → `propose-only` (draft PR only).

## Improving the factory through the factory

1. **Requirements** → review and approve the seeded `REQ-FAC-*` drafts (Phase 1 ones first), or add a new one.
2. **Work items** → describe the change, link the approved requirements. Risk tier is classified.
3. **Create work order** → review the compiled spec, CEL policies and agent prompt → **Approve spec**.
4. **Dispatch** → the reconcile job starts a sandbox session; follow it in Omnigent (project *software-factory*).
5. The agent opens a PR on `wo/<WO-id>`. **Check** pulls PR, CI checks and scope check; CI posts per-requirement evidence.
6. Gate passes → **VERIFIED** → your review → **APPROVED** → merge on GitHub → **MERGED** →
   `databricks bundle deploy && databricks bundle run software_factory` → **Record release**.

## Develop

```bash
uv venv -p 3.11 .venv && uv pip install -p .venv -r requirements-dev.txt
.venv/bin/python -m pytest          # 108 tests: embedded Postgres (pgserver), CEL policies evaluated with cel-python
databricks bundle deploy && databricks bundle run software_factory
```

## Capabilities (all v1 requirements in `docs/archive/factory-requirements-v1.yaml` are implemented)

| Area | What you get |
|---|---|
| Projects (REQ-FAC-110/111) | Projects own requirements, work items and work orders; each has ≥1 Git repo. Header switcher scopes every page (remembered per user); requirement ids use the project key. Work orders target one or more repos: one sandbox clones all of them, one PR per repo, gate per repo. |
| Intake (010/011/012) | Manual intake; rule-based risk tier; GitHub issues labelled `factory` are polled by the reconcile job (signed webhook endpoint `/api/webhooks/github` for setups that can reach the app). |
| Guardrails (021/022) | CEL policies per work order + server-side `scope_check`; Omnigent `cost_budget` policy enforces the work-order budget in the session (091). |
| Review (050/051) | Codex reviewer session (different model family) per PR head commit, read-only policies, `VERDICT:` line recorded as an agent review; only a human approval moves a work order to APPROVED. |
| Evidence (040/041/042) | Deterministic gate; CI posts per-requirement evidence and the `factory/evidence-gate` commit status (make it a required check in branch protection). |
| Agents' requirements access (100) | Read-only MCP at `/mcp` (`get_work_order`, `get_requirement`) returning only pinned versions. |
| Metrics (101) | `/metrics`: merge rate, rework, escalations, spend, cost per requirement, approved requirements without evidence; UC view `factory_metrics`. |

## Known limits

- Sessions run as the dispatch identity (the reconcile job's run-as user), not per-role service principals.
- The app's on-behalf-of token has no Omnigent scope, so the app never calls Omnigent; the job does (ADR 0002).
- GitHub can't call the app directly (Apps require Databricks OAuth), so issue intake is polled; CI evidence needs a
  service principal (`FACTORY_CLIENT_ID/SECRET` secrets, `FACTORY_APP_URL` variable).
- The `/mcp` endpoint must be registered as a Unity Gateway MCP service before agents can use it.
- Multi-repo sessions use one Git credential (the first repo's) for all repos.
- CEL command rules are a deny-list (dangerous git/deploy commands, shell writes to guardrail paths); the PR
  `scope_check` and CODEOWNERS are the server-side backstop. Codex `apply_patch` paths are not path-checked (the
  builder runs on Claude; the reviewer denies `apply_patch` entirely).
- Approvals trust the Apps-proxy identity; an agent with a human's token could call the API as that human.
