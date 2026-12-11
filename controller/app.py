"""Software factory — a Databricks App that orchestrates the SDLC board and keeps only state.

Local run:  FACTORY_PG_URL=postgresql://… uvicorn controller.app:app --reload
"""

from __future__ import annotations

import base64
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .factory.config import REPO_ROOT, load_settings
from .factory.db import Database
from .factory.github import GitHubClient
from .factory.omnigent import OmnigentClient, session_url
from .factory.service import Actor, Factory, FactoryError
from .factory.stages import BOARD, CHAT_ROLE, LABELS, Stage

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


def _sdk_token() -> str:
    from databricks.sdk.core import Config

    return Config().authenticate()["Authorization"].split(" ", 1)[1]


def _github_setup() -> tuple[str | None, int | None, str]:
    """Read the factory's GitHub token (secret) and make sure the app's service principal — the agents'
    identity — has a Databricks Git credential with it, so sandbox sessions can push branches."""
    from databricks.sdk import WorkspaceClient

    w = WorkspaceClient()
    try:
        raw = w.secrets.get_secret(settings.github_secret_scope, settings.github_secret_key).value
        token = base64.b64decode(raw).decode().strip()
    except Exception as exc:  # noqa: BLE001
        return None, None, f"no GitHub token in secret {settings.github_secret_scope}/{settings.github_secret_key}: {exc}"
    try:
        cred = next((c for c in w.git_credentials.list() if (c.git_provider or "").lower() == "github"), None)
        if cred is None:
            created = w.git_credentials.create("gitHub", git_username="software-factory", personal_access_token=token,
                                               name="software-factory", is_default_for_provider=True)
            return token, created.credential_id, "created git credential for the app service principal"
        w.git_credentials.update(cred.credential_id, "gitHub", git_username="software-factory",
                                 personal_access_token=token)
        return token, cred.credential_id, "git credential ready"
    except Exception as exc:  # noqa: BLE001
        return token, None, f"git credential setup failed: {exc}"


def _scheduler(stop: threading.Event) -> None:
    """In-app cron: run the orchestration tick every FACTORY_TICK_SECONDS (no Lakeflow job)."""
    while not stop.wait(settings.tick_seconds):
        try:
            r = factory().tick()
            if r.get("advanced") or r.get("errors"):
                _log.info("tick: %s", r)
        except Exception:  # noqa: BLE001
            _log.exception("tick failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    token, cred_id, git_note = (None, None, "local") if settings.pg_url else _github_setup()
    omnigent = OmnigentClient(settings.omnigent_base, _sdk_token) if settings.omnigent_base and not settings.pg_url \
        else None
    f = Factory(settings, Database(settings), github=GitHubClient(token), omnigent=omnigent, git_credential_id=cred_id)
    try:
        _state["bootstrap"] = {**f.bootstrap(), "github": git_note, "git_credential_id": cred_id}
    except Exception as exc:  # noqa: BLE001 — keep serving so /api/health shows the problem
        _log.exception("bootstrap failed")
        _state["bootstrap_error"] = str(exc)
    _state["factory"] = f
    try:  # record the agents' GitHub setup in the audit log (never the token)
        with f.db.tx() as conn:
            f._event(conn, "startup", "factory", payload={"github": git_note, "git_credential_id": cred_id,
                                                          "token_present": bool(token)})
    except Exception:  # noqa: BLE001
        _log.exception("startup event failed")
    stop = threading.Event()
    if settings.scheduler and not settings.pg_url:
        threading.Thread(target=_scheduler, args=(stop,), daemon=True, name="factory-scheduler").start()
    yield
    stop.set()
    f.db.close()


app = FastAPI(title="Software Factory", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(_WEB / "static")), name="static")


# ── helpers ──────────────────────────────────────────────────────────────
def actor_of(request: Request) -> Actor:
    return Actor(request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-preferred-username")
                 or os.getenv("FACTORY_LOCAL_USER", "local-dev@localhost"))


def current_project(request: Request) -> str | None:
    if not hasattr(request.state, "project"):
        request.state.project = factory().selected_project(actor_of(request).identity)
    return request.state.project


def _back(url: str, msg: str | None = None, error: str | None = None) -> RedirectResponse:
    sep = "&" if "?" in url else "?"
    if error:
        url += f"{sep}error={quote(error[:500])}"
    elif msg:
        url += f"{sep}msg={quote(msg[:500])}"
    return RedirectResponse(url, status_code=303)


def render(request: Request, name: str, **ctx) -> HTMLResponse:
    ctx.update(request=request, actor=actor_of(request), projects=factory().projects(),
               current=current_project(request), msg=request.query_params.get("msg"),
               error=request.query_params.get("error"), settings=settings, LABELS=LABELS,
               session_url=lambda sid: session_url(settings.databricks_host, sid),
               bootstrap_error=_state.get("bootstrap_error"))
    return templates.TemplateResponse(request, name, ctx)


@app.exception_handler(FactoryError)
async def _factory_error(request: Request, exc: FactoryError):
    if request.url.path.startswith("/api/") or request.headers.get("accept") == "application/json":
        return JSONResponse({"error": str(exc)}, status_code=409)
    return _back(request.headers.get("referer") or "/", error=str(exc))


# ── board ────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
def board(request: Request):
    f, cp = factory(), current_project(request)
    changes = f.changes(cp)
    columns = [(s, [c for c in changes if c["stage"] == s]) for s in BOARD]
    return render(request, "board.html", columns=columns,
                  cancelled=[c for c in changes if c["stage"] == Stage.CANCELLED])


@app.post("/changes")
def change_create(request: Request, intent: str = Form(...), project_id: str = Form("")):
    pid = project_id or current_project(request) or settings.self_project_id
    cid = factory().create_change(actor_of(request), pid, intent)
    return _back(f"/changes/{cid}", msg="The requirements agent is starting in a sandbox — it will reply here.")


@app.get("/changes/{cid}", response_class=HTMLResponse)
def change_page(request: Request, cid: str):
    f = factory()
    ch = f.change(cid)
    if current_project(request) not in (None, ch["project_id"]):
        f.select_project(actor_of(request).identity, ch["project_id"])
        request.state.project = ch["project_id"]
    spec = f.spec(ch) if Stage(ch["stage"]) not in (Stage.INTENT,) else None
    return render(request, "change.html", ch=ch, spec=spec, sessions=f.sessions(cid), events=f.events(cid, limit=60),
                  project=f.project(ch["project_id"]), chat_role=CHAT_ROLE.get(Stage(ch["stage"])),
                  stages=BOARD)


@app.get("/changes/{cid}/chat.json")
def change_chat(cid: str):
    f = factory()
    ch = f.change(cid)
    return {"stage": ch["stage"], "blocked": ch["blocked_reason"], "pending": bool(ch["pending_message"]),
            "messages": f.chat(cid), "sessions": [{"role": s["role"], "status": s["status"],
                                                   "agent_status": s["agent_status"]} for s in f.sessions(cid)]}


@app.post("/changes/{cid}/messages")
def change_message(request: Request, cid: str, text: str = Form(...)):
    factory().send_message(actor_of(request), cid, text)
    if request.headers.get("accept") == "application/json":
        return {"ok": True}
    return _back(f"/changes/{cid}")


@app.post("/changes/{cid}/signoff")
def change_signoff(request: Request, cid: str, comment: str = Form("")):
    factory().sign_off(actor_of(request), cid, comment or None)
    return _back(f"/changes/{cid}", msg="Signed off. The build agent is starting in a sandbox.")


@app.post("/changes/{cid}/retry")
def change_retry(request: Request, cid: str):
    factory().retry(actor_of(request), cid)
    return _back(f"/changes/{cid}", msg="Restarting the agent for this stage.")


@app.post("/changes/{cid}/cancel")
def change_cancel(request: Request, cid: str):
    factory().cancel(actor_of(request), cid)
    return _back("/", msg=f"{cid} cancelled")


@app.post("/tick")
def tick_now():
    r = factory().tick()
    return _back("/", msg=f"Orchestrator ran: {r}")


# ── projects & settings ──────────────────────────────────────────────────
@app.get("/projects/select")
def project_select(request: Request, project: str = "", next: str = "/"):
    factory().select_project(actor_of(request).identity, project or None)
    return RedirectResponse(next if next.startswith("/") else "/", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    return render(request, "settings.html", bootstrap=_state.get("bootstrap"))


@app.post("/projects")
def project_create(request: Request, id: str = Form(...), name: str = Form(...), repo_url: str = Form(...),
                   default_branch: str = Form("main"), omnigent_project_id: str = Form("")):
    a = actor_of(request)
    pid = factory().create_project(a, id.strip(), name.strip(), repo_url, default_branch.strip() or "main",
                                   omnigent_project_id.strip() or None)
    factory().select_project(a.identity, pid)
    return _back("/settings", msg=f"Created {pid}")


@app.post("/projects/{pid}")
def project_update(request: Request, pid: str, name: str = Form(...), omnigent_project_id: str = Form("")):
    factory().update_project(actor_of(request), pid, name.strip(), omnigent_project_id.strip() or None)
    return _back("/settings", msg=f"Saved {pid}")


@app.post("/projects/{pid}/repos")
def repo_add(request: Request, pid: str, repo_url: str = Form(...), default_branch: str = Form("main")):
    factory().add_repo(actor_of(request), pid, repo_url, default_branch.strip() or "main")
    return _back("/settings", msg="Repository added")


@app.post("/projects/{pid}/repos/{rid}")
def repo_update(request: Request, pid: str, rid: int, default_branch: str = Form("main"), action: str = Form("save")):
    f, a = factory(), actor_of(request)
    if action == "remove":
        f.remove_repo(a, pid, rid)
        return _back("/settings", msg="Repository removed")
    f.update_repo(a, pid, rid, default_branch.strip() or "main")
    return _back("/settings", msg="Repository saved")


@app.get("/events", response_class=HTMLResponse)
def events_page(request: Request):
    return render(request, "events.html", events=factory().events(project_id=current_project(request), limit=300))


@app.get("/overview", response_class=HTMLResponse)
def overview():
    return HTMLResponse((REPO_ROOT / "docs" / "software-factory-overview.html").read_text())


# ── JSON API ─────────────────────────────────────────────────────────────
@app.get("/api/health")
def health():
    return {"ok": "bootstrap_error" not in _state, "bootstrap": _state.get("bootstrap"),
            "error": _state.get("bootstrap_error"), "scheduler_seconds": settings.tick_seconds}


@app.get("/api/changes")
def api_changes(project_id: str | None = None):
    return factory().changes(project_id)


@app.get("/api/changes/{cid}")
def api_change(cid: str):
    f = factory()
    return {"change": f.change(cid), "sessions": f.sessions(cid)}
