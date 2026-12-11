"""The factory orchestrator: moves changes across the SDLC board and drives the agents.

The app only orchestrates and keeps state. Content lives elsewhere:
  * intent, requirements, specs → in the repository (``specs/<change>/requirements.md``)
  * the conversation            → in the Omnigent session transcript
  * code, review, release       → in GitHub (PRs, checks, the release workflow)

Every decision here is deterministic; no LLM decides a stage change or a gate.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import logging
import os
import re
from dataclasses import dataclass

import psycopg
import psycopg.sql
from psycopg.types.json import Jsonb

from . import migrations
from .config import BUILTIN_AGENTS, Settings
from .db import Database
from .github import GitHubAPI, owner_repo
from .omnigent import OmnigentAPI, OmnigentError, chat_messages
from .policies import agent_config, build_policies, first_message, repo_dir_name, role_paths
from .stages import CHAT_ROLE, HUMAN_ONLY, Stage, check

_log = logging.getLogger(__name__)
CONTROLLER = "factory"
_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_INTENT_RE = re.compile(r"<intent>\s*(.*?)\s*</intent>", re.DOTALL)
_LOCK_TICK = 74_746_567


class FactoryError(ValueError):
    """A request that violates a factory rule (shown to the user)."""


@dataclass
class Actor:
    identity: str


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Factory:
    def __init__(self, settings: Settings, db: Database, github: GitHubAPI | None = None,
                 omnigent: OmnigentAPI | None = None, git_credential_id: int | None = None) -> None:
        self.s = settings
        self.db = db
        self.schema = settings.db_schema
        self.github = github
        self.omnigent = omnigent
        self.git_credential_id = git_credential_id

    # ── helpers ───────────────────────────────────────────────────────────
    def t(self, name: str) -> str:
        return f"{self.schema}.{name}"

    def is_agent(self, identity: str) -> bool:
        """The app's service principal is the agents' identity; it can never sign off."""
        ident = (identity or "").lower()
        sp = (os.getenv("DATABRICKS_CLIENT_ID") or "").lower()
        return not ident or ident == CONTROLLER or (bool(sp) and ident == sp) or ident.startswith("omnigent-session:")

    def _next_id(self, conn: psycopg.Connection, prefix: str) -> str:
        key = f"{prefix}-{_now().year}"
        row = conn.execute(
            f"INSERT INTO {self.t('id_counter')} (prefix, next_value) VALUES (%s, 2) ON CONFLICT (prefix) DO UPDATE "
            f"SET next_value = {self.t('id_counter')}.next_value + 1 RETURNING next_value - 1 AS v", (key,)).fetchone()
        return f"{key}-{row['v']:04d}"

    def _event(self, conn: psycopg.Connection, kind: str, actor: str, change: dict | None = None,
               project_id: str | None = None, from_stage: str | None = None, to_stage: str | None = None,
               payload: dict | None = None) -> None:
        conn.execute(
            f"INSERT INTO {self.t('event')} (change_id, project_id, kind, from_stage, to_stage, actor, payload) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            ((change or {}).get("id"), project_id or (change or {}).get("project_id"), kind, from_stage, to_stage,
             actor, Jsonb(payload or {})))

    # ── bootstrap ─────────────────────────────────────────────────────────
    def bootstrap(self) -> dict:
        with self.db.pool.connection() as conn:
            applied = migrations.apply(conn, self.schema)
        granted = []
        for role in self.s.db_grant_roles:
            try:
                with self.db.tx() as conn:
                    q = psycopg.sql.Identifier(role).as_string(conn)
                    conn.execute(f"GRANT USAGE ON SCHEMA {self.schema} TO {q}")
                    conn.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {self.schema} TO {q}")
                    conn.execute(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {self.schema} "
                                 f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {q}")
                granted.append(role)
            except psycopg.Error as exc:
                _log.warning("grant to %s failed: %s", role, exc)
        with self.db.tx() as conn:
            pid = self.s.self_project_id
            if conn.execute(f"INSERT INTO {self.t('project')} (id, name, created_by) VALUES "
                            "(%s, 'Software Factory', %s) ON CONFLICT (id) DO NOTHING", (pid, CONTROLLER)).rowcount:
                conn.execute(f"INSERT INTO {self.t('project_repo')} (project_id, name, repo_url, default_branch, "
                             "created_by) VALUES (%s, %s, %s, %s, %s)",
                             (pid, repo_dir_name(self.s.self_repo_url), self.s.self_repo_url,
                              self.s.self_default_branch, CONTROLLER))
                self._event(conn, "project_created", CONTROLLER, project_id=pid)
        return {"migrations": applied, "granted": granted}

    # ── projects ──────────────────────────────────────────────────────────
    def projects(self) -> list[dict]:
        with self.db.tx() as conn:
            rows = conn.execute(f"SELECT * FROM {self.t('project')} ORDER BY id").fetchall()
            for r in rows:
                r["repos"] = self._repos(conn, r["id"])
        return rows

    def _repos(self, conn: psycopg.Connection, project_id: str) -> list[dict]:
        return conn.execute(f"SELECT * FROM {self.t('project_repo')} WHERE project_id = %s ORDER BY position, id",
                            (project_id,)).fetchall()

    def project(self, project_id: str) -> dict:
        with self.db.tx() as conn:
            row = conn.execute(f"SELECT * FROM {self.t('project')} WHERE id = %s", (project_id,)).fetchone()
            if not row:
                raise FactoryError(f"unknown project {project_id}")
            row["repos"] = self._repos(conn, project_id)
        return row

    def create_project(self, actor: Actor, project_id: str, name: str, repo_url: str, default_branch: str = "main",
                       omnigent_project_id: str | None = None) -> str:
        if not _PROJECT_ID_RE.match(project_id or ""):
            raise FactoryError("project id must be lowercase letters, digits and hyphens")
        with self.db.tx() as conn:
            if conn.execute(f"SELECT 1 FROM {self.t('project')} WHERE id = %s", (project_id,)).fetchone():
                raise FactoryError(f"project {project_id} already exists")
            conn.execute(f"INSERT INTO {self.t('project')} (id, name, omnigent_project_id, created_by) "
                         "VALUES (%s, %s, %s, %s)", (project_id, name, omnigent_project_id or None, actor.identity))
            self._event(conn, "project_created", actor.identity, project_id=project_id)
            self._add_repo(conn, actor, project_id, repo_url, default_branch)
        return project_id

    def update_project(self, actor: Actor, project_id: str, name: str, omnigent_project_id: str | None) -> None:
        with self.db.tx() as conn:
            conn.execute(f"UPDATE {self.t('project')} SET name = %s, omnigent_project_id = %s WHERE id = %s",
                         (name, omnigent_project_id or None, project_id))
            self._event(conn, "project_updated", actor.identity, project_id=project_id)

    def _add_repo(self, conn, actor: Actor, project_id: str, repo_url: str, default_branch: str) -> None:
        repo_url = repo_url.strip()
        try:
            owner_repo(repo_url)
        except ValueError as exc:
            raise FactoryError(str(exc)) from exc
        name = repo_dir_name(repo_url)
        if conn.execute(f"SELECT 1 FROM {self.t('project_repo')} WHERE project_id = %s AND (name = %s OR "
                        "repo_url = %s)", (project_id, name, repo_url)).fetchone():
            raise FactoryError(f"{project_id} already has a repository {name}")
        pos = conn.execute(f"SELECT coalesce(max(position), -1) + 1 AS n FROM {self.t('project_repo')} "
                           "WHERE project_id = %s", (project_id,)).fetchone()["n"]
        conn.execute(f"INSERT INTO {self.t('project_repo')} (project_id, name, repo_url, default_branch, position, "
                     "created_by) VALUES (%s, %s, %s, %s, %s, %s)",
                     (project_id, name, repo_url, default_branch or "main", pos, actor.identity))
        self._event(conn, "repo_added", actor.identity, project_id=project_id, payload={"repo": name})

    def add_repo(self, actor: Actor, project_id: str, repo_url: str, default_branch: str = "main") -> None:
        with self.db.tx() as conn:
            self._add_repo(conn, actor, project_id, repo_url, default_branch)

    def update_repo(self, actor: Actor, project_id: str, repo_id: int, default_branch: str) -> None:
        with self.db.tx() as conn:
            conn.execute(f"UPDATE {self.t('project_repo')} SET default_branch = %s WHERE id = %s AND project_id = %s",
                         (default_branch, repo_id, project_id))
            self._event(conn, "repo_updated", actor.identity, project_id=project_id, payload={"repo_id": repo_id})

    def remove_repo(self, actor: Actor, project_id: str, repo_id: int) -> None:
        with self.db.tx() as conn:
            if len(self._repos(conn, project_id)) <= 1:
                raise FactoryError("a project needs at least one repository")
            conn.execute(f"DELETE FROM {self.t('project_repo')} WHERE id = %s AND project_id = %s", (repo_id, project_id))
            self._event(conn, "repo_removed", actor.identity, project_id=project_id, payload={"repo_id": repo_id})

    def selected_project(self, identity: str) -> str | None:
        with self.db.tx() as conn:
            row = conn.execute(f"SELECT project_id FROM {self.t('user_setting')} WHERE identity = %s",
                               (identity,)).fetchone()
        return row["project_id"] if row else None

    def select_project(self, identity: str, project_id: str | None) -> None:
        with self.db.tx() as conn:
            conn.execute(f"INSERT INTO {self.t('user_setting')} (identity, project_id) VALUES (%s, %s) ON CONFLICT "
                         "(identity) DO UPDATE SET project_id = EXCLUDED.project_id, updated_at = now()",
                         (identity, project_id or None))

    # ── changes ───────────────────────────────────────────────────────────
    def changes(self, project_id: str | None = None) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('change')} WHERE (%(p)s::text IS NULL OR project_id = %(p)s) "
                                "ORDER BY updated_at DESC", {"p": project_id}).fetchall()

    def change(self, change_id: str, conn: psycopg.Connection | None = None, lock: bool = False) -> dict:
        if conn is None:
            with self.db.tx() as c:
                return self.change(change_id, c)
        row = conn.execute(f"SELECT * FROM {self.t('change')} WHERE id = %s{' FOR UPDATE' if lock else ''}",
                           (change_id,)).fetchone()
        if not row:
            raise FactoryError(f"unknown change {change_id}")
        return row

    def sessions(self, change_id: str) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('agent_session')} WHERE change_id = %s ORDER BY id",
                                (change_id,)).fetchall()

    def events(self, change_id: str | None = None, project_id: str | None = None, limit: int = 100) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('event')} WHERE (%(c)s::text IS NULL OR change_id = %(c)s) AND "
                                "(%(p)s::text IS NULL OR project_id = %(p)s) ORDER BY id DESC LIMIT %(l)s",
                                {"c": change_id, "p": project_id, "l": limit}).fetchall()

    def _transition(self, conn: psycopg.Connection, ch: dict, to: Stage, actor: str, payload: dict | None = None,
                    **fields) -> dict:
        check(ch["stage"], to)
        if (Stage(ch["stage"]), to) in HUMAN_ONLY and self.is_agent(actor):
            raise FactoryError(f"{ch['stage']} → {to} needs a human")
        sets, params = ["stage = %s", "version = version + 1", "updated_at = now()"], [to.value]
        for k, v in fields.items():
            sets.append(f"{k} = %s")
            params.append(Jsonb(v) if isinstance(v, (dict, list)) else v)
        row = conn.execute(f"UPDATE {self.t('change')} SET {', '.join(sets)} WHERE id = %s AND version = %s "
                           "RETURNING *", [*params, ch["id"], ch["version"]]).fetchone()
        if row is None:
            raise FactoryError(f"{ch['id']} was changed concurrently; reload and retry")
        self._event(conn, "stage", actor, row, from_stage=ch["stage"], to_stage=to.value, payload=payload)
        return row

    def _update(self, conn: psycopg.Connection, change_id: str, **fields) -> None:
        sets = [f"{k} = %s" for k in fields] + ["updated_at = now()"]
        vals = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in fields.values()]
        conn.execute(f"UPDATE {self.t('change')} SET {', '.join(sets)} WHERE id = %s", [*vals, change_id])

    def create_change(self, actor: Actor, project_id: str, intent: str) -> str:
        """A human states an intent in the chat box; the requirements agent takes it from there."""
        intent = (intent or "").strip()
        if len(intent) < 10:
            raise FactoryError("describe what you want in at least a sentence")
        if self.is_agent(actor.identity):
            raise FactoryError("intent must come from a human")
        self.project(project_id)
        title = re.sub(r"\s+", " ", intent.splitlines()[0])[:90]
        with self.db.tx() as conn:
            cid = self._next_id(conn, "CH")
            conn.execute(f"INSERT INTO {self.t('change')} (id, project_id, title, stage, branch, spec_path, "
                         "pending_message, created_by) VALUES (%s, %s, %s, 'INTENT', %s, %s, %s, %s)",
                         (cid, project_id, title, f"change/{cid}", f"specs/{cid}/requirements.md", intent,
                          actor.identity))
            self._event(conn, "intent", actor.identity, {"id": cid, "project_id": project_id}, to_stage="INTENT")
        self._advance(cid)  # start the requirements agent right away (the loop retries on failure)
        return cid

    def send_message(self, actor: Actor, change_id: str, text: str) -> None:
        """Relay a human chat message to the agent of the current stage (content is not stored)."""
        text = (text or "").strip()
        if not text:
            return
        if self.is_agent(actor.identity):
            raise FactoryError("chat messages must come from a human")
        with self.db.tx() as conn:
            ch = self.change(change_id, conn, lock=True)
            role = CHAT_ROLE.get(Stage(ch["stage"]))
            if role is None:
                raise FactoryError(f"{change_id} is {ch['stage']}; there is no agent to talk to")
            sess = self._active_session(conn, change_id, role)
            if Stage(ch["stage"]) == Stage.SIGN_OFF:
                ch = self._transition(conn, ch, Stage.REQUIREMENTS, actor.identity, {"reason": "more input"})
            self._event(conn, "message", actor.identity, ch, payload={"role": role, "chars": len(text)})
            if sess is None or sess["omnigent_session_id"] is None or self.omnigent is None:
                self._update(conn, change_id, pending_message=text)  # delivered by the loop
                return
        try:
            self.omnigent.send_message(sess["omnigent_session_id"], f"[{actor.identity}] {text}")
        except OmnigentError as exc:
            with self.db.tx() as conn:
                self._update(conn, change_id, pending_message=text, blocked_reason=f"message not delivered: {exc}")

    def chat(self, change_id: str) -> list[dict]:
        """The conversation, read live from the Omnigent sessions (never stored by the app)."""
        out: list[dict] = []
        if self.omnigent is None:
            return out
        for sess in self.sessions(change_id):
            if not sess["omnigent_session_id"]:
                continue
            try:
                snap = self.omnigent.get_session(sess["omnigent_session_id"])
            except OmnigentError as exc:
                out.append({"who": "factory", "agent": sess["role"], "text": f"(session unavailable: {exc})"})
                continue
            for i, m in enumerate(chat_messages(snap)):
                if m["role"] == "user" and i == 0:  # the factory's briefing: show only the human's intent
                    intent = _INTENT_RE.search(m["text"])
                    text = intent.group(1) if intent else f"{sess['role']} agent briefed with the signed spec"
                    out.append({"who": "human" if intent else "factory", "agent": sess["role"], "text": text,
                                "ts": m["ts"]})
                    continue
                out.append({"who": "human" if m["role"] == "user" else "agent", "agent": sess["role"],
                            "text": m["text"], "ts": m["ts"]})
        return out

    def spec(self, change: dict, ref: str | None = None) -> dict | None:
        """The spec as it is in the repository (read live, not stored)."""
        if self.github is None:
            return None
        primary = self.project(change["project_id"])["repos"][0]
        try:
            return self.github.file(primary["repo_url"], change["spec_path"], ref or change["branch"])
        except Exception as exc:  # noqa: BLE001
            _log.warning("spec read failed for %s: %s", change["id"], exc)
            return None

    def sign_off(self, actor: Actor, change_id: str, comment: str | None = None) -> None:
        if self.is_agent(actor.identity):
            raise FactoryError("sign-off needs a human")
        ch = self.change(change_id)
        if Stage(ch["stage"]) != Stage.SIGN_OFF:
            raise FactoryError(f"{change_id} is {ch['stage']}; the spec is not ready for sign-off")
        primary = self.project(ch["project_id"])["repos"][0]
        head = self.github.branch_head(primary["repo_url"], ch["branch"]) if self.github else None
        spec = self.spec(ch, head) if head else None
        if not spec:
            raise FactoryError(f"{ch['spec_path']} is not on branch {ch['branch']} yet")
        with self.db.tx() as conn:
            ch = self.change(change_id, conn, lock=True)
            self._transition(conn, ch, Stage.BUILD, actor.identity, {"spec_commit": head, "comment": comment},
                             signed_off_by=actor.identity, signed_off_at=_now(), spec_commit=head,
                             spec_blob=spec["sha"], blocked_reason=None)
            conn.execute(f"UPDATE {self.t('agent_session')} SET status = 'DONE', updated_at = now() "
                         "WHERE change_id = %s AND role = 'requirements' AND status = 'ACTIVE'", (change_id,))
        self._advance(change_id)

    def retry(self, actor: Actor, change_id: str) -> None:
        """Unblock a change: the current stage's agent gets a fresh session."""
        with self.db.tx() as conn:
            ch = self.change(change_id, conn, lock=True)
            role = CHAT_ROLE.get(Stage(ch["stage"]))
            conn.execute(f"UPDATE {self.t('agent_session')} SET status = 'ABANDONED', updated_at = now() WHERE "
                         "change_id = %s AND role = %s AND status IN ('STARTING', 'FAILED', 'ACTIVE')",
                         (change_id, role))
            self._update(conn, change_id, blocked_reason=None)
            self._event(conn, "retry", actor.identity, ch, payload={"role": role})
        self._advance(change_id)

    def cancel(self, actor: Actor, change_id: str) -> None:
        with self.db.tx() as conn:
            ch = self.change(change_id, conn, lock=True)
            self._transition(conn, ch, Stage.CANCELLED, actor.identity)
            conn.execute(f"UPDATE {self.t('agent_session')} SET status = 'ABANDONED' WHERE change_id = %s "
                         "AND status IN ('STARTING', 'ACTIVE')", (change_id,))

    # ── agent sessions ────────────────────────────────────────────────────
    def _active_session(self, conn: psycopg.Connection, change_id: str, role: str) -> dict | None:
        return conn.execute(f"SELECT * FROM {self.t('agent_session')} WHERE change_id = %s AND role = %s AND "
                            "status IN ('STARTING', 'ACTIVE') ORDER BY id DESC LIMIT 1", (change_id, role)).fetchone()

    def _session_for(self, change_id: str, role: str) -> dict | None:
        with self.db.tx() as conn:
            return self._active_session(conn, change_id, role)

    def _start_session(self, change_id: str, role: str) -> dict | None:
        """Start the role's agent in a fresh sandbox (idempotent: one live session per change and role)."""
        if self.omnigent is None:
            return None
        with self.db.tx() as conn:
            ch = self.change(change_id, conn, lock=True)
            if self._active_session(conn, change_id, role):
                return None
            n = conn.execute(f"SELECT count(*) AS n FROM {self.t('agent_session')} WHERE change_id = %s AND role = %s",
                             (change_id, role)).fetchone()["n"]
            sess = conn.execute(f"INSERT INTO {self.t('agent_session')} (change_id, role, idempotency_key, status) "
                                "VALUES (%s, %s, %s, 'STARTING') ON CONFLICT (idempotency_key) DO NOTHING RETURNING *",
                                (change_id, role, f"{change_id}:{role}:{n + 1}")).fetchone()
        if sess is None:
            return None
        project = self.project(ch["project_id"])
        repos = project["repos"]
        primary = repos[0]
        if role == "requirements":
            repos_used = [primary]
            workspaces = [f"{primary['repo_url']}#{primary['default_branch']}"]
        else:  # build: primary at the change branch (holds the signed spec), others at their default branch
            repos_used = repos
            workspaces = [f"{primary['repo_url']}#{ch['branch']}"] + [
                f"{r['repo_url']}#{r['default_branch']}" for r in repos[1:]]
        policies = build_policies(role, change_id, [r["name"] for r in repos_used],
                                  [r["default_branch"] for r in repos_used])
        prompt = first_message(role, change=ch, repos=repos_used,
                               intent=ch["pending_message"] if role == "requirements" else None)
        cfg = agent_config(role)
        sid = None
        try:
            created = self._create_session(
                agent_id=BUILTIN_AGENTS.get(cfg["agent"], cfg["agent"]), title=f"{change_id} · {role}",
                repo_workspaces=workspaces, project_id=project.get("omnigent_project_id") or self.s.omnigent_project_id,
                labels={"factory.change": change_id, "factory.role": role, "factory.project": project["id"]},
                git_credential_id=self.git_credential_id, model=cfg.get("model"),
                reasoning_effort=cfg.get("reasoning_effort"))
            sid = created.get("id") or created.get("session_id")
            if not sid:
                raise OmnigentError("Omnigent returned no session id")
            for p in policies:  # policies first, then the briefing (the agent never runs unguarded)
                self.omnigent.add_policy(sid, p)
            self.omnigent.send_message(sid, prompt)
        except Exception as exc:  # noqa: BLE001 — record any failure on the change
            with self.db.tx() as conn:
                conn.execute(f"UPDATE {self.t('agent_session')} SET status = 'FAILED', error = %s, "
                             "omnigent_session_id = %s, updated_at = now() WHERE id = %s",
                             (str(exc)[:1000], sid, sess["id"]))
                self._update(conn, change_id, blocked_reason=f"could not start the {role} agent: {exc}"[:500])
                self._event(conn, "agent_failed", CONTROLLER, ch, payload={"role": role, "error": str(exc)[:300]})
            return None
        with self.db.tx() as conn:
            conn.execute(f"UPDATE {self.t('agent_session')} SET status = 'ACTIVE', omnigent_session_id = %s, "
                         "updated_at = now() WHERE id = %s", (sid, sess["id"]))
            fields: dict = {"blocked_reason": None}
            if role == "requirements":
                fields["pending_message"] = None
            self._update(conn, change_id, **fields)
            self._event(conn, "agent_started", CONTROLLER, ch, payload={"role": role, "session_id": sid,
                                                                       "policies": [p["name"] for p in policies]})
            ch = self.change(change_id, conn, lock=True)
            if Stage(ch["stage"]) == Stage.INTENT:
                self._transition(conn, ch, Stage.REQUIREMENTS, CONTROLLER)
        return {"session_id": sid}

    def _create_session(self, **kw) -> dict:
        """Create the Omnigent session; an Omnigent project the agents' identity can't see is skipped."""
        try:
            return self.omnigent.create_session(**kw)
        except OmnigentError as exc:
            if kw.get("project_id") and "project not found" in str(exc).lower():
                _log.warning("Omnigent project %s is not visible to the agents' identity; creating without it",
                             kw["project_id"])
                return self.omnigent.create_session(**{**kw, "project_id": None})
            raise

    def _may_restart(self, change_id: str, role: str, ch: dict) -> bool:
        """Start failures are retried automatically (max 3 attempts, 60 s apart); other blocks need a human."""
        if not ch["blocked_reason"]:
            return True
        if not ch["blocked_reason"].startswith("could not start"):
            return False
        with self.db.tx() as conn:
            row = conn.execute(f"SELECT count(*) AS n, max(updated_at) AS last FROM {self.t('agent_session')} "
                               "WHERE change_id = %s AND role = %s AND status = 'FAILED'", (change_id, role)).fetchone()
        return row["n"] < 3 and (row["last"] is None or (_now() - row["last"]).total_seconds() > 60)

    def _poll(self, sess: dict) -> dict | None:
        try:
            snap = self.omnigent.get_session(sess["omnigent_session_id"])
        except OmnigentError as exc:
            _log.warning("poll %s failed: %s", sess["omnigent_session_id"], exc)
            return None
        with self.db.tx() as conn:
            conn.execute(f"UPDATE {self.t('agent_session')} SET agent_status = %s, cost_usd = COALESCE(%s, cost_usd), "
                         "updated_at = now() WHERE id = %s", (snap.get("status"), snap.get("total_cost_usd"), sess["id"]))
        return snap

    def _deliver_pending(self, ch: dict, sess: dict | None) -> None:
        if not ch["pending_message"] or not sess or not sess["omnigent_session_id"] or sess["status"] != "ACTIVE":
            return
        try:
            self.omnigent.send_message(sess["omnigent_session_id"], ch["pending_message"])
        except OmnigentError as exc:
            _log.warning("deliver to %s failed: %s", ch["id"], exc)
            return
        with self.db.tx() as conn:
            self._update(conn, ch["id"], pending_message=None)

    # ── the orchestration loop (runs inside the app) ──────────────────────
    def tick(self) -> dict:
        """One pass over all open changes; one replica at a time (Postgres advisory lock)."""
        report: dict = {"advanced": 0, "errors": []}
        with self.db.pool.connection() as lock_conn:
            row = lock_conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (_LOCK_TICK,)).fetchone()
            lock_conn.commit()
            if not row["ok"]:
                return {"skipped": "another replica holds the orchestration lock"}
            try:
                for ch in self.changes():
                    if Stage(ch["stage"]) in (Stage.DONE, Stage.CANCELLED):
                        continue
                    try:
                        report["advanced"] += int(self._advance(ch["id"]))
                    except Exception as exc:  # noqa: BLE001 — one change must not stop the loop
                        _log.exception("tick %s", ch["id"])
                        report["errors"].append({"change": ch["id"], "error": str(exc)[:300]})
            finally:
                lock_conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_TICK,))
                lock_conn.commit()
        return report

    def _advance(self, change_id: str) -> bool:
        """Drive one change as far as its current facts allow. Returns True if its stage changed."""
        before = self.change(change_id)
        stage = Stage(before["stage"])
        if stage in (Stage.INTENT, Stage.REQUIREMENTS, Stage.SIGN_OFF):
            self._advance_requirements(change_id)
        elif stage == Stage.BUILD:
            self._advance_build(change_id)
        elif stage == Stage.REVIEW:
            self._advance_review(change_id)
        elif stage == Stage.RELEASE:
            self._advance_release(change_id)
        return self.change(change_id)["stage"] != before["stage"]

    def _advance_requirements(self, change_id: str) -> None:
        ch = self.change(change_id)
        sess = self._session_for(change_id, "requirements")
        if sess is None:
            if Stage(ch["stage"]) != Stage.SIGN_OFF and self._may_restart(change_id, "requirements", ch):
                self._start_session(change_id, "requirements")
            return
        if sess["status"] != "ACTIVE":
            return
        self._deliver_pending(ch, sess)
        snap = self._poll(sess)
        if snap is None:
            return
        if snap.get("status") == "failed":
            with self.db.tx() as conn:
                self._update(conn, change_id, blocked_reason="the requirements agent's session failed")
            return
        ch = self.change(change_id)
        if Stage(ch["stage"]) == Stage.REQUIREMENTS and snap.get("status") == "idle" and not ch["pending_message"] \
                and self.spec(ch):
            with self.db.tx() as conn:
                self._transition(conn, self.change(change_id, conn, lock=True), Stage.SIGN_OFF, CONTROLLER,
                                 {"spec_path": ch["spec_path"]})

    def _advance_build(self, change_id: str) -> None:
        ch = self.change(change_id)
        sess = self._session_for(change_id, "build")
        if sess is None:
            if self._may_restart(change_id, "build", ch):
                self._start_session(change_id, "build")
            return
        if sess["status"] != "ACTIVE":
            return
        self._deliver_pending(ch, sess)
        snap = self._poll(sess)
        prs = self._prs(ch)
        if prs and any(p["state"] == "open" or p["merged"] for p in prs):
            with self.db.tx() as conn:
                self._transition(conn, self.change(change_id, conn, lock=True), Stage.REVIEW, CONTROLLER,
                                 {"prs": [p["url"] for p in prs]}, prs=prs, blocked_reason=None)
            self._advance_review(change_id)
            return
        if snap is None:
            return
        reason = None
        if snap.get("status") == "failed":
            reason = "the build agent's session failed"
        elif snap.get("status") == "idle" and snap.get("updated_at") is not None:
            idle_min = (_now().timestamp() - float(snap["updated_at"])) / 60
            if idle_min > self.s.idle_grace_minutes:
                reason = f"the build agent stopped {int(idle_min)} min ago without opening a PR — read the chat"
        if reason and reason != ch["blocked_reason"]:
            with self.db.tx() as conn:
                self._update(conn, change_id, blocked_reason=reason)
                self._event(conn, "blocked", CONTROLLER, ch, payload={"reason": reason})

    def _prs(self, ch: dict) -> list[dict]:
        if self.github is None:
            return []
        out = []
        for repo in self.project(ch["project_id"])["repos"]:
            try:
                pr = self.github.find_pr(repo["repo_url"], ch["branch"])
            except Exception as exc:  # noqa: BLE001
                _log.warning("PR lookup failed for %s/%s: %s", ch["id"], repo["name"], exc)
                continue
            if pr:
                out.append({"repo": repo["name"], "repo_url": repo["repo_url"], "url": pr["html_url"],
                            "number": pr["number"], "state": pr.get("state"), "merged": bool(pr.get("merged_at")),
                            "merge_sha": pr.get("merge_commit_sha") if pr.get("merged_at") else None,
                            "head_sha": (pr.get("head") or {}).get("sha")})
        return out

    def review_gate(self, ch: dict, prs: list[dict]) -> dict:
        """Deterministic merge gate: signed spec unchanged, PRs inside the build agent's scope, CI green."""
        checks = [{"name": "spec signed off", "ok": bool(ch["signed_off_by"] and ch["spec_blob"]),
                   "detail": f"{ch['signed_off_by'] or '—'} @ {(ch['spec_commit'] or '')[:8]}"}]
        primary_name = self.project(ch["project_id"])["repos"][0]["name"]
        primary = next((p for p in prs if p["repo"] == primary_name), None)
        if primary and primary["head_sha"]:
            now = self.spec(ch, primary["head_sha"])
            checks.append({"name": "spec unchanged since sign-off", "ok": bool(now and now["sha"] == ch["spec_blob"]),
                           "detail": ch["spec_path"]})
        _, deny = role_paths("build", ch["id"])
        own_spec = f"specs/{ch['id']}/*"
        for p in prs:
            files = self.github.pr_files(p["repo_url"], p["number"])
            bad = [f for f in files if any(fnmatch.fnmatch(f, g) for g in deny) and not fnmatch.fnmatch(f, own_spec)]
            checks.append({"name": f"scope [{p['repo']}]", "ok": not bad, "detail": ", ".join(bad[:5]) or "ok"})
            runs = self.github.check_runs(p["repo_url"], p["head_sha"]) if p["head_sha"] else []
            done = bool(runs) and all(r.get("status") == "completed" for r in runs)
            ok = done and all(r.get("conclusion") in ("success", "neutral", "skipped") for r in runs)
            state = "no checks yet" if not runs else ("running" if not done else ("green" if ok else "failing"))
            checks.append({"name": f"CI [{p['repo']}]", "ok": ok, "detail": state})
        return {"ok": all(c["ok"] for c in checks), "checks": checks, "at": _now().isoformat()}

    def _advance_review(self, change_id: str) -> None:
        ch = self.change(change_id)
        build = self._session_for(change_id, "build")
        if build and build["status"] == "ACTIVE":
            self._deliver_pending(ch, build)
            self._poll(build)
        prs = self._prs(ch) or ch["prs"]
        if prs and all(p["state"] == "closed" and not p["merged"] for p in prs):
            with self.db.tx() as conn:
                self._transition(conn, self.change(change_id, conn, lock=True), Stage.BUILD, CONTROLLER,
                                 {"reason": "PR closed without merge"}, prs=prs,
                                 blocked_reason="the PR was closed without merging")
            return
        gate = self.review_gate(ch, prs)
        failed = [c["name"] for c in gate["checks"] if not c["ok"]]
        for p in prs:
            if p["head_sha"] and not p["merged"] and self.github is not None:
                try:
                    self.github.set_status(p["repo_url"], p["head_sha"], "success" if gate["ok"] else "failure",
                                           "ready to merge" if gate["ok"] else "blocked: " + "; ".join(failed), None)
                except Exception as exc:  # noqa: BLE001
                    _log.warning("status post failed: %s", exc)
        with self.db.tx() as conn:
            cur = self.change(change_id, conn, lock=True)
            if prs and all(p["merged"] for p in prs):
                self._transition(conn, cur, Stage.RELEASE, CONTROLLER,
                                 {"merged": [p["url"] for p in prs], "gate_ok_at_merge": gate["ok"]},
                                 prs=prs, gate=gate)
                conn.execute(f"UPDATE {self.t('agent_session')} SET status = 'DONE' WHERE change_id = %s AND "
                             "status = 'ACTIVE'", (change_id,))
            else:
                self._update(conn, change_id, prs=prs, gate=gate)

    def _advance_release(self, change_id: str) -> None:
        """Release happens in CI (workflow on the default branch); the app only observes it."""
        ch = self.change(change_id)
        merged = next((p for p in ch["prs"] if p.get("merge_sha")), None)
        if merged is None or self.github is None:
            return
        runs = [r for r in self.github.workflow_runs(merged["repo_url"], merged["merge_sha"])
                if r.get("name") == self.s.release_workflow]
        if not runs:
            return
        run = max(runs, key=lambda r: r.get("run_number") or 0)
        with self.db.tx() as conn:
            cur = self.change(change_id, conn, lock=True)
            if run.get("status") != "completed":
                self._update(conn, change_id, release_run_url=run.get("html_url"))
            elif run.get("conclusion") in ("success", "skipped"):
                self._transition(conn, cur, Stage.DONE, CONTROLLER,
                                 {"release": run.get("html_url"), "conclusion": run.get("conclusion")},
                                 release_run_url=run.get("html_url"), blocked_reason=None)
            else:
                self._update(conn, change_id, release_run_url=run.get("html_url"),
                             blocked_reason=f"release workflow {run.get('conclusion')} — see the run")
