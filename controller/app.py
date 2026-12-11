"""Factory controller — a stateless Databricks App (D4). All state lives in Lakebase.

Run locally:  FACTORY_PG_URL=postgresql://… uvicorn controller.app:app --reload
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ValidationError

from .factory.config import load_settings
from .factory.db import Database
from .factory.github import GitHubClient
from .factory.omnigent import OmnigentClient, session_url
from .factory.requirements import AcceptanceCriterion, RequirementIn, lint
from .factory.service import Actor, Factory, FactoryError
from .factory.states import MAIN_LINE, WO

logging.basicConfig(level=logging.INFO)
_log = logging.getLogger("factory")
_WEB = Path(__file__).parent / "web"

settings = load_settings()
templates = Jinja2Templates(directory=str(_WEB / "templates"))
_state: dict = {}


def factory() -> Factory:
    if "factory" not in _state:
        raise HTTPException(503, "factory not initialised")
    return _state["factory"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    f = Factory(settings, Database(settings), github=GitHubClient())
    try:
        _state["bootstrap"] = f.bootstrap()
        _log.info("bootstrap: %s", _state["bootstrap"])
    except Exception as exc:  # noqa: BLE001 — keep serving so /api/health shows the problem
        _log.exception("bootstrap failed")
        _state["bootstrap_error"] = str(exc)
    _state["factory"] = f
    if settings.omnigent_base and not settings.pg_url:
        _state["omnigent_probe_app"] = OmnigentClient(settings.omnigent_base, _sdk_token).probe()
        try:
            with f.db.tx() as conn:
                f._event(conn, "factory", "omnigent", "probe", "factory-controller",
                         payload={"identity": "app-service-principal", **_state["omnigent_probe_app"]})
        except Exception:  # noqa: BLE001
            _log.exception("could not record probe")
    yield
    f.db.close()


app = FastAPI(title="Software Factory", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(_WEB / "static")), name="static")


# ── identity & clients ───────────────────────────────────────────────────
def actor_of(request: Request) -> Actor:
    """Identity forwarded by the Databricks Apps proxy (REQ-FAC-090)."""
    ident = (request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-preferred-username")
             or request.headers.get("x-forwarded-user") or settings.local_user)
    return Actor(identity=ident, token=request.headers.get("x-forwarded-access-token"))


def _sdk_token() -> str:
    from databricks.sdk.core import Config

    return Config().authenticate()["Authorization"].split(" ", 1)[1]


def omnigent_for(actor: Actor | None) -> OmnigentClient | None:
    """Omnigent client for in-app calls. In 'job' mode the app never talks to Omnigent itself."""
    base = settings.omnigent_base
    if not base or settings.dispatch_auth == "job":
        return None
    if settings.dispatch_auth == "user" and actor is not None and actor.token:
        return OmnigentClient(base, lambda: actor.token)  # type: ignore[return-value]
    return OmnigentClient(base, _sdk_token)


def trigger_reconcile() -> str | None:
    """Start a run of the reconcile/dispatch Lakeflow Job (runs as the dispatch identity)."""
    job_id = os.getenv("FACTORY_RECONCILE_JOB_ID")
    if not job_id:
        return None
    from databricks.sdk import WorkspaceClient

    w = WorkspaceClient()
    run = w.jobs.run_now(job_id=int(job_id))
    return f"{w.config.host.rstrip('/')}/jobs/{job_id}/runs/{run.run_id}"


def _back(url: str, msg: str | None = None, error: str | None = None) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if error:
        url += f"{sep}error={quote(error[:600])}"
    elif msg:
        url += f"{sep}msg={quote(msg[:600])}"
    return RedirectResponse(url, status_code=303)


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.update(
        request=request, actor=actor_of(request), msg=request.query_params.get("msg"),
        error=request.query_params.get("error"), settings=settings, MAIN_LINE=[s.value for s in MAIN_LINE],
        session_url=lambda sid: session_url(settings.databricks_host, sid),
        bootstrap_error=_state.get("bootstrap_error"),
    )
    return templates.TemplateResponse(request, name, ctx)


@app.exception_handler(FactoryError)
async def _factory_error(request: Request, exc: FactoryError):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": str(exc)}, status_code=409)
    return _back(request.headers.get("referer") or "/", error=str(exc))


# ── pages ────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    f = factory()
    return render(request, "index.html", dash=f.dashboard(), work_orders=f.work_orders()[:15],
                  drafts=f.requirements(status="DRAFT"), events=f.events(limit=25))


@app.get("/requirements", response_class=HTMLResponse)
def requirements_page(request: Request, status: str | None = None):
    f = factory()
    return render(request, "requirements.html", reqs=f.requirements(status=status or None), status=status,
                  products=f.products())


@app.get("/requirements/new", response_class=HTMLResponse)
def requirement_new(request: Request):
    f = factory()
    with f.db.tx() as conn:
        next_id = f.next_requirement_id(conn)
    return render(request, "requirement_form.html", req=None, next_id=next_id, products=f.products())


def _req_from_form(form) -> tuple[RequirementIn, str]:
    lines = [ln.strip() for ln in (form.get("acceptance_criteria") or "").splitlines() if ln.strip()]
    acs = [AcceptanceCriterion(id=f"AC{i}", text=t) for i, t in enumerate(lines, 1)]
    split = lambda key: [ln.strip() for ln in (form.get(key) or "").splitlines() if ln.strip()]
    req = RequirementIn(
        id=form["id"].strip(), title=form["title"].strip(), area=form.get("area") or None,
        phase=int(form["phase"]) if form.get("phase") else None, risk_tier=form["risk_tier"],
        description=form.get("description") or None, acceptance_criteria=acs, non_goals=split("non_goals"),
        constraints=split("constraints"), required_verification=form.getlist("required_verification"),
        depends_on=[d.strip() for d in (form.get("depends_on") or "").split(",") if d.strip()],
        source=form.get("source") or "factory UI",
    )
    return req, form.get("product_id") or settings.self_product_id


@app.post("/requirements")
async def requirement_save(request: Request):
    form = await request.form()
    try:
        req, product = _req_from_form(form)
    except (ValidationError, KeyError, ValueError) as exc:
        return _back(request.headers.get("referer") or "/requirements/new", error=str(exc))
    rid, ver = factory().save_requirement(actor_of(request), req, product)
    return _back(f"/requirements/{rid}", msg=f"Saved {rid}@v{ver} as DRAFT")


@app.get("/requirements/import", response_class=HTMLResponse)
def requirement_import_page(request: Request):
    return render(request, "import.html", products=factory().products())


@app.post("/requirements/import")
def requirement_import(request: Request, yaml_text: str = Form(...), product_id: str = Form(...)):
    try:
        saved = factory().import_requirements(actor_of(request), yaml_text, product_id)
    except (ValidationError, ValueError) as exc:
        return _back("/requirements/import", error=str(exc))
    return _back("/requirements?status=DRAFT", msg="Imported as DRAFT: " + ", ".join(f"{i}@v{v}" for i, v in saved))


@app.get("/requirements/export.yaml", response_class=PlainTextResponse)
def requirement_export(product_id: str | None = None):
    return factory().export_requirements(product_id or settings.self_product_id)


@app.get("/requirements/{req_id}", response_class=HTMLResponse)
def requirement_page(request: Request, req_id: str):
    f = factory()
    trace = f.traceability(req_id)
    return render(request, "requirement.html", req=trace["versions"][0], trace=trace, products=f.products())


@app.post("/requirements/{req_id}/approve")
def requirement_approve(request: Request, req_id: str, version: int = Form(...), comment: str = Form("")):
    stale = factory().approve_requirement(actor_of(request), req_id, version, comment or None)
    extra = f"; marked STALE: {', '.join(stale)}" if stale else ""
    return _back(f"/requirements/{req_id}", msg=f"Approved {req_id}@v{version}{extra}")


@app.get("/work-items", response_class=HTMLResponse)
def work_items_page(request: Request):
    f = factory()
    return render(request, "work_items.html", items=f.work_items(), products=f.products(),
                  approved=[r for r in f.requirements() if r["approved_version"]])


@app.post("/work-items")
async def work_item_create(request: Request):
    form = await request.form()
    wi = factory().create_work_item(
        actor_of(request), form.get("product_id") or settings.self_product_id, form["title"].strip(),
        form.get("description") or "", labels=[x.strip() for x in (form.get("labels") or "").split(",") if x.strip()],
        req_ids=form.getlist("req_ids"), source="manual", source_ref=form.get("source_ref") or None)
    return _back(f"/work-items/{wi}", msg=f"Created {wi}")


@app.get("/work-items/{wi_id}", response_class=HTMLResponse)
def work_item_page(request: Request, wi_id: str):
    f = factory()
    wi = f.work_item(wi_id)
    wos = [w for w in f.work_orders() if w["work_item_id"] == wi_id]
    reqs = {r["id"]: r for r in f.requirements()}
    return render(request, "work_item.html", wi=wi, wos=wos, reqs=reqs, events=f.events("work_item", wi_id))


@app.post("/work-items/{wi_id}/work-order")
def work_order_create(request: Request, wi_id: str):
    wo = factory().create_work_order(actor_of(request), wi_id)
    return _back(f"/work-orders/{wo}", msg=f"Created {wo} (DRAFT). Review the compiled spec, then approve it.")


@app.post("/work-items/{wi_id}/risk")
def work_item_risk(request: Request, wi_id: str, tier: str = Form(...), reason: str = Form(...)):
    factory().override_risk(actor_of(request), wi_id, tier, reason)
    return _back(f"/work-items/{wi_id}", msg=f"Risk tier set to {tier}")


@app.get("/work-orders", response_class=HTMLResponse)
def work_orders_page(request: Request, status: str | None = None):
    return render(request, "work_orders.html", wos=factory().work_orders(status or None), status=status,
                  statuses=[s.value for s in WO])


@app.get("/work-orders/{wo_id}", response_class=HTMLResponse)
def work_order_page(request: Request, wo_id: str):
    return render(request, "work_order.html", d=factory().work_order_detail(wo_id))


@app.post("/work-orders/{wo_id}/{action}")
async def work_order_action(request: Request, wo_id: str, action: str):
    f, a = factory(), actor_of(request)
    form = await request.form()
    comment = (form.get("comment") or "").strip() or None
    msg = None
    if action == "approve-spec":
        f.approve_spec(a, wo_id, comment)
        msg = "Spec approved and compiled"
    elif action == "dispatch":
        if settings.dispatch_auth == "job":
            f.request_dispatch(a, wo_id)
            run = trigger_reconcile()
            msg = (f"Dispatch requested. The dispatcher job starts the Omnigent sandbox session in ~1 min: {run}"
                   if run else "Dispatch requested; the next scheduled reconcile run will start the session")
        else:
            d = f.dispatch(a, wo_id, omnigent_for(a))
            msg = f"Dispatched: Omnigent session {d['omnigent_session_id']}"
    elif action == "monitor":
        r = f.monitor(wo_id, omnigent_for(a), actor=a.identity)
        run = trigger_reconcile() if settings.dispatch_auth == "job" else None
        msg = f"Checked PR & gate: {r['status']} {'; '.join(r.get('notes') or [])}" + (
            f" · session status refresh via job: {run}" if run else "")
    elif action == "review":
        f.record_review(a, wo_id, form["verdict"], comment)
        msg = "Review recorded"
    elif action == "evidence":
        f.record_evidence(a, wo_id, [{
            "requirement_ref": form.get("requirement_ref") or None, "type": form["type"], "result": form["result"],
            "commit_sha": form.get("commit_sha") or None, "ci_run_url": form.get("ci_run_url") or None,
            "details": {"comment": comment} if comment else {},
        }])
        msg = "Evidence recorded"
    elif action == "merged":
        f.mark_merged(a, wo_id)
    elif action == "release":
        f.release(a, wo_id, comment)
        msg = "Released"
    elif action == "cancel":
        f.cancel(a, wo_id, comment or "cancelled in UI")
    elif action == "escalate":
        f.escalate(a, wo_id, comment or "escalated in UI")
    elif action == "redispatch":
        f.reset_for_redispatch(a, wo_id, comment or "re-dispatch requested")
        msg = "Back to COMPILED; dispatch again when ready"
    elif action == "recompile":
        f.recompile(a, wo_id)
        msg = "Recompiled against the latest approved requirement versions (DRAFT)"
    else:
        raise HTTPException(404, f"unknown action {action}")
    return _back(f"/work-orders/{wo_id}", msg=msg or f"{action}: done")


@app.post("/reconcile")
def reconcile_now(request: Request):
    a = actor_of(request)
    if settings.dispatch_auth == "job":
        run = trigger_reconcile()
        return _back("/", msg=f"Reconcile job started: {run}" if run else "FACTORY_RECONCILE_JOB_ID not configured")
    r = factory().reconcile(omnigent_for(a), a)
    return _back("/", msg=f"Reconciled: {len(r['monitored'])} monitored, {len(r['dispatched'])} dispatched, "
                          f"{len(r['errors'])} errors {r['errors'][:2] if r['errors'] else ''}")


@app.get("/events", response_class=HTMLResponse)
def events_page(request: Request):
    return render(request, "events.html", events=factory().events(limit=300))


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    return render(request, "settings.html", products=factory().products(), bootstrap=_state.get("bootstrap"))


@app.post("/products")
def product_save(request: Request, id: str = Form(...), name: str = Form(...), repo_url: str = Form(...),
                 default_branch: str = Form("main"), git_credential_id: str = Form("")):
    factory().upsert_product(actor_of(request), id.strip(), name.strip(), repo_url.strip(), default_branch.strip(),
                             int(git_credential_id) if git_credential_id.strip() else None)
    return _back("/settings", msg=f"Saved product {id}")


# ── JSON API (CI, GitHub checks, agents: read-only except evidence) ──────
class EvidenceItem(BaseModel):
    requirement_ref: str | None = None
    type: str
    result: str
    commit_sha: str | None = None
    ci_run_url: str | None = None
    artifact_path: str | None = None
    details: dict | None = None


class EvidenceBatch(BaseModel):
    items: list[EvidenceItem]


@app.get("/api/health")
def health():
    return {"ok": "bootstrap_error" not in _state, "bootstrap": _state.get("bootstrap"),
            "omnigent_probe_app": _state.get("omnigent_probe_app"),
            "error": _state.get("bootstrap_error"), "omnigent": settings.omnigent_base,
            "dispatch_auth": settings.dispatch_auth}


@app.get("/api/whoami")
def whoami(request: Request):
    a = actor_of(request)
    return {"identity": a.identity, "has_user_token": bool(a.token), "is_agent": factory().is_agent(a.identity)}


@app.get("/api/requirements")
def api_requirements(status: str | None = None):
    return factory().requirements(status=status)


@app.get("/api/requirements/{req_id}")
def api_requirement(req_id: str):
    return factory().traceability(req_id)


@app.get("/api/work-orders/{wo_id}")
def api_work_order(wo_id: str):
    d = factory().work_order_detail(wo_id)
    return {"work_order": d["work_order"], "requirements": d["requirements"], "gate": d["gate"]}


@app.get("/api/work-orders/{wo_id}/gate")
def api_gate(wo_id: str):
    """Evidence gate for GitHub's required check (REQ-FAC-041/042)."""
    return factory().gate(wo_id).as_dict()


@app.post("/api/work-orders/{wo_id}/evidence")
def api_evidence(request: Request, wo_id: str, batch: EvidenceBatch):
    return factory().record_evidence(actor_of(request), wo_id, [i.model_dump() for i in batch.items])


@app.post("/api/work-orders/{wo_id}/monitor")
def api_monitor(request: Request, wo_id: str):
    a = actor_of(request)
    return factory().monitor(wo_id, omnigent_for(a), actor=a.identity)


@app.post("/api/reconcile")
def api_reconcile(request: Request):
    a = actor_of(request)
    return factory().reconcile(omnigent_for(a), a)


@app.post("/api/lint")
def api_lint(req: RequirementIn):
    return {"warnings": lint(req)}


if os.getenv("FACTORY_DEBUG_ROUTES") == "1":  # pragma: no cover
    @app.get("/api/debug/headers")
    def debug_headers(request: Request):
        return {k: (v if "token" not in k else f"<{len(v)} chars>") for k, v in request.headers.items()}
