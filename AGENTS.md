# AGENTS.md — software-factory

The factory app orchestrates an SDLC board and keeps only state; specs live in `specs/`, code here.

## Layout
- `controller/app.py` — FastAPI Databricks App: board, chat relay, sign-off, settings, in-app scheduler.
- `controller/factory/service.py` — the orchestrator (stages, agent sessions, review gate, release tracking).
- `controller/factory/{stages,policies,omnigent,github,db}.py`, `migrations/NNN_*.sql` (state schema only).
- `controller/web/` — templates + CSS. `specs/<change-id>/requirements.md` — one spec per change.
- Guardrails (human-owned, agents cannot edit): `AGENTS.md`, `CODEOWNERS`, `.github/`, `policies/`, `agents/`.

## Rules
- The app never stores project content (specs, requirements, chat); keep it that way.
- No LLM decides a stage change or a gate; `Factory._transition` is the only place stages change.
- Never edit an applied migration; add `controller/factory/migrations/NNN_<name>.sql`.
- Do not weaken or delete tests.

## Run
```bash
uv venv -p 3.11 .venv && uv pip install -p .venv -r requirements-dev.txt
.venv/bin/python -m pytest      # embedded Postgres (pgserver), fake Omnigent/GitHub, CEL policies via cel-python
ruff check .
```
