# AGENTS.md — software-factory

You are working on the software factory's own code. Keep changes small and inside your work order.

## Layout
- `controller/app.py` — FastAPI Databricks App (UI + JSON API). Thin: no business rules here.
- `controller/factory/` — deterministic core. `service.py` is the only writer of control-plane state;
  `states.py` (state machine), `compiler.py` (work order + CEL policies), `gate.py` (evidence gate),
  `risk.py`, `requirements.py`, `omnigent.py`/`github.py` (clients), `migrations/NNN_*.sql`.
- `controller/web/` — Jinja templates + CSS. `jobs/reconcile.py` — Lakeflow Job entry point.
- Guardrails (human-owned, you cannot edit them): `AGENTS.md`, `.github/`, `CODEOWNERS`, `specs/`,
  `policies/`, `agents/`, `gateway/`, `schemas/`.

## Rules
- Never let an LLM decide a gate, a transition or a risk tier. Controller code stays deterministic.
- New state changes go through `Factory._transition` (state machine + optimistic lock + audit event).
- Never edit an applied migration; add `controller/factory/migrations/NNN_<name>.sql`. Use only
  Lakehouse-Sync-compatible column types (no arrays; use jsonb).
- Every test that proves a requirement gets `@pytest.mark.req("REQ-FAC-xxx")`.
- Do not weaken or delete tests. Do not touch guardrail files.

## Run
```bash
uv venv -p 3.11 .venv && uv pip install -p .venv -r requirements-dev.txt
.venv/bin/python -m pytest            # embedded Postgres via pgserver, fakes for Omnigent/GitHub
ruff check .
```
