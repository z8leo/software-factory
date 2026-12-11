# ADR 0001 — Architecture of the software factory

Status: accepted, revised 2026-12-11 (simplification). Concept: `docs/concept/software-factory-summary.md`.

| # | Decision |
|---|---|
| D1 | Specs are the control plane — and they live in the code (`specs/<change>/requirements.md`). A human signs off a spec at a commit; the build agent works against exactly that commit. |
| D2 | Agents always run in Databricks Sandboxes: one Omnigent managed session per change and role. |
| D3 | Omnigent (Databricks-managed) runs the agents; the app calls its API as its own service principal, which is the agents' identity (it can never sign off). |
| D4 | The controller is a Databricks App with Lakebase as the only state store, holding orchestration state only — never project content. Its scheduler runs inside the app (no Lakeflow jobs); a Postgres advisory lock keeps one active orchestrator. |
| D5 | Unity Gateway is the only path to models and tools. |
| D6 | Genie One provides data context to agents (context, not evidence). |
| D7 | GitHub holds code, reviews and gates; a human merges; release runs in CI on the default branch. |

# ADR 0002 — One card per change, two agents

The earlier model (work items, work orders, requirement registry, evidence API, reviewer and planner agents,
reconcile job) was replaced by: **one change** moving through Intent → Requirements → Sign-off → Build →
Review → Release → Done. A **requirements agent** converses with the human (chat in the app now; Jira and other
channels later) and writes the spec; a **build agent** plans and implements it. Only policies
(`policies/guardrails.yaml`) differ per role. The review gate is deterministic: spec unchanged since sign-off,
PR files within the build agent's scope, CI green — posted as commit status `factory/gate`.

# ADR 0003 — Guardrails in depth

Omnigent CEL session policies deny writes to protected paths (requirements agent: everything except its own
spec dir; build agent: guardrails and `specs/`), merges, force pushes, pushes to default branches, deploys and
shell writes into protected paths; a cost-budget policy caps each session. Server side, the gate re-checks the
PR's files and the spec blob, and CODEOWNERS covers the guardrail paths.
