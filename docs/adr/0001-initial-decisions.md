# ADR 0001 — Initial architecture of the software factory

Status: accepted (from the design conversation of 2026-12-11, `docs/concept/software-factory-summary.md`)

| # | Decision |
|---|---|
| D1 | Specs are the control plane: agents get bounded work orders pinned to approved requirement versions. |
| D2 | Agents always run in Databricks Sandboxes: one Omnigent managed (`host_type: managed`) session per work order. |
| D3 | Omnigent (Databricks-managed) orchestrates agents; the controller talks to `/api/2.0/omnigent/v1`. |
| D4 | Controller = stateless Databricks App + Lakebase as the only operational state store; history streams to UC Delta via Lakehouse Sync; a reconciliation Lakeflow Job is the safety net. |
| D5 | Unity Gateway is the only path to models and MCP tools. |
| D6 | Genie One gives agents read-only data context — context, not evidence. |
| D7 | GitHub holds code, reviews and gates; the evidence gate is exposed for a required check. |

# ADR 0002 — Dispatch identity

Status: accepted (2026-12-11)

Context: The app's user-authorization (OBO) token cannot carry an Omnigent scope today, and sessions
created by the app's service principal would be invisible to the engineer and lack a Git credential.

Decision: The app never creates sessions itself (`FACTORY_DISPATCH_AUTH=job`). A human click records a
`dispatch` row with status `REQUESTED`; the app then triggers the reconcile Lakeflow Job (CAN_MANAGE_RUN
only), which runs as the dispatch identity and creates the Omnigent session. Phase 2 replaces the
run-as user with per-role service principals that own their own Git credentials.

Consequences: dispatch latency ≈ one serverless job start (~1 min); the dispatch identity is explicit
and auditable (dispatch.created_by = requester, agent_run.run_as = session).

# ADR 0003 — Guardrail enforcement in depth

Omnigent CEL session policies (compiled per work order) deny writes to guardrail/denied paths, merges,
force pushes, pushes to the default branch and production deploys. Because shell commands can bypass
path checks, the controller additionally runs a server-side `scope_check` on the PR's changed files,
which is a required output of every work order, and CODEOWNERS covers the guardrail paths.
