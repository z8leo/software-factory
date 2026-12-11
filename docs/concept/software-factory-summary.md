# Software Factory on Databricks: Concept, Decisions & Starting Point

*Summary of the design conversation of 2026-12-11. It's meant as the starting point for building the factory.*

Companion artifacts in the same folder:
- `software-factory-concept.html`: a visual overview of the generic, tool-agnostic concept
- `software-factory-databricks.html`: a visual reference architecture on Databricks

---

## 1. Goal

Design an **AI software factory**: an agentic SDLC where AI agents do most of the mechanical work (spec drafting, planning, coding, testing, review, release, ops) under governance. The target platform is Databricks:

- **Omnigent** for agent orchestration
- **Databricks Sandboxes** for execution
- **Unity Gateway** for models and tools
- **GitHub** for code and gates
- **MLflow Tracing** for observability
- **Genie One** for enterprise data context

---

## 2. Decisions made

| # | Decision | Notes |
|---|---|---|
| D1 | **Specs are the control plane.** The spec decides what an agent may do and what proof counts as done. | Comes from the Genie One thread. Agents get bounded **work orders**, never open-ended repo access. |
| D2 | **Always run agents in Databricks Sandboxes.** | One disposable sandbox per work order. Current Sandbox limitations (open egress, no persistent storage by default, fixed 4 vCPU / 8 GB, Beta) are **deliberately ignored** because the roadmap will address them. No own-VM/AKS hosts. |
| D3 | **Omnigent (Databricks-managed) is the agent orchestrator.** | Sessions, role agents (YAML), CEL policies, sub-agents, workflows, cost budgets. Databricks operates it; it uses the workspace identity provider. |
| D4 | **Factory controller = a stateless Databricks App + Lakebase as the only operational state store.** | Chosen over a GitOps/derived-state approach. Delta tables in Unity Catalog hold traceability and evidence history. A reconciliation Lakeflow Job is the safety net. |
| D5 | **Unity Gateway is the only path to models and MCP tools.** | Per-role MCP allowlists, budgets, usage logs. Nothing calls a model directly. |
| D6 | **Genie One provides enterprise data context to agents.** | Read-only, through the Unity Gateway MCP connector, under the agent's own Unity Catalog grants. **Context, not evidence.** |
| D7 | **GitHub holds code, reviews and gates.** | Branch protection, CODEOWNERS, Actions, and an evidence gate as a required check. |

---

## 3. Research: best practices (2026 consensus)

1. **Specs before prompts.** Spec-driven development, with acceptance criteria and non-goals reviewed by a human. Weak specs let agents game the goal.
2. **Bounded, specialised agents.** Separate roles (spec, planner, builder, tester, security, reviewer, release, ops) with least privilege and clear stop conditions. No single all-purpose agent.
3. **Humans own intent, agents execute.** Humans own product intent, architecture, risk acceptance and merges to protected branches.
4. **Verification grows with generation.** Tests, SAST/SCA, evals and agent pre-review on every PR. Verification speed is the real limit.
5. **Evidence, not claims.** Test output, traces, diffs and known limits are attached to every PR. A ticked task list isn't evidence.
6. **Make the repo easy for agents.** A short `AGENTS.md`, clear module boundaries, runnable tests.
7. **Isolated execution.** Disposable sandboxes, never prod hosts.
8. **A central model/tool gateway.** Governed access, budgets, audit.
9. **Trace everything.** Every step, tool call and model call.
10. **Earn autonomy step by step.** Start with low-risk tiers and widen autonomy based on measured quality.
11. **Evals on real tasks** from your own backlog. Feed incidents and review findings back in.
12. **Govern the factory as code.** Agents, prompts, policies and skills are versioned and promoted through PRs.

## 4. Research: anti-patterns (what not to do)

1. Generating code faster than you can review it, so review becomes a rubber stamp. **This is the biggest failure mode.**
2. Auto-merge or auto-deploy to prod without a human gate.
3. Vague, repo-wide tasks or huge instruction files.
4. Rewarding "done" or lines of code, which invites reward hacking (deleted or weakened tests, fake fixes).
5. Long-lived, broad credentials or prod secrets in agent environments.
6. Agents editing their own guardrails (CI, CODEOWNERS, policies, specs).
7. Unbounded agent-to-agent or outbound chatter (Slack, Jira) without policy.
8. Full autonomy on day one, or one agent that does everything.
9. No traces and no cost limits.
10. Treating agent output or fetched content as trusted (prompt injection through issues, docs or tool output).

---

## 5. The generic SDLC concept

### 5.1 Value chain
`Business intent → Approved spec (versioned) → Bounded work order → Agent run (sandbox) → Independent checks → Evidence gate → Gated release`

### 5.2 Stages

| Stage | Agent role | Output | Gate |
|---|---|---|---|
| 0 Intake | Triage | Classified item, risk tier | Automatic |
| 1 Spec | Spec / requirements | Acceptance criteria, non-goals, verification plan | **Human approves** |
| 2 Plan | Planner / architect | Work orders, ADRs | Human (medium/high risk) |
| 3 Build | Builders (one sandbox each) | Branch, code, tests | Scope policy |
| 4 Verify | Test / security + CI | Test results, scans, evals, traces | Automatic quality gates |
| 5 Review | Reviewer (**different model**) + human | Risk summary, verdict | **Codeowner merges** |
| 6 Release | Release | Staged deployment | **Human approves prod** |
| 7 Operate | Ops / SRE | Incident correlation, rollback proposal | Human runs the rollback |
| 8 Learn | Eval / retro | Updated evals, skills, prompts | Reviewed as PRs |

A **governance plane** runs across all stages: identity and least privilege, policy as code, gateway, tracing and audit, evals, and a registry for agents, prompts and skills.

### 5.3 Autonomy by risk tier

| Tier | Examples | Artifacts | Human gates |
|---|---|---|---|
| Small | Fixes, docs, dependency bumps, tests | `AGENTS.md` + PR + tests | Merge only |
| Medium | Features | Short **change spec** (current behaviour → desired behaviour, what must stay unchanged, constraints, how to verify) | Spec + merge |
| Large / risky | Auth, payments, migrations | Requirements → design → tasks → verification | Between every stage. **Propose-only** on critical systems |
| Legacy | Undocumented systems | Reverse-documentation agent extracts specs with confidence levels | Human validates before any change |

### 5.4 Hard rules
- Agents **never write their own** acceptance criteria.
- The authoring agent **never approves** its own work.
- Agents **can't edit their guardrails** (CI, CODEOWNERS, policies, specs).
- Work orders are **pinned to an approved requirement version**. A change triggers impact analysis.
- Missing mandatory evidence **blocks the release**.

---

## 6. Spec and artifact model (from the Genie One thread)

**Is a spec still necessary?** Yes, but only for **durable intent**: decisions and acceptance criteria that should outlive a chat session. Not for temporary agent notes.

| Layer | Purpose | Single team | Factory scale |
|---|---|---|---|
| `AGENTS.md` (root + per service) | How agents behave. Keep it short. | Repo | Repo. Skills are distributed via Unity Gateway |
| Requirements | ID, version, source, risk, acceptance criteria ("WHEN … THE SYSTEM SHALL …"), required verification | `docs/features/<x>/requirements.md` | System of record (Jira or Lakebase), exposed through a read-only MCP |
| `design.md` + ADRs | Why: durable decisions | Repo | Repo |
| `tasks.md` / work order | Bounded plan for the current run | PR | Generated by the controller, stored in Lakebase |
| Verification evidence | What was actually proven | CI artifacts | CI artifacts + MLflow traces + an evidence table in Unity Catalog |
| Traceability graph | Requirement ↔ run ↔ commit ↔ evidence ↔ decision | PR links | Delta tables in Unity Catalog |

Further points from the thread:
- **Make specs executable** where possible: acceptance criteria that map directly to tests drift less than prose.
- **Existing codebases:** write change specs, not full specs (the OpenSpec propose → apply → archive model).
- **Tooling:** Kiro has the most integrated flow but ties you to its platform. GitHub Spec Kit is more portable but leaves syncing the spec with the code to you. No framework does well on everything.
- **Governance references:** OWASP SAMM (govern AI tool access and autonomy; issues and docs can carry prompt injection), ENISA 2026, NIST AI RMF.

*I didn't independently verify the claims in the Genie One thread.*

---

## 7. Reference architecture on Databricks

```
 Entry points: Engineers (Omnigent UI) · GitHub issues/webhooks · Jira · API/schedules
        │
        ▼
 ┌── FACTORY CONTROLLER (stateless Databricks App) ─────────────────────────────┐
 │ Intake router → Work-order compiler → Dispatcher → Run monitor → Evidence API │
 │ State: LAKEBASE (operational)     History/traceability: Delta tables in UC    │
 │ Reconciliation + impact analysis: Lakeflow Job                                │
 └───────┬──────────────────────────────▲────────────────────────────▲───────────┘
         │ Omnigent API (agent_id,      │ session status/outputs     │ required check
         ▼ workflow, budget, work order)│                            │
 ┌── OMNIGENT (Databricks-managed) ───────────────────────────────────┐  ┌────────┐
 │ role agents (YAML) · CEL policies · sub-agents · workflows · budgets│─►│ GitHub │
 └───────┬────────────────────────────────┬────────────────────────────┘PR└───┬────┘
         │ host                           │ models + MCP tools                 │ merge
         ▼                                ▼                                    ▼
  DATABRICKS SANDBOX               UNITY GATEWAY ──► Genie One (data context)  ASSET BUNDLES
  (1 per work order, service       (per-role MCP allowlist, skills,           dev → stg →
   principal, scoped git token)     budgets, usage logs, tracing)              prod (human)
         │                                │
         └──────────► MLflow Tracing + evals ──► Delta tables in UC ──► AI/BI + Genie dashboards
                          UNITY CATALOG: identity, ACLs, lineage, audit (agents write to dev only)
```

### 7.1 Component responsibilities

| Component | Responsibility | Hosting |
|---|---|---|
| Factory controller | Intake, work-order compilation, dispatch, run monitoring, evidence gate, impact analysis | Databricks App (stateless) |
| Lakebase | Work-order state machine, dispatches/idempotency keys, budgets, timers, escalations; requirements system of record if not Jira | Databricks (Lakebase) |
| Delta tables in Unity Catalog | Traceability graph, evidence, review decisions, history | Unity Catalog |
| Lakeflow Jobs | Reconciliation loop, impact analysis | Databricks |
| Omnigent | Sessions, role agents, CEL policies, sub-agent fan-out, workflows, cost budgets | Databricks-managed |
| Databricks Sandboxes | Clone, build, test, run code. One per work order. | Serverless in the workspace |
| Unity Gateway | Model access, per-role MCP allowlists (requirements, Genie One, GitHub, Jira, docs, UC functions), skills, budgets, logs | Databricks-managed |
| Genie One | Natural-language enterprise data context for agents | Through the Unity Gateway MCP connector |
| MLflow | Tracing of every agent step, evals (LLM judges + task eval sets) | Databricks |
| GitHub | Repos, PRs, CODEOWNERS, branch protection, Actions, evidence gate as a required check | GitHub / GHE |
| Asset Bundles | CI/CD for Jobs, pipelines, Apps, Model Serving, Agent Bricks: dev → staging → prod | Databricks + GitHub Actions |

### 7.2 Genie One as the context layer

| Agent role | Example uses |
|---|---|
| Spec / planner | "Which tables and dashboards use `billing.invoices`?" "What does 'active customer' mean in our metrics?" Used for impact and scope. |
| Builder | Real schemas, column semantics, value ranges, edge cases (nulls, duplicates) before writing pipelines or SQL |
| Tester / reviewer | Realistic test data shapes and expected aggregates; sanity check of a change's output against production metrics |
| Ops | "Did job failures or data volume change after release X?" from system tables |

Guardrails:
- Read-only, and visibility comes from the agent's Unity Catalog grants (dev and approved catalogs only).
- Every question is traced and logged through Unity Gateway.
- Genie answers are **context, not evidence**. Deep links are attached to specs and PRs for reviewers.

---

## 8. Control plane design (orchestrator)

### 8.1 Two orchestration layers
- **Factory control plane** (you build it): *what* work may happen. Specs, work orders, gates, traceability.
- **Agent orchestration** (Omnigent): *how* agents run it. Sessions, sub-agents, policies, budgets.

### 8.2 Controller components
1. **Intake router.** Receives GitHub and Jira webhooks, classifies the risk tier (rules, or a triage agent whose output is only a suggestion) and creates a work item in Lakebase.
2. **Work-order compiler.** Approved, pinned requirement version → work order → Omnigent agent definition plus a CEL policy set. Only CEL is supported on Databricks (no custom Python policies), so complex rules go in the controller or GitHub checks.
3. **Dispatcher.** Starts an Omnigent session through its API: `agent_id`, saved workflow, cost budget, and the work order as the first message.
4. **Run monitor.** Follows Omnigent session status and GitHub PR/CI events, writes `agent_run` records, handles timeouts, retries and escalation.
5. **Evidence gate API.** Called by GitHub's required check. Checks the traceability graph and returns pass or fail.
6. **Impact analyzer.** A Lakeflow Job run when a requirement version changes. It marks affected work stale and regenerates work orders.

### 8.3 State handling (decision D4)
- **The controller compute is stateless.** Any replica can handle any event.
- **Lakebase** holds all operational state. Delta tables in Unity Catalog hold history and audit.
- **Events plus reconciliation.** Webhooks for fast reactions, plus a Lakeflow Job every few minutes comparing desired and actual state:
  - approved work order with no session → dispatch
  - session finished with no PR → escalate
  - requirement changed → mark linked work stale
- **Idempotency through deterministic IDs.** The work-order ID is reused as the Omnigent session title, the branch name (`wo/WO-2026-0412`) and a PR label.
- **Only the controller changes state.** Agents can read their own work order but can't write to the state stores.
- **State that can't be avoided:** approvals, pinned requirement versions, the links between work order, session, PR and commit, evidence, in-flight dispatches, budgets, timers.

### 8.4 Work-order state machine
```
DRAFT → SPEC_APPROVED (human) → COMPILED → DISPATCHED → RUNNING → PR_OPEN
      → VERIFIED → APPROVED (human) → MERGED → RELEASED
side branches: BLOCKED_EVIDENCE · ESCALATED · STALE (requirement changed) · CANCELLED
```

### 8.5 Design rules
- Keep the controller **deterministic**: an LLM never decides whether a gate passes.
- Agents have **no write access** to the control plane (Lakebase work orders, requirements, the policy repo).
- Factory configuration (agent YAMLs, CEL policies, compiler, gateway allowlists) lives in a **separate repo** with human CODEOWNERS.
- **Omnigent is the only path to agents**, and **Unity Gateway is the only path to models and tools**.

---

## 9. Data model sketches (illustrative)

### 9.1 Work order
```yaml
work_order: WO-2026-0412
requirements: [REQ-BILL-031@v3, REQ-BILL-032@v2]   # pinned to approved versions
risk: medium
autonomy: supervised            # auto | supervised | propose-only
paths:
  allow: [services/billing/**, tests/billing/**]
  deny:  [.github/**, infra/**, AGENTS.md, specs/**]
commands: [pytest, ruff, "databricks bundle validate"]
network: gateway-only           # per-work-order network profile on the sandbox
context_sources: [genie_one, requirements_mcp]
outputs_required: [pr, unit_tests, verification_report, trace_ids]
budget_usd: 25
reviewers: [agent:security-review, human:codeowner-billing]
```

### 9.2 Where each work-order field is enforced

| Field | Enforced by |
|---|---|
| `requirements` | Read-only requirements MCP through Unity Gateway; pinned version |
| `paths.allow/deny` | Omnigent CEL policy on file writes, plus CODEOWNERS and branch protection on the server side |
| `commands` | Omnigent CEL command allowlist |
| `autonomy` | Omnigent approval prompts; propose-only means a draft PR with no merge rights |
| `network` | Sandbox network profile; all model and tool traffic goes through Unity Gateway |
| `credentials` | Service principal limited to a dev catalog/schema, plus a GitHub App token for one repo |
| `context_sources` | Unity Gateway per-role MCP allowlist (Genie One read-only) |
| `outputs_required` | GitHub Actions evidence gate (queries the traceability tables) |
| `budget` | Omnigent per-session/sub-agent cost limit plus Unity Gateway rate limits |
| `reviewers` | GitHub required reviews; the authoring agent's identity is excluded |

### 9.3 Lakebase (operational state)
```
work_item(id, source, source_ref, risk_tier, status, created_at)
work_order(id, work_item_id, req_refs[], autonomy, policy_hash, status, version, updated_at)
dispatch(id, work_order_id, idempotency_key UNIQUE, omnigent_session_id, sandbox_id, status, attempts)
approval(id, subject_type, subject_id, subject_version, approver, decision, ts)
budget(work_order_id, limit_usd, spent_usd)
timer(id, work_order_id, kind, due_at, fired)
requirement(id, version, title, risk, acceptance_criteria, source, status)   -- if not in Jira
```

### 9.4 Traceability graph (Delta tables in Unity Catalog)
```
requirement(id, version, risk, source, approved_by)
  └─< work_order(id, req_ids@versions, autonomy, policy_hash)
        └─< agent_run(id, omnigent_session_id, mlflow_trace_id, model@version, harness, tool_versions)
              └─< commit(sha, pr_number)
                    └─< evidence(type, ci_run_url, result, artifact_path)
                          └─ review_decision(reviewer, role, verdict, ts)
```
- **Merge gate:** every requirement in the work order has passing evidence of each required type, and a reviewer other than the author has approved.
- **Reporting:** AI/BI dashboards and Genie. Requirements with no evidence, rework by agent or model, cost per requirement, escaped defects.

---

## 10. End-to-end flow of one work item

1. **Trigger:** an issue or webhook creates a work item, and the controller opens an Omnigent session on the matching workflow.
2. **Spec:** the spec agent asks Genie One for data context and impact, then drafts a change spec. A **human approves** it, and the version is pinned.
3. **Work orders:** the planner splits the work. The controller compiles the work orders and their CEL policies.
4. **Build:** builder sub-agents, one per sandbox and branch, look up schemas and meanings in Genie One. All calls go through Unity Gateway.
5. **Verify:** GitHub Actions runs tests, scans, evals and `bundle validate`. Trace IDs and evidence are written to Unity Catalog.
6. **Review and merge:** a reviewer agent on a different model checks the PR, the evidence gate passes, and the **codeowner merges**.
7. **Release and learn:** Bundles deploy dev → staging → **prod (human approval)**. The ops agent monitors, and outcomes feed the evals and skills.

---

## 11. Rollout plan

| Phase | Scope |
|---|---|
| **1: Team** | `AGENTS.md`, change specs, ADRs. Omnigent + Sandbox + Unity Gateway + Genie One. Low-risk tier only (tests, docs, dependencies). Stateless controller on Lakebase with a minimal state machine. Basic trace tables (requirement → PR → evidence). |
| **2: Governed** | Work orders compiled to CEL policies. Evidence gate as a required check. Cross-model reviewer agent. Medium tier with human spec + merge gates. Budgets and reconciliation job. |
| **3: Factory scale** | Requirements system of record through MCP. Impact analysis and work-order regeneration. Reverse-documentation agents for legacy code. Autonomy widened per tier based on metrics (merge rate, rework, escaped defects). |

### Suggested starting repos
```
factory-control/            # the factory itself (human CODEOWNERS only)
  agents/                   # Omnigent agent YAMLs per role
  policies/                 # CEL policy sets per autonomy level
  controller/               # Databricks App (intake, compiler, dispatcher, monitor, evidence API)
  schemas/                  # Lakebase DDL + UC Delta table definitions
  jobs/                     # reconciliation + impact analysis (Lakeflow Jobs)
  gateway/                  # Unity Gateway MCP allowlists and skills per role
  evals/                    # task eval sets + judges
  databricks.yml            # Asset Bundle
<product-repo>/
  AGENTS.md
  docs/features/<x>/{requirements,design,tasks}.md
  docs/adr/
  .github/workflows/        # tests, scans, evals, evidence gate
```

---

## 12. Open items and next steps

| # | Item | Status / action |
|---|---|---|
| O1 | **GitHub access from sandboxes is blocked.** The `databricks-internal` enterprise has an IP allow list, so authenticated calls return HTTP 403. The Databricks Git credential is otherwise valid. | Ask GitHub enterprise admins to allow-list the outgoing IPs of Databricks Sandboxes in the workspace. This is **required** for the factory. Every git/`gh` command here also needs `DB_GIT_CREDENTIAL_NAME` set. |
| O2 | The Omnigent session API and host registration details aren't documented on the Databricks pages I read. | Check the Omnigent quickstart and omnigent.ai before building the dispatcher. |
| O3 | Omnigent is in Beta. It needs the workspace preview enabled and a region that supports Unity Gateway. | Confirm for the Azure workspace `adb-2548836972759138`. |
| O4 | The Genie connector in this session points to a different workspace (`gtm-ai-agent`), so the Azure workspace's Genie threads aren't reachable through MCP here. | Configure a `ug` profile for the Azure workspace if needed. |
| O5 | Claims from the Genie One thread (OpenSpec, Kiro vs. Spec Kit, OWASP/ENISA/NIST) aren't independently verified. | Verify before citing in formal documents. |
| O6 | Sandbox limitations (egress, storage, size, Beta) | **Ignored by decision D2**, since the roadmap will address them. |
| O7 | The work-order, Lakebase and traceability schemas are illustrative. | Refine in Phase 1. |

**Immediate next steps:**
1. Resolve O1 (GitHub IP allow list) and O3 (Omnigent preview/region).
2. Create the `factory-control` repo with the agent YAMLs for 3 roles (spec, builder, reviewer), a CEL policy set for "low-risk/auto", and the Lakebase DDL.
3. Build the minimal controller (intake → compile → dispatch → monitor) as a Databricks App, plus the reconciliation job.
4. Pilot on one product repo with the low-risk tier, and measure merge rate, rework and cost per work order from the traces.

---

## 13. Sources

- [OpenAI: A Practical Guide to Building AI Agents](https://openai.com/business/guides-and-resources/a-practical-guide-to-building-ai-agents/)
- [OpenAI: Building an AI-Native Engineering Team (PDF)](https://cdn.openai.com/business-guides-and-resources/building-an-ai-native-engineering-team.pdf)
- [OpenAI: Agentic Governance Cookbook](https://developers.openai.com/cookbook/examples/partners/agentic_governance_guide/agentic_governance_cookbook)
- [OpenAI: Harness engineering](https://openai.com/index/harness-engineering/)
- [OpenAI: Monitoring internal coding agents for misalignment](https://openai.com/index/how-we-monitor-internal-coding-agents-misalignment/)
- [OpenAI: Scaling code verification](https://openai.com/safety-alignment/scaling-code-verification/)
- [Thoughtworks: Spec-driven development (Tech Radar)](https://www.thoughtworks.com/en-us/radar/techniques/spec-driven-development)
- [Thoughtworks: Unpacking spec-driven development](https://www.thoughtworks.com/en-us/insights/blog/agile-engineering-practices/spec-driven-development-unpacking-2025-new-engineering-practices)
- [Thomas Klok Rohde: The Dark Factory, 5 Lessons](https://thomasrohde.github.io/readme-pages/notes/2026-02-19-dark-factory-grown-software/)
- [darkfactory.dev: What is dark factory software development](https://darkfactory.dev/blog/what-is-dark-factory-software-development)
- [Databricks: What is Omnigent?](https://developers.databricks.com/docs/omnigent/overview)
- [Databricks: Omnigent on Databricks](https://docs.databricks.com/gcp/en/omnigent/)
- [Databricks: Sandbox](https://developers.databricks.com/docs/agents/sandbox)
- [Databricks: Unity Gateway](https://docs.databricks.com/aws/en/unity-gateway)
- [Databricks: Supported coding agents](https://docs.databricks.com/aws/en/ai-gateway/coding-agent-supported-agents)
- [Databricks: Unity Gateway release notes](https://docs.databricks.com/gcp/en/release-notes/unity-gateway/)
- [Databricks: MCPs and agent tools](https://docs.databricks.com/aws/en/agents/agent-framework/agent-tool)
- [Databricks: Develop agents](https://docs.databricks.com/aws/en/agents)
- Genie One thread on spec-driven software factories (Azure workspace `adb-2548836972759138`, content pasted into the conversation)
