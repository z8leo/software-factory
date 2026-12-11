"""Factory controller operations (concept §8.2). The only writer of control-plane state.

Every public method is deterministic given the database state and the
responses of Omnigent/GitHub; no LLM decides anything here (concept §8.5).
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

import psycopg
import psycopg.sql
from psycopg.types.json import Jsonb

from . import gate as gate_mod
from . import migrations
from .compiler import GUARDRAIL_PATHS, compile_review, compile_work_order, repo_dir_name
from .config import BUILTIN_AGENTS, REPO_ROOT, Settings
from .db import Database
from .github import GitHubAPI, owner_repo
from .omnigent import OmnigentAPI, OmnigentError, last_assistant_text, parse_verdict
from .requirements import RISK_ORDER, RequirementIn, dump_seed, lint, parse_ref, parse_seed, ref
from .risk import classify
from .states import ACTIVE_RUN, HUMAN_ONLY, STALEABLE, WO, check_transition, next_statuses

_log = logging.getLogger(__name__)

CONTROLLER = "factory-controller"
RECONCILER = "factory-reconciler"
SEED_PATH = REPO_ROOT / "specs" / "factory" / "requirements.yaml"
ARCHIVED_V1_REQUIREMENTS = REPO_ROOT / "docs" / "archive" / "factory-requirements-v1.yaml"
MIN_DESCRIPTION = 20  # small items without requirements: the description is the whole spec
_PROJECT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}$")
_PROJECT_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")


class FactoryError(ValueError):
    """A request that violates a factory rule (shown to the user, HTTP 400/409)."""


class ConcurrencyError(FactoryError):
    pass


@dataclass
class Actor:
    """The authenticated caller, as forwarded by the Databricks Apps proxy."""

    identity: str
    token: str | None = None  # on-behalf-of user token, when available


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Factory:
    def __init__(self, settings: Settings, db: Database, github: GitHubAPI | None = None) -> None:
        self.s = settings
        self.db = db
        self.schema = settings.db_schema
        self.github = github

    # ── helpers ───────────────────────────────────────────────────────────
    def t(self, name: str) -> str:
        return f"{self.schema}.{name}"

    def is_agent(self, identity: str) -> bool:
        ident = identity.lower()
        return ident in {a.lower() for a in self.s.agent_identities} or ident in (CONTROLLER, RECONCILER) \
            or ident.startswith("omnigent-session:")

    def _require_human(self, actor: Actor, what: str) -> None:
        if self.is_agent(actor.identity):
            raise FactoryError(f"{what} needs a human; {actor.identity} is an agent identity")

    def _next_id(self, conn: psycopg.Connection, prefix: str) -> str:
        year = _now().year
        key = f"{prefix}-{year}"
        row = conn.execute(
            f"INSERT INTO {self.t('id_counter')} (prefix, next_value) VALUES (%s, 2) "
            f"ON CONFLICT (prefix) DO UPDATE SET next_value = {self.t('id_counter')}.next_value + 1 "
            f"RETURNING next_value - 1 AS v", (key,)).fetchone()
        return f"{key}-{row['v']:04d}"

    _PROJECT_OF: ClassVar[dict[str, str]] = {
        "requirement": "SELECT product_id AS p FROM {t} WHERE id = %s ORDER BY version DESC LIMIT 1",
        "work_item": "SELECT product_id AS p FROM {t} WHERE id = %s",
        "work_order": "SELECT product_id AS p FROM {t} WHERE id = %s",
    }

    def _project_of(self, conn: psycopg.Connection, subject_type: str, subject_id: str) -> str | None:
        if subject_type in ("project", "product"):
            return subject_id
        if subject_type == "dispatch":
            row = conn.execute(f"SELECT wo.product_id AS p FROM {self.t('dispatch')} d JOIN {self.t('work_order')} wo "
                               "ON wo.id = d.work_order_id WHERE d.id = %s", (subject_id,)).fetchone()
            return row["p"] if row else None
        sql = self._PROJECT_OF.get(subject_type)
        if not sql:
            return None
        row = conn.execute(sql.format(t=self.t(subject_type)), (subject_id,)).fetchone()
        return row["p"] if row else None

    def _event(self, conn: psycopg.Connection, subject_type: str, subject_id: str, kind: str, actor: str,
               from_status: str | None = None, to_status: str | None = None, payload: dict | None = None,
               project_id: str | None = None) -> None:
        project_id = project_id or self._project_of(conn, subject_type, subject_id)
        conn.execute(
            f"INSERT INTO {self.t('event')} (subject_type, subject_id, kind, from_status, to_status, actor, payload, "
            "project_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (subject_type, subject_id, kind, from_status, to_status, actor, Jsonb(payload or {}), project_id))

    # ── bootstrap (REQ-FAC-003, REQ-FAC-092) ─────────────────────────────
    def bootstrap(self) -> dict:
        with self.db.pool.connection() as conn:
            applied = migrations.apply(conn, self.schema)
        granted = self._grant_roles()
        with self.db.tx() as conn:
            self._ensure_self_project(conn)
            seed = Path(self.s.seed_path) if self.s.seed_path else SEED_PATH
            seeded = self._seed(conn, seed) if self.s.seed_on_start and seed.exists() else []
        return {"migrations": applied, "seeded": len(seeded), "granted": granted}

    def _grant_roles(self) -> list[str]:
        """Let configured roles (e.g. the reconcile job's identity) use the app-owned schema."""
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
                _log.warning("could not grant %s on schema %s: %s", role, self.schema, exc)
        return granted

    def _ensure_self_project(self, conn: psycopg.Connection) -> None:
        """REQ-FAC-092: the factory is its own first project (key FAC)."""
        pid = self.s.self_product_id
        cur = conn.execute(f"INSERT INTO {self.t('project')} (id, key, name, omnigent_project_id, created_by) "
                           "VALUES (%s, 'FAC', 'Software Factory (self)', %s, %s) ON CONFLICT (id) DO NOTHING",
                           (pid, self.s.omnigent_project_id, CONTROLLER))
        if cur.rowcount:
            conn.execute(f"INSERT INTO {self.t('project_repo')} (project_id, name, repo_url, default_branch, "
                         "git_credential_id, created_by) VALUES (%s, %s, %s, %s, %s, %s)",
                         (pid, repo_dir_name(self.s.self_repo_url), self.s.self_repo_url, self.s.self_default_branch,
                          self.s.git_credential_id, CONTROLLER))
            self._event(conn, "project", pid, "registered", CONTROLLER, payload={"repo_url": self.s.self_repo_url})

    def _seed(self, conn: psycopg.Connection, path: Path) -> list[str]:
        product, reqs = parse_seed(path.read_text())
        product = product or self.s.self_product_id
        inserted = []
        for r in reqs:
            cur = conn.execute(
                f"INSERT INTO {self.t('requirement')} (id, version, product_id, title, area, phase, risk_tier, "
                "description, acceptance_criteria, non_goals, constraints, required_verification, depends_on, "
                "source, status, author) VALUES (%s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'DRAFT', %s) "
                "ON CONFLICT (id, version) DO NOTHING",
                self._req_params(r, product, f"seed:{path.resolve().relative_to(REPO_ROOT)}"))
            # Only seed ids that have no version at all.
            if cur.rowcount:
                inserted.append(r.id)
                self._event(conn, "requirement", r.id, "seeded", CONTROLLER, to_status="DRAFT", payload={"version": 1})
        return inserted

    @staticmethod
    def _req_params(r: RequirementIn, product: str, author: str) -> tuple:
        return (r.id, product, r.title, r.area, r.phase, r.risk_tier, r.description,
                Jsonb([a.model_dump() for a in r.acceptance_criteria]), Jsonb(r.non_goals), Jsonb(r.constraints),
                Jsonb(list(r.required_verification)), Jsonb(r.depends_on), r.source, author)

    # ── projects (REQ-FAC-110) ───────────────────────────────────────────
    def projects(self) -> list[dict]:
        with self.db.tx() as conn:
            rows = conn.execute(f"SELECT * FROM {self.t('project')} ORDER BY id").fetchall()
            for r in rows:
                r["repos"] = self._repos(conn, r["id"])
        return rows

    def _repos(self, conn: psycopg.Connection, project_id: str) -> list[dict]:
        return conn.execute(f"SELECT * FROM {self.t('project_repo')} WHERE project_id = %s ORDER BY position, id",
                            (project_id,)).fetchall()

    def project(self, project_id: str, conn: psycopg.Connection | None = None) -> dict:
        if conn is None:
            with self.db.tx() as c:
                return self.project(project_id, c)
        row = conn.execute(f"SELECT * FROM {self.t('project')} WHERE id = %s", (project_id,)).fetchone()
        if not row:
            raise FactoryError(f"unknown project {project_id}")
        row["repos"] = self._repos(conn, project_id)
        return row

    def create_project(self, actor: Actor, project_id: str, key: str, name: str, repo_url: str,
                       default_branch: str = "main", git_credential_id: int | None = None,
                       description: str | None = None, omnigent_project_id: str | None = None) -> str:
        """AC1: unique key, name and at least one repository."""
        self._require_human(actor, "creating a project")
        if not _PROJECT_ID_RE.match(project_id or ""):
            raise FactoryError("project id must be lowercase letters, digits and hyphens, e.g. 'billing-app'")
        if not _PROJECT_KEY_RE.match(key or ""):
            raise FactoryError("project key must be 2-10 uppercase letters/digits, e.g. 'BILL'")
        if not repo_url.strip():
            raise FactoryError("a project needs at least one Git repository")
        with self.db.tx() as conn:
            dup = conn.execute(f"SELECT id FROM {self.t('project')} WHERE id = %s OR key = %s",
                               (project_id, key)).fetchone()
            if dup:
                raise FactoryError(f"project id or key already used by {dup['id']}")
            conn.execute(f"INSERT INTO {self.t('project')} (id, key, name, description, omnigent_project_id, "
                         "created_by) VALUES (%s, %s, %s, %s, %s, %s)",
                         (project_id, key, name, description, omnigent_project_id or None, actor.identity))
            self._event(conn, "project", project_id, "created", actor.identity, payload={"key": key, "name": name})
            self._insert_repo(conn, actor, project_id, repo_url, default_branch, git_credential_id)
        return project_id

    def update_project(self, actor: Actor, project_id: str, name: str, description: str | None,
                       omnigent_project_id: str | None) -> None:
        self._require_human(actor, "changing a project")
        with self.db.tx() as conn:
            self.project(project_id, conn)
            conn.execute(f"UPDATE {self.t('project')} SET name = %s, description = %s, omnigent_project_id = %s, "
                         "updated_at = now() WHERE id = %s",
                         (name, description, omnigent_project_id or None, project_id))
            self._event(conn, "project", project_id, "updated", actor.identity,
                        payload={"name": name, "omnigent_project_id": omnigent_project_id})

    def _insert_repo(self, conn: psycopg.Connection, actor: Actor, project_id: str, repo_url: str,
                     default_branch: str, git_credential_id: int | None) -> dict:
        repo_url = repo_url.strip()
        try:
            owner_repo(repo_url)
        except ValueError as exc:
            raise FactoryError(str(exc)) from exc
        name = repo_dir_name(repo_url)
        clash = conn.execute(f"SELECT 1 FROM {self.t('project_repo')} WHERE project_id = %s AND "
                             "(name = %s OR repo_url = %s)", (project_id, name, repo_url)).fetchone()
        if clash:
            raise FactoryError(f"project {project_id} already has a repository named {name} or with that URL")
        pos = conn.execute(f"SELECT coalesce(max(position), -1) + 1 AS n FROM {self.t('project_repo')} "
                           "WHERE project_id = %s", (project_id,)).fetchone()["n"]
        row = conn.execute(f"INSERT INTO {self.t('project_repo')} (project_id, name, repo_url, default_branch, "
                           "git_credential_id, position, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *",
                           (project_id, name, repo_url, default_branch or "main", git_credential_id, pos,
                            actor.identity)).fetchone()
        self._event(conn, "project", project_id, "repo_added", actor.identity,
                    payload={"repo": name, "repo_url": repo_url, "default_branch": default_branch})
        return row

    def add_repo(self, actor: Actor, project_id: str, repo_url: str, default_branch: str = "main",
                 git_credential_id: int | None = None) -> dict:
        self._require_human(actor, "adding a repository")
        with self.db.tx() as conn:
            self.project(project_id, conn)
            return self._insert_repo(conn, actor, project_id, repo_url, default_branch, git_credential_id)

    def update_repo(self, actor: Actor, project_id: str, repo_id: int, default_branch: str,
                    git_credential_id: int | None) -> None:
        self._require_human(actor, "changing a repository")
        with self.db.tx() as conn:
            row = conn.execute(f"UPDATE {self.t('project_repo')} SET default_branch = %s, git_credential_id = %s "
                               "WHERE id = %s AND project_id = %s RETURNING name",
                               (default_branch, git_credential_id, repo_id, project_id)).fetchone()
            if not row:
                raise FactoryError(f"unknown repository {repo_id} in {project_id}")
            self._event(conn, "project", project_id, "repo_updated", actor.identity,
                        payload={"repo": row["name"], "default_branch": default_branch,
                                 "git_credential_id": git_credential_id})

    def remove_repo(self, actor: Actor, project_id: str, repo_id: int) -> None:
        """AC2: removing the last repository is rejected."""
        self._require_human(actor, "removing a repository")
        with self.db.tx() as conn:
            repos = self.project(project_id, conn)["repos"]
            target = next((r for r in repos if r["id"] == int(repo_id)), None)
            if target is None:
                raise FactoryError(f"unknown repository {repo_id} in {project_id}")
            if len(repos) == 1:
                raise FactoryError(f"{project_id} needs at least one repository; add another before removing "
                                   f"{target['name']}")
            conn.execute(f"DELETE FROM {self.t('project_repo')} WHERE id = %s", (repo_id,))
            self._event(conn, "project", project_id, "repo_removed", actor.identity, payload={"repo": target["name"]})

    # backwards-compatible aliases (older templates / callers)
    def products(self) -> list[dict]:
        return self.projects()

    def product(self, product_id: str, conn: psycopg.Connection | None = None) -> dict:
        return self.project(product_id, conn)

    # ── user settings (REQ-FAC-111) ──────────────────────────────────────
    def selected_project(self, identity: str) -> str | None:
        with self.db.tx() as conn:
            row = conn.execute(f"SELECT project_id FROM {self.t('user_setting')} WHERE identity = %s",
                               (identity,)).fetchone()
        return row["project_id"] if row else None

    def select_project(self, identity: str, project_id: str | None) -> None:
        with self.db.tx() as conn:
            if project_id:
                self.project(project_id, conn)
            conn.execute(f"INSERT INTO {self.t('user_setting')} (identity, project_id) VALUES (%s, %s) "
                         "ON CONFLICT (identity) DO UPDATE SET project_id = EXCLUDED.project_id, updated_at = now()",
                         (identity, project_id or None))

    # ── requirements (REQ-FAC-001/002/081) ───────────────────────────────
    def requirements(self, product_id: str | None = None, status: str | None = None) -> list[dict]:
        """Latest version of every requirement, with lint warnings and the latest approved version."""
        q = (f"SELECT DISTINCT ON (r.id) r.*, (SELECT max(version) FROM {self.t('requirement')} a "
             f"WHERE a.id = r.id AND a.status = 'APPROVED') AS approved_version "
             f"FROM {self.t('requirement')} r WHERE (%(p)s::text IS NULL OR r.product_id = %(p)s) "
             "ORDER BY r.id, r.version DESC")
        with self.db.tx() as conn:
            rows = conn.execute(q, {"p": product_id}).fetchall()
        if status:
            rows = [r for r in rows if r["status"] == status]
        for r in rows:
            r["lint"] = lint(r)
        return rows

    def requirement_versions(self, req_id: str) -> list[dict]:
        with self.db.tx() as conn:
            rows = conn.execute(f"SELECT * FROM {self.t('requirement')} WHERE id = %s ORDER BY version DESC",
                                (req_id,)).fetchall()
        if not rows:
            raise FactoryError(f"unknown requirement {req_id}")
        for r in rows:
            r["lint"] = lint(r)
        return rows

    def next_requirement_id_for(self, conn: psycopg.Connection, project_id: str) -> str:
        """REQ-FAC-111 AC4: next id with the project's key (REQ-<KEY>-NNN)."""
        return self.next_requirement_id(conn, f"REQ-{self.project(project_id, conn)['key']}")

    def next_requirement_id(self, conn: psycopg.Connection, prefix: str = "REQ-FAC") -> str:
        row = conn.execute(
            f"SELECT max(substring(id from '[0-9]+$')::int) AS n FROM {self.t('requirement')} WHERE id LIKE %s",
            (f"{prefix}-%",)).fetchone()
        return f"{prefix}-{(row['n'] or 0) + 1:03d}"

    def save_requirement(self, actor: Actor, req: RequirementIn, product_id: str) -> tuple[str, int]:
        """Create (v1), update a DRAFT in place, or create a new DRAFT version of an APPROVED requirement."""
        with self.db.tx() as conn:
            self.product(product_id, conn)
            latest = conn.execute(
                f"SELECT * FROM {self.t('requirement')} WHERE id = %s ORDER BY version DESC LIMIT 1 FOR UPDATE",
                (req.id,)).fetchone()
            p = self._req_params(req, product_id, actor.identity)
            if latest is None:
                version, kind = 1, "created"
            elif latest["status"] == "DRAFT":
                version, kind = latest["version"], "draft_updated"
                conn.execute(f"DELETE FROM {self.t('requirement')} WHERE id = %s AND version = %s",
                             (req.id, version))
            elif latest["status"] in ("APPROVED", "SUPERSEDED"):
                version, kind = latest["version"] + 1, "new_version"
            else:
                raise FactoryError(f"{req.id} is {latest['status']} and cannot be edited")
            conn.execute(
                f"INSERT INTO {self.t('requirement')} (id, version, product_id, title, area, phase, risk_tier, "
                "description, acceptance_criteria, non_goals, constraints, required_verification, depends_on, "
                "source, status, author) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'DRAFT', %s)",
                (p[0], version, *p[1:]))
            self._event(conn, "requirement", req.id, kind, actor.identity, to_status="DRAFT",
                        payload={"version": version})
        return req.id, version

    def import_requirements(self, actor: Actor, yaml_text: str, product_id: str) -> list[tuple[str, int]]:
        _, reqs = parse_seed(yaml_text)
        return [self.save_requirement(actor, r, product_id) for r in reqs]

    def export_requirements(self, product_id: str) -> str:
        return dump_seed(product_id, self.requirements(product_id))

    def approve_requirement(self, actor: Actor, req_id: str, version: int, comment: str | None = None) -> list[str]:
        """Approve a DRAFT version; supersede older approved versions; mark pinned work orders STALE."""
        self._require_human(actor, "approving a requirement")
        with self.db.tx() as conn:
            row = conn.execute(f"SELECT * FROM {self.t('requirement')} WHERE id = %s AND version = %s FOR UPDATE",
                               (req_id, version)).fetchone()
            if not row:
                raise FactoryError(f"unknown requirement {ref(req_id, version)}")
            if row["status"] != "DRAFT":
                raise FactoryError(f"{ref(req_id, version)} is {row['status']}, only DRAFT versions can be approved")
            newer = conn.execute(f"SELECT 1 FROM {self.t('requirement')} WHERE id = %s AND version > %s",
                                 (req_id, version)).fetchone()
            if newer:
                raise FactoryError(f"a newer version of {req_id} exists; approve the latest version")
            conn.execute(f"UPDATE {self.t('requirement')} SET status = 'SUPERSEDED', updated_at = now() "
                         "WHERE id = %s AND status = 'APPROVED'", (req_id,))
            conn.execute(f"UPDATE {self.t('requirement')} SET status = 'APPROVED', approved_by = %s, "
                         "approved_at = now(), updated_at = now() WHERE id = %s AND version = %s",
                         (actor.identity, req_id, version))
            conn.execute(f"INSERT INTO {self.t('approval')} (subject_type, subject_id, subject_version, approver, "
                         "decision, comment) VALUES ('requirement', %s, %s, %s, 'approved', %s)",
                         (req_id, version, actor.identity, comment))
            self._event(conn, "requirement", req_id, "approved", actor.identity, "DRAFT", "APPROVED",
                        {"version": version})
            return self._impact_analysis(conn, req_id, version)

    def _impact_analysis(self, conn: psycopg.Connection, req_id: str, new_version: int) -> list[str]:
        """REQ-FAC-081: work orders pinned to an older version of req_id become STALE."""
        stale = []
        rows = conn.execute(
            f"SELECT * FROM {self.t('work_order')} WHERE status = ANY(%s) FOR UPDATE",
            ([s.value for s in STALEABLE],)).fetchall()
        for wo in rows:
            old = [r for r in wo["req_refs"] if parse_ref(r)[0] == req_id and parse_ref(r)[1] < new_version]
            if old:
                reason = f"{old[0]} superseded by {ref(req_id, new_version)}"
                self._transition(conn, wo, WO.STALE, CONTROLLER, {"reason": reason}, stale_reason=reason)
                stale.append(wo["id"])
        return stale

    # ── work items (REQ-FAC-010/011) ─────────────────────────────────────
    def create_work_item(self, actor: Actor, product_id: str, title: str, description: str = "",
                         labels: list[str] | None = None, req_ids: list[str] | None = None,
                         source: str = "manual", source_ref: str | None = None) -> str:
        labels = labels or []
        req_ids = [r.strip() for r in (req_ids or []) if r.strip()]
        with self.db.tx() as conn:
            self.product(product_id, conn)
            if source_ref:
                dup = conn.execute(f"SELECT id FROM {self.t('work_item')} WHERE source = %s AND source_ref = %s",
                                   (source, source_ref)).fetchone()
                if dup:
                    return dup["id"]
            tiers = []
            for rid in req_ids:
                row = conn.execute(f"SELECT risk_tier FROM {self.t('requirement')} WHERE id = %s "
                                   "ORDER BY version DESC LIMIT 1", (rid,)).fetchone()
                if not row:
                    raise FactoryError(f"unknown requirement {rid}")
                tiers.append(row["risk_tier"])
            risk = classify(title, description, labels, tiers)
            wi_id = self._next_id(conn, "WI")
            conn.execute(
                f"INSERT INTO {self.t('work_item')} (id, product_id, source, source_ref, title, description, labels, "
                "req_ids, risk_tier, risk_reasons, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (wi_id, product_id, source, source_ref, title, description, Jsonb(labels), Jsonb(req_ids),
                 risk.tier, Jsonb(risk.reasons), actor.identity))
            self._event(conn, "work_item", wi_id, "intake", actor.identity, to_status="OPEN",
                        payload={"risk_tier": risk.tier, "reasons": risk.reasons, "source": source})
        return wi_id

    def override_risk(self, actor: Actor, wi_id: str, tier: str, reason: str) -> None:
        self._require_human(actor, "overriding the risk tier")
        if tier not in RISK_ORDER:
            raise FactoryError(f"unknown risk tier {tier}")
        with self.db.tx() as conn:
            wi = self.work_item(wi_id, conn)
            conn.execute(f"UPDATE {self.t('work_item')} SET risk_tier = %s, risk_reasons = risk_reasons || %s, "
                         "updated_at = now() WHERE id = %s",
                         (tier, Jsonb([f"override by {actor.identity}: {reason}"]), wi_id))
            self._event(conn, "work_item", wi_id, "risk_override", actor.identity,
                        payload={"from": wi["risk_tier"], "to": tier, "reason": reason})

    def work_items(self, project_id: str | None = None) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('work_item')} WHERE (%(p)s::text IS NULL OR product_id = %(p)s) "
                                "ORDER BY created_at DESC", {"p": project_id}).fetchall()

    def work_item(self, wi_id: str, conn: psycopg.Connection | None = None) -> dict:
        if conn is None:
            with self.db.tx() as c:
                return self.work_item(wi_id, c)
        row = conn.execute(f"SELECT * FROM {self.t('work_item')} WHERE id = %s", (wi_id,)).fetchone()
        if not row:
            raise FactoryError(f"unknown work item {wi_id}")
        return row

    # ── work orders (REQ-FAC-020/023) ────────────────────────────────────
    def _pinned(self, conn: psycopg.Connection, req_ids: list[str]) -> list[dict]:
        out = []
        for rid in req_ids:
            row = conn.execute(f"SELECT * FROM {self.t('requirement')} WHERE id = %s AND status = 'APPROVED' "
                               "ORDER BY version DESC LIMIT 1", (rid,)).fetchone()
            if not row:
                raise FactoryError(f"{rid} has no APPROVED version; approve the requirement first")
            out.append(row)
        return out

    def _requirements_for_refs(self, conn: psycopg.Connection, refs: list[str]) -> list[dict]:
        out = []
        for r in refs:
            rid, ver = parse_ref(r)
            row = conn.execute(f"SELECT * FROM {self.t('requirement')} WHERE id = %s AND version = %s",
                               (rid, ver)).fetchone()
            if row:
                out.append(row)
        return out

    def _target_repos(self, conn: psycopg.Connection, project_id: str, names: list[str] | None) -> list[dict]:
        """REQ-FAC-110 AC4: the work order's target repositories (default: all of the project's)."""
        repos = self._repos(conn, project_id)
        if not repos:
            raise FactoryError(f"project {project_id} has no repository")
        if not names:
            return repos
        unknown = set(names) - {r["name"] for r in repos}
        if unknown:
            raise FactoryError(f"unknown repositories for {project_id}: {sorted(unknown)}")
        return [r for r in repos if r["name"] in names]

    def create_work_order(self, actor: Actor, wi_id: str, title: str | None = None,
                          repos: list[str] | None = None) -> str:
        with self.db.tx() as conn:
            wi = self.work_item(wi_id, conn)
            if wi["risk_tier"] != "small" and not wi["req_ids"]:
                raise FactoryError(f"{wi_id} is {wi['risk_tier']} risk: link at least one requirement "
                                   "(a change spec) before creating a work order")
            if not wi["req_ids"] and len((wi["description"] or "").strip()) < MIN_DESCRIPTION:
                raise FactoryError(f"{wi_id} has no linked requirement, so its description is the only spec: "
                                   f"describe the change (at least {MIN_DESCRIPTION} characters) before creating "
                                   "a work order")
            pinned = self._pinned(conn, wi["req_ids"])
            project = self.project(wi["product_id"], conn)
            targets = self._target_repos(conn, project["id"], repos)
            wo_id = self._next_id(conn, "WO")
            compiled = compile_work_order(work_order_id=wo_id, work_item=wi, project=project, repos=targets,
                                          requirements=pinned, risk_tier=wi["risk_tier"])
            conn.execute(
                f"INSERT INTO {self.t('work_order')} (id, work_item_id, product_id, title, req_refs, risk_tier, "
                "autonomy, spec, policies, policy_hash, prompt, status, branch, repos, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'DRAFT', %s, %s, %s)",
                (wo_id, wi_id, wi["product_id"], title or wi["title"], Jsonb(compiled.spec["requirements"]),
                 wi["risk_tier"], compiled.spec["autonomy"], Jsonb(compiled.spec), Jsonb(compiled.policies),
                 compiled.policy_hash, compiled.prompt, compiled.branch, Jsonb([r["name"] for r in targets]),
                 actor.identity))
            conn.execute(f"UPDATE {self.t('work_item')} SET status = 'PLANNED', updated_at = now() WHERE id = %s",
                         (wi_id,))
            self._event(conn, "work_order", wo_id, "created", actor.identity, to_status="DRAFT",
                        payload={"work_item": wi_id, "requirements": compiled.spec["requirements"]})
        return wo_id

    def work_orders(self, status: str | None = None, project_id: str | None = None) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('work_order')} WHERE (%(s)s::text IS NULL OR status = %(s)s)"
                                " AND (%(p)s::text IS NULL OR product_id = %(p)s) ORDER BY updated_at DESC",
                                {"s": status, "p": project_id}).fetchall()

    def work_order(self, wo_id: str, conn: psycopg.Connection | None = None, lock: bool = False) -> dict:
        if conn is None:
            with self.db.tx() as c:
                return self.work_order(wo_id, c)
        row = conn.execute(f"SELECT * FROM {self.t('work_order')} WHERE id = %s{' FOR UPDATE' if lock else ''}",
                           (wo_id,)).fetchone()
        if not row:
            raise FactoryError(f"unknown work order {wo_id}")
        row["next"] = next_statuses(row["status"])
        return row

    def _transition(self, conn: psycopg.Connection, wo: dict, to: WO, actor: str, payload: dict | None = None,
                    **fields) -> dict:
        """Single place where work-order status changes (state machine + optimistic lock + audit event)."""
        src = wo["status"]
        check_transition(src, to)
        if (WO(src), to) in HUMAN_ONLY and self.is_agent(actor):
            raise FactoryError(f"{src} → {to} needs a human")
        sets = ["status = %s", "version = version + 1", "updated_at = now()"]
        params: list = [to.value]
        for k, v in fields.items():
            sets.append(f"{k} = %s")
            params.append(Jsonb(v) if isinstance(v, (dict, list)) else v)
        params += [wo["id"], wo["version"]]
        cur = conn.execute(f"UPDATE {self.t('work_order')} SET {', '.join(sets)} WHERE id = %s AND version = %s "
                           "RETURNING *", params)
        row = cur.fetchone()
        if row is None:
            raise ConcurrencyError(f"{wo['id']} was changed concurrently; reload and retry")
        self._event(conn, "work_order", wo["id"], "transition", actor, src, to.value, payload or {})
        return row

    def approve_spec(self, actor: Actor, wo_id: str, comment: str | None = None) -> None:
        """DRAFT → SPEC_APPROVED (human) → COMPILED (controller), re-validating the pins."""
        self._require_human(actor, "approving a work-order spec")
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            reqs = self._requirements_for_refs(conn, wo["req_refs"])
            not_approved = [ref(r["id"], r["version"]) for r in reqs if r["status"] != "APPROVED"]
            if not_approved or len(reqs) != len(wo["req_refs"]):
                raise FactoryError(f"pinned requirement versions are no longer approved: {not_approved}; "
                                   "recompile the work order")
            wo = self._transition(conn, wo, WO.SPEC_APPROVED, actor.identity, {"comment": comment})
            conn.execute(f"INSERT INTO {self.t('approval')} (subject_type, subject_id, subject_version, approver, "
                         "decision, comment) VALUES ('work_order', %s, %s, %s, 'approved', %s)",
                         (wo_id, wo["revision"], actor.identity, comment))
            wi = self.work_item(wo["work_item_id"], conn)
            project = self.project(wo["product_id"], conn)
            targets = self._target_repos(conn, project["id"], wo["repos"])
            compiled = compile_work_order(work_order_id=wo_id, work_item=wi, project=project, repos=targets,
                                          requirements=reqs, risk_tier=wo["risk_tier"], revision=wo["revision"])
            self._transition(conn, wo, WO.COMPILED, CONTROLLER, {"policy_hash": compiled.policy_hash},
                             spec=compiled.spec, policies=compiled.policies, policy_hash=compiled.policy_hash,
                             prompt=compiled.prompt)
            conn.execute(f"INSERT INTO {self.t('budget')} (work_order_id, limit_usd) VALUES (%s, %s) "
                         "ON CONFLICT (work_order_id) DO UPDATE SET limit_usd = EXCLUDED.limit_usd",
                         (wo_id, compiled.spec.get("budget_usd") or 0))

    def recompile(self, actor: Actor, wo_id: str) -> None:
        """STALE → DRAFT with the latest approved versions (REQ-FAC-081 AC2)."""
        self._require_human(actor, "recompiling a stale work order")
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            if wo["status"] != WO.STALE:
                raise FactoryError("only STALE work orders can be recompiled")
            wi = self.work_item(wo["work_item_id"], conn)
            pinned = self._pinned(conn, wi["req_ids"])
            project = self.project(wo["product_id"], conn)
            targets = self._target_repos(conn, project["id"], wo["repos"])
            compiled = compile_work_order(work_order_id=wo_id, work_item=wi, project=project, repos=targets,
                                          requirements=pinned, risk_tier=wi["risk_tier"], revision=wo["revision"] + 1)
            self._transition(conn, wo, WO.DRAFT, actor.identity, {"revision": wo["revision"] + 1},
                             revision=wo["revision"] + 1, req_refs=compiled.spec["requirements"],
                             spec=compiled.spec, policies=compiled.policies, policy_hash=compiled.policy_hash,
                             prompt=compiled.prompt, stale_reason=None, session_id=None, pr_url=None, pr_number=None,
                             prs=[])

    def cancel(self, actor: Actor, wo_id: str, reason: str) -> None:
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            self._transition(conn, wo, WO.CANCELLED, actor.identity, {"reason": reason})

    def escalate(self, actor: Actor, wo_id: str, reason: str) -> None:
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            self._transition(conn, wo, WO.ESCALATED, actor.identity, {"reason": reason})

    def reset_for_redispatch(self, actor: Actor, wo_id: str, reason: str) -> None:
        """ESCALATED → COMPILED (human); abandons the active dispatch so a fresh session can start."""
        self._require_human(actor, "re-dispatching an escalated work order")
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            self._transition(conn, wo, WO.COMPILED, actor.identity, {"reason": reason}, session_id=None)
            conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'ABANDONED', updated_at = now() "
                         "WHERE work_order_id = %s AND status IN ('PENDING', 'ACTIVE', 'FAILED')", (wo_id,))

    # ── dispatch (REQ-FAC-030, REQ-FAC-022 AC3) ──────────────────────────
    def _dispatch_key(self, conn: psycopg.Connection, wo: dict) -> str:
        abandoned = conn.execute(f"SELECT count(*) AS n FROM {self.t('dispatch')} WHERE work_order_id = %s "
                                 "AND status = 'ABANDONED' AND role = 'builder'", (wo["id"],)).fetchone()["n"]
        return f"{wo['id']}:r{wo['revision']}:builder:{abandoned + 1}"

    def request_dispatch(self, actor: Actor, wo_id: str) -> dict:
        """Record a human's dispatch request; the dispatcher (reconcile job) executes it.

        This lets sessions be created by the dispatch identity (the job's run-as user or
        service principal) instead of the app's own service principal.
        """
        self._require_human(actor, "requesting a dispatch")
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            if wo["status"] != WO.COMPILED:
                raise FactoryError(f"{wo_id} is {wo['status']}; only COMPILED work orders can be dispatched")
            key = self._dispatch_key(conn, wo)
            d = conn.execute(
                f"INSERT INTO {self.t('dispatch')} (id, work_order_id, idempotency_key, status, attempts, created_by) "
                "VALUES (%s, %s, %s, 'REQUESTED', 0, %s) ON CONFLICT (idempotency_key) DO NOTHING RETURNING *",
                (self._next_id(conn, "DSP"), wo_id, key, actor.identity)).fetchone()
            if d is None:
                d = conn.execute(f"SELECT * FROM {self.t('dispatch')} WHERE idempotency_key = %s", (key,)).fetchone()
                if d["status"] == "FAILED":
                    d = conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'REQUESTED', updated_at = now() "
                                     "WHERE id = %s RETURNING *", (d["id"],)).fetchone()
            self._event(conn, "dispatch", d["id"], "requested", actor.identity, payload={"work_order": wo_id})
        return d

    def _dispatch_requested(self, wo_id: str) -> bool:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT 1 FROM {self.t('dispatch')} WHERE work_order_id = %s AND status = 'REQUESTED' "
                                "AND role = 'builder'",
                                (wo_id,)).fetchone() is not None

    def dispatch(self, actor: Actor, wo_id: str, omnigent: OmnigentAPI) -> dict:
        self._omnigent = omnigent
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            if wo["status"] != WO.COMPILED:
                active = conn.execute(f"SELECT * FROM {self.t('dispatch')} WHERE work_order_id = %s AND status IN "
                                      "('PENDING', 'ACTIVE') AND role = 'builder' ORDER BY created_at DESC LIMIT 1", (wo_id,)).fetchone()
                if active:
                    return active  # idempotent: already dispatched
                raise FactoryError(f"{wo_id} is {wo['status']}; only COMPILED work orders can be dispatched")
            key = self._dispatch_key(conn, wo)
            existing = conn.execute(f"SELECT * FROM {self.t('dispatch')} WHERE idempotency_key = %s FOR UPDATE",
                                    (key,)).fetchone()
            if existing and existing["status"] in ("PENDING", "ACTIVE"):
                return existing
            if existing:  # REQUESTED by a human, or FAILED before → claim/retry on the same idempotency key
                d = conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'PENDING', attempts = attempts + 1, "
                                 "error = NULL, updated_at = now() WHERE id = %s RETURNING *",
                                 (existing["id"],)).fetchone()
            else:
                d = conn.execute(
                    f"INSERT INTO {self.t('dispatch')} (id, work_order_id, idempotency_key, status, attempts, "
                    "created_by) VALUES (%s, %s, %s, 'PENDING', 1, %s) RETURNING *",
                    (self._next_id(conn, "DSP"), wo_id, key, actor.identity)).fetchone()
            project = self.project(wo["product_id"], conn)
            targets = self._target_repos(conn, project["id"], wo["repos"])
            self._event(conn, "dispatch", d["id"], "pending", actor.identity, payload={"work_order": wo_id,
                                                                                         "key": key})
        # Long-running external calls happen outside the transaction; the PENDING row is the claim.
        session = self._start_session(
            actor, d, wo, role="builder", agent=wo["spec"]["agent"], project=project,
            workspaces=[f"{r['repo_url']}#{r['default_branch']}" for r in targets],
            git_credential_id=next((r["git_credential_id"] for r in targets if r["git_credential_id"]), None),
            policies=wo["policies"], prompt=wo["prompt"])
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            self._transition(conn, wo, WO.DISPATCHED, actor.identity, {"session_id": session["id"],
                                                                       "dispatch": d["id"]}, session_id=session["id"])
            return conn.execute(f"SELECT * FROM {self.t('dispatch')} WHERE id = %s", (d["id"],)).fetchone()

    def _start_session(self, actor: Actor, d: dict, wo: dict, *, role: str, agent: dict, project: dict,
                       workspaces: list[str], git_credential_id: int | None, policies: list[dict],
                       prompt: str) -> dict:
        """Create the Omnigent sandbox session, attach policies, then send the first message (REQ-FAC-022 AC3)."""
        session_id: str | None = None
        try:
            session = self._omnigent.create_session(
                agent_id=BUILTIN_AGENTS.get(agent["agent"], agent["agent"]),
                title=wo["id"] if role == "builder" else f"{wo['id']} ({role})",
                repo_workspaces=workspaces,
                labels={"factory.work_order": wo["id"], "factory.revision": str(wo["revision"]),
                        "factory.policy_hash": wo["policy_hash"] or "", "factory.role": role,
                        "factory.branch": wo["branch"], "factory.project": project["id"]},
                project_id=project.get("omnigent_project_id") or self.s.omnigent_project_id,
                git_credential_id=git_credential_id,
                model=agent.get("model"),
                reasoning_effort=agent.get("reasoning_effort"),
            )
            session_id = session.get("id") or session.get("session_id")
            if not session_id:
                raise OmnigentError("Omnigent returned no session id")
            for pol in policies:
                self._omnigent.add_policy(session_id, pol)
            self._omnigent.send_message(session_id, prompt)
        except Exception as exc:
            with self.db.tx() as conn:
                conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'FAILED', error = %s, "
                             "omnigent_session_id = COALESCE(%s, omnigent_session_id), updated_at = now() "
                             "WHERE id = %s", (str(exc)[:2000], session_id, d["id"]))
                self._event(conn, "dispatch", d["id"], "failed", actor.identity, payload={"error": str(exc)[:500]})
            raise FactoryError(f"dispatch failed: {exc}") from exc
        with self.db.tx() as conn:
            conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'ACTIVE', omnigent_session_id = %s, "
                         "updated_at = now() WHERE id = %s", (session_id, d["id"]))
            conn.execute(
                f"INSERT INTO {self.t('agent_run')} (id, work_order_id, dispatch_id, omnigent_session_id, role, "
                "agent_id, agent_name, harness, model, run_as, status) VALUES (%s, %s, %s, %s, %s, %s, %s, "
                "%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                (f"RUN-{session_id}", wo["id"], d["id"], session_id, role, session.get("agent_id"),
                 session.get("agent_name") or agent["agent"], session.get("harness"), agent.get("model"),
                 f"omnigent-session:{session_id}", session.get("status") or "launching"))
            self._event(conn, "dispatch", d["id"], "active", actor.identity,
                        payload={"work_order": wo["id"], "session_id": session_id, "role": role})
        session["id"] = session_id
        return session

    # ── run monitor (REQ-FAC-031, REQ-FAC-110 AC6, REQ-FAC-091, REQ-FAC-051) ──
    def monitor(self, wo_id: str, omnigent: OmnigentAPI | None, actor: str = CONTROLLER) -> dict:
        wo = self.work_order(wo_id)
        if WO(wo["status"]) not in ACTIVE_RUN | {WO.VERIFIED, WO.APPROVED}:
            return {"work_order": wo_id, "status": wo["status"], "changed": False}
        notes: list[str] = []
        session = None
        om_prs: list[dict] = []
        if omnigent and wo["session_id"]:
            try:
                session = omnigent.get_session(wo["session_id"])
                om_prs = omnigent.pull_requests(wo["session_id"])
            except OmnigentError as exc:
                notes.append(f"omnigent: {exc}")
        reviews = self._reviewer_sessions(wo_id, omnigent, notes)
        project = self.project(wo["product_id"])
        with self.db.tx() as conn:
            targets = self._target_repos(conn, project["id"], wo["repos"])
        prs = self._find_prs(wo, targets, om_prs, notes)

        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            status = WO(wo["status"])
            if session is not None:
                conn.execute(f"UPDATE {self.t('agent_run')} SET status = %s, harness = COALESCE(harness, %s), "
                             "model = COALESCE(model, %s), updated_at = now() WHERE omnigent_session_id = %s",
                             (session.get("status"), session.get("harness"), session.get("llm_model"),
                              wo["session_id"]))
                conn.execute(f"UPDATE {self.t('dispatch')} SET sandbox_host_id = COALESCE(%s, sandbox_host_id), "
                             "session_cost_usd = COALESCE(%s, session_cost_usd) WHERE omnigent_session_id = %s",
                             (session.get("host_id"), session.get("total_cost_usd"), wo["session_id"]))
            for d_id, rs in reviews:
                conn.execute(f"UPDATE {self.t('dispatch')} SET session_cost_usd = COALESCE(%s, session_cost_usd) "
                             "WHERE id = %s", (rs.get("total_cost_usd"), d_id))
            spent, limit = self._update_budget(conn, wo_id)
            if status == WO.DISPATCHED and session and session.get("status") in ("running", "waiting"):
                wo = self._transition(conn, wo, WO.RUNNING, actor, {"session_status": session.get("status")})
                status = WO.RUNNING
            if prs:
                summary = [{k: p.get(k) for k in ("repo", "url", "number", "head_sha", "merged", "state", "draft")}
                           for p in prs]
                if status in (WO.DISPATCHED, WO.RUNNING):
                    wo = self._transition(conn, wo, WO.PR_OPEN, actor, {"prs": [p["url"] for p in prs]},
                                          pr_url=prs[0]["url"], pr_number=prs[0]["number"], prs=summary)
                    status = WO.PR_OPEN
                elif summary != wo["prs"]:
                    conn.execute(f"UPDATE {self.t('work_order')} SET prs = %s, updated_at = now() WHERE id = %s",
                                 (Jsonb(summary), wo_id))
                    wo["prs"] = summary
                for pr in prs:
                    self._collect_pr_evidence(conn, wo, pr, len(targets) > 1)
            for d_id, rs in reviews:
                self._record_agent_verdict(conn, wo, d_id, rs)
            # Escalation rules
            if limit and spent > limit and status in (WO.DISPATCHED, WO.RUNNING, WO.PR_OPEN, WO.BLOCKED_EVIDENCE):
                wo = self._transition(conn, wo, WO.ESCALATED, actor,
                                      {"reason": f"budget exceeded: {spent:.2f} > {limit:.2f} USD"})
                status = WO.ESCALATED
            if status in (WO.DISPATCHED, WO.RUNNING) and not prs and session is not None:
                reason = self._escalation_reason(wo, session)
                if reason:
                    wo = self._transition(conn, wo, WO.ESCALATED, actor, {"reason": reason})
                    status = WO.ESCALATED
            # Merged on GitHub: every target repository's PR is merged
            merged = {p["repo"] for p in prs if p.get("merged")}
            if (prs and merged >= {r["name"] for r in targets}
                    and status in (WO.PR_OPEN, WO.BLOCKED_EVIDENCE, WO.VERIFIED, WO.APPROVED)):
                flagged = status != WO.APPROVED
                wo = self._transition(conn, wo, WO.MERGED, actor, {"prs": [p["url"] for p in prs],
                                                                   "merged_without_factory_approval": flagged})
                status = WO.MERGED
                conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'DONE', updated_at = now() "
                             "WHERE work_order_id = %s AND status = 'ACTIVE'", (wo_id,))
            if status in (WO.PR_OPEN, WO.BLOCKED_EVIDENCE, WO.VERIFIED, WO.APPROVED):
                self._apply_gate(conn, wo, actor)
            wo = self.work_order(wo_id, conn)
        return {"work_order": wo_id, "status": wo["status"], "notes": notes,
                "session_status": (session or {}).get("status"), "pr": prs[0]["url"] if prs else None,
                "prs": [p["url"] for p in prs], "spent_usd": spent}

    def _update_budget(self, conn: psycopg.Connection, wo_id: str) -> tuple[float, float]:
        row = conn.execute(f"SELECT coalesce(sum(session_cost_usd), 0) AS s FROM {self.t('dispatch')} "
                           "WHERE work_order_id = %s", (wo_id,)).fetchone()
        b = conn.execute(f"UPDATE {self.t('budget')} SET spent_usd = %s, updated_at = now() WHERE work_order_id = %s "
                         "RETURNING limit_usd", (row["s"], wo_id)).fetchone()
        return float(row["s"]), float(b["limit_usd"]) if b else 0.0

    def _find_prs(self, wo: dict, targets: list[dict], om_prs: list[dict], notes: list[str]) -> list[dict]:
        """One PR per target repository: Omnigent-linked PR first, then GitHub lookup by branch."""
        known = {p["repo"]: p for p in (wo.get("prs") or [])}
        out = []
        for repo in targets:
            slug = "/".join(owner_repo(repo["repo_url"])).lower()
            number = (known.get(repo["name"]) or {}).get("number")
            url = (known.get(repo["name"]) or {}).get("url")
            for p in om_prs:  # Omnigent SessionPullRequest: url, repository, number, state, is_draft
                if p.get("url") and (p.get("repository") or "").lower().endswith(slug):
                    url, number = url or p["url"], number or p.get("number")
            gh = None
            if self.github is not None:
                try:
                    gh = self.github.get_pr(repo["repo_url"], int(number)) if number else \
                        self.github.find_pr(repo["repo_url"], wo["branch"])
                except Exception as exc:  # noqa: BLE001
                    notes.append(f"github {repo['name']}: {exc}")
            if gh:
                out.append({"repo": repo["name"], "repo_url": repo["repo_url"], "url": gh["html_url"],
                            "number": gh["number"], "merged": bool(gh.get("merged_at")), "state": gh.get("state"),
                            "draft": gh.get("draft"), "body": gh.get("body") or "",
                            "head_sha": (gh.get("head") or {}).get("sha")})
            elif url:
                out.append({"repo": repo["name"], "repo_url": repo["repo_url"], "url": url, "number": number,
                            "merged": False, "body": "", "head_sha": None})
        return out

    def _escalation_reason(self, wo: dict, session: dict) -> str | None:
        if session.get("status") == "failed":
            return "Omnigent session failed"
        updated = session.get("updated_at")
        age_min = (_now().timestamp() - float(updated)) / 60 if updated is not None else 0
        if session.get("status") == "idle" and age_min > self.s.idle_grace_minutes:
            return f"session idle for {int(age_min)} min without a PR"
        limit = (wo["spec"] or {}).get("max_session_minutes")
        started = wo["updated_at"]
        if limit and started and (_now() - started).total_seconds() / 60 > limit:
            return f"no PR within max_session_minutes={limit}"
        return None

    def _collect_pr_evidence(self, conn: psycopg.Connection, wo: dict, pr: dict, multi: bool) -> None:
        """Outputs the controller observes itself, per repository: pr, scope_check, unit_tests, report."""
        sha, repo = pr.get("head_sha"), pr["repo"]
        if sha:
            conn.execute(f"INSERT INTO {self.t('commit_link')} (sha, work_order_id, pr_number, pr_url, repo) "
                         "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                         (sha, wo["id"], pr["number"], pr["url"], repo))
        seen = {(e["type"], e["commit_sha"], e["repo"]) for e in conn.execute(
            f"SELECT type, commit_sha, repo FROM {self.t('evidence')} WHERE work_order_id = %s AND reported_by = %s",
            (wo["id"], CONTROLLER)).fetchall()}

        def add(etype: str, result: str, details: dict, commit: str | None = sha) -> None:
            if (etype, commit, repo) in seen:
                return
            conn.execute(f"INSERT INTO {self.t('evidence')} (work_order_id, type, result, commit_sha, ci_run_url, "
                         "details, reported_by, repo) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                         (wo["id"], etype, result, commit, pr["url"], Jsonb(details), CONTROLLER, repo))
            seen.add((etype, commit, repo))

        add("pr", "pass", {"number": pr["number"], "draft": pr.get("draft")}, commit=None)
        if not sha:
            return
        if "verification report" in (pr.get("body") or "").lower():
            add("verification_report", "pass", {"source": "PR body"})
        if self.github is not None:
            try:
                files = self.github.pr_files(pr["repo_url"], pr["number"])
                deny = wo["spec"]["paths"]["deny"] or list(GUARDRAIL_PATHS)
                denied = [f for f in files if any(fnmatch.fnmatch(f, g) for g in deny)]
                add("scope_check", "fail" if denied else "pass", {"files": len(files), "denied": denied})
                runs = self.github.check_runs(pr["repo_url"], sha)
                tests = [r for r in runs if "test" in (r.get("name") or "").lower()]
                if tests and all(r.get("status") == "completed" for r in tests):
                    ok = all(r.get("conclusion") in ("success", "neutral", "skipped") for r in tests)
                    add("unit_tests", "pass" if ok else "fail",
                        {"check_runs": [{"name": r["name"], "conclusion": r.get("conclusion")} for r in tests]})
            except Exception as exc:  # noqa: BLE001
                _log.warning("github evidence collection failed for %s/%s: %s", wo["id"], repo, exc)

    # ── reviewer agent (REQ-FAC-051) ─────────────────────────────────────
    def wants_agent_review(self, wo: dict) -> bool:
        return any(r.startswith("agent:") for r in (wo["spec"] or {}).get("reviewers", []))

    def dispatch_reviewer(self, wo_id: str, omnigent: OmnigentAPI, actor: Actor | None = None) -> dict | None:
        """One reviewer session per PR head commit, on a different model family than the builder."""
        actor = actor or Actor(RECONCILER)
        self._omnigent = omnigent
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            if WO(wo["status"]) not in (WO.PR_OPEN, WO.BLOCKED_EVIDENCE, WO.VERIFIED) or not wo["prs"]:
                return None
            if not self.wants_agent_review(wo):
                return None
            wi = self.work_item(wo["work_item_id"], conn)
            reqs = self._requirements_for_refs(conn, wo["req_refs"])
            builder = conn.execute(f"SELECT harness FROM {self.t('agent_run')} WHERE work_order_id = %s "
                                   "AND role = 'builder' ORDER BY started_at DESC LIMIT 1", (wo_id,)).fetchone()
            prompt, policies, agent = compile_review(spec=wo["spec"], work_item=wi, requirements=reqs, prs=wo["prs"])
            family = agent["agent"].split("-")[0]
            if builder and builder["harness"] and family in builder["harness"]:
                raise FactoryError(f"the reviewer ({agent['agent']}) must not use the builder's model family "
                                   f"({builder['harness']})")
            heads = "-".join((p.get("head_sha") or "none")[:8] for p in wo["prs"])
            key = f"{wo_id}:r{wo['revision']}:reviewer:{heads}"
            d = conn.execute(
                f"INSERT INTO {self.t('dispatch')} (id, work_order_id, role, idempotency_key, status, attempts, "
                "created_by) VALUES (%s, %s, 'reviewer', %s, 'PENDING', 1, %s) "
                "ON CONFLICT (idempotency_key) DO NOTHING RETURNING *",
                (self._next_id(conn, "DSP"), wo_id, key, actor.identity)).fetchone()
            if d is None:
                return None  # this head commit is already (being) reviewed
            project = self.project(wo["product_id"], conn)
            targets = {r["name"]: r for r in self._target_repos(conn, project["id"], wo["repos"])}
        workspaces = [f"{targets[p['repo']]['repo_url']}#{wo['branch']}" for p in wo["prs"] if p["repo"] in targets]
        return self._start_session(actor, d, wo, role="reviewer", agent=agent, project=project,
                                   workspaces=workspaces, git_credential_id=next(
                                       (t["git_credential_id"] for t in targets.values() if t["git_credential_id"]),
                                       None), policies=policies, prompt=prompt)

    def _reviewer_sessions(self, wo_id: str, omnigent: OmnigentAPI | None, notes: list[str]) -> list[tuple[str, dict]]:
        if omnigent is None:
            return []
        with self.db.tx() as conn:
            rows = conn.execute(f"SELECT id, omnigent_session_id FROM {self.t('dispatch')} WHERE work_order_id = %s "
                                "AND role = 'reviewer' AND status = 'ACTIVE' AND omnigent_session_id IS NOT NULL",
                                (wo_id,)).fetchall()
        out = []
        for r in rows:
            try:
                out.append((r["id"], omnigent.get_session(r["omnigent_session_id"])))
            except OmnigentError as exc:
                notes.append(f"reviewer session: {exc}")
        return out

    def _record_agent_verdict(self, conn: psycopg.Connection, wo: dict, dispatch_id: str, session: dict) -> None:
        """When the reviewer session is done, store its VERDICT line as an agent review decision."""
        if session.get("status") not in ("idle", "failed"):
            return
        verdict = parse_verdict(last_assistant_text(session))
        sid = session.get("id")
        if verdict:
            conn.execute(f"INSERT INTO {self.t('review_decision')} (work_order_id, pr_number, reviewer, reviewer_kind, "
                         "verdict, comment) VALUES (%s, %s, %s, 'agent', %s, %s)",
                         (wo["id"], wo["pr_number"], f"agent:reviewer:{sid}", verdict,
                          (last_assistant_text(session) or "")[-2000:]))
            self._event(conn, "work_order", wo["id"], "review", f"agent:reviewer:{sid}",
                        payload={"verdict": verdict, "kind": "agent", "session_id": sid})
        conn.execute(f"UPDATE {self.t('dispatch')} SET status = %s, error = %s, updated_at = now() WHERE id = %s",
                     ("DONE" if verdict else "FAILED", None if verdict else "reviewer ended without a VERDICT line",
                      dispatch_id))
        conn.execute(f"UPDATE {self.t('agent_run')} SET status = %s, ended_at = now() WHERE omnigent_session_id = %s",
                     (session.get("status"), sid))

    # ── evidence & gate (REQ-FAC-040/041) ────────────────────────────────
    def record_evidence(self, actor: Actor, wo_id: str, items: list[dict]) -> dict:
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            for it in items:
                rref = it.get("requirement_ref")
                if rref and rref not in wo["req_refs"]:
                    raise FactoryError(f"{rref} is not pinned in {wo_id} (pinned: {wo['req_refs']})")
                if it.get("result") not in ("pass", "fail"):
                    raise FactoryError("result must be 'pass' or 'fail'")
                if not it.get("type"):
                    raise FactoryError("evidence type is required")
                repo = it.get("repo") or None
                if repo and repo not in (wo["repos"] or []):
                    raise FactoryError(f"{repo} is not a target repository of {wo_id} (targets: {wo['repos']})")
                conn.execute(
                    f"INSERT INTO {self.t('evidence')} (work_order_id, requirement_ref, type, result, commit_sha, "
                    "ci_run_url, artifact_path, details, reported_by, repo) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (wo_id, rref, it["type"], it["result"], it.get("commit_sha"), it.get("ci_run_url"),
                     it.get("artifact_path"), Jsonb(it.get("details") or {}), actor.identity, repo))
                if it.get("commit_sha"):
                    conn.execute(f"INSERT INTO {self.t('commit_link')} (sha, work_order_id, pr_number, pr_url, repo) "
                                 "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                                 (it["commit_sha"], wo_id, wo["pr_number"], wo["pr_url"], repo))
            self._event(conn, "work_order", wo_id, "evidence", actor.identity, payload={"count": len(items)})
            result = self._apply_gate(conn, wo, actor.identity)
        return result

    def gate(self, wo_id: str, conn: psycopg.Connection | None = None) -> gate_mod.GateResult:
        if conn is None:
            with self.db.tx() as c:
                return self.gate(wo_id, c)
        wo = self.work_order(wo_id, conn)
        reqs = self._requirements_for_refs(conn, wo["req_refs"])
        evidence = conn.execute(f"SELECT * FROM {self.t('evidence')} WHERE work_order_id = %s", (wo_id,)).fetchall()
        reviews = conn.execute(f"SELECT * FROM {self.t('review_decision')} WHERE work_order_id = %s",
                               (wo_id,)).fetchall()
        authors = {r["run_as"] for r in conn.execute(
            f"SELECT run_as FROM {self.t('agent_run')} WHERE work_order_id = %s AND role = 'builder'",
            (wo_id,)).fetchall() if r["run_as"]}
        return gate_mod.evaluate(wo["spec"], reqs, evidence, reviews, authors)

    def _apply_gate(self, conn: psycopg.Connection, wo: dict, actor: str) -> dict:
        wo = self.work_order(wo["id"], conn, lock=True)
        res = self.gate(wo["id"], conn)
        status = WO(wo["status"])
        if status in (WO.PR_OPEN, WO.BLOCKED_EVIDENCE) and res.evidence_ok:
            self._transition(conn, wo, WO.VERIFIED, CONTROLLER, {"gate": res.as_dict()})
        elif status == WO.PR_OPEN and not res.evidence_ok or status in (WO.VERIFIED, WO.APPROVED) and not res.evidence_ok:
            self._transition(conn, wo, WO.BLOCKED_EVIDENCE, CONTROLLER, {"missing": res.missing})
        return res.as_dict()

    # ── review & release (REQ-FAC-050/060) ───────────────────────────────
    def record_review(self, actor: Actor, wo_id: str, verdict: str, comment: str | None = None,
                      reviewer_kind: str = "human") -> dict:
        if verdict not in ("approve", "request_changes"):
            raise FactoryError("verdict must be 'approve' or 'request_changes'")
        if reviewer_kind == "human" and self.is_agent(actor.identity):
            raise FactoryError(f"{actor.identity} is an agent identity and cannot record a human review")
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            authors = {r["run_as"] for r in conn.execute(
                f"SELECT run_as FROM {self.t('agent_run')} WHERE work_order_id = %s AND role = 'builder'",
                (wo_id,)).fetchall()}
            if actor.identity in authors:
                raise FactoryError("the authoring identity cannot review its own work")
            conn.execute(f"INSERT INTO {self.t('review_decision')} (work_order_id, pr_number, reviewer, reviewer_kind, "
                         "verdict, comment) VALUES (%s, %s, %s, %s, %s, %s)",
                         (wo_id, wo["pr_number"], actor.identity, reviewer_kind, verdict, comment))
            self._event(conn, "work_order", wo_id, "review", actor.identity,
                        payload={"verdict": verdict, "kind": reviewer_kind})
            res = self.gate(wo_id, conn)
            if (wo["status"] == WO.VERIFIED and reviewer_kind == "human" and verdict == "approve"
                    and res.merge_ready):
                self._transition(conn, wo, WO.APPROVED, actor.identity, {"gate": res.as_dict()})
        return res.as_dict()

    def mark_merged(self, actor: Actor, wo_id: str) -> None:
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            self._transition(conn, wo, WO.MERGED, actor.identity,
                             {"manual": True, "merged_without_factory_approval": wo["status"] != WO.APPROVED})

    def release(self, actor: Actor, wo_id: str, comment: str | None = None) -> None:
        self._require_human(actor, "releasing")
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            self._transition(conn, wo, WO.RELEASED, actor.identity, {"comment": comment})
            conn.execute(f"INSERT INTO {self.t('approval')} (subject_type, subject_id, subject_version, approver, "
                         "decision, comment) VALUES ('release', %s, %s, %s, 'approved', %s)",
                         (wo_id, wo["revision"], actor.identity, comment))
            conn.execute(f"UPDATE {self.t('work_item')} SET status = 'DONE', updated_at = now() WHERE id = %s",
                         (wo["work_item_id"],))

    # ── GitHub issue intake (REQ-FAC-012) ────────────────────────────────
    INTAKE_LABEL = "factory"

    def project_for_repo(self, repo_url: str) -> str | None:
        try:
            slug = "/".join(owner_repo(repo_url)).lower()
        except ValueError:
            return None
        with self.db.tx() as conn:
            for r in conn.execute(f"SELECT project_id, repo_url FROM {self.t('project_repo')}").fetchall():
                try:
                    if "/".join(owner_repo(r["repo_url"])).lower() == slug:
                        return r["project_id"]
                except ValueError:
                    continue
        return None

    def intake_github_issue(self, issue: dict, repo_url: str) -> str | None:
        """Create a work item from a GitHub issue labelled 'factory' (idempotent per issue URL).

        The issue text is untrusted input: it becomes the work-item description and is fenced as
        data in the agent prompt; it never changes rules, risk floors or policies.
        """
        labels = [lb["name"] if isinstance(lb, dict) else str(lb) for lb in issue.get("labels") or []]
        if self.INTAKE_LABEL not in labels or "pull_request" in issue or issue.get("state") == "closed":
            return None
        project_id = self.project_for_repo(repo_url)
        if project_id is None:
            return None
        login = (issue.get("user") or {}).get("login") or "unknown"
        return self.create_work_item(
            Actor(f"github:{login}"), project_id, (issue.get("title") or "untitled issue")[:200],
            issue.get("body") or "", labels=[lb for lb in labels if lb != self.INTAKE_LABEL],
            source="github", source_ref=issue.get("html_url"))

    def poll_github_issues(self) -> list[str]:
        """Webhook-free intake: open issues labelled 'factory' on every project repository."""
        if self.github is None or not hasattr(self.github, "list_issues"):
            return []
        created = []
        with self.db.tx() as conn:
            repos = conn.execute(f"SELECT repo_url FROM {self.t('project_repo')}").fetchall()
        for r in repos:
            try:
                for issue in self.github.list_issues(r["repo_url"], self.INTAKE_LABEL):
                    wi = self.intake_github_issue(issue, r["repo_url"])
                    if wi:
                        created.append(wi)
            except Exception as exc:  # noqa: BLE001
                _log.warning("issue intake failed for %s: %s", r["repo_url"], exc)
        return sorted(set(created))

    # ── reconciliation (REQ-FAC-080) ─────────────────────────────────────
    def reconcile(self, omnigent: OmnigentAPI | None, actor: Actor | None = None) -> dict:
        actor = actor or Actor(RECONCILER)
        report: dict = {"monitored": [], "dispatched": [], "reviewers": [], "intake": [], "errors": []}
        report["intake"] = self.poll_github_issues()
        for wo in self.work_orders():
            st = WO(wo["status"])
            try:
                if st in ACTIVE_RUN | {WO.VERIFIED, WO.APPROVED}:
                    res = self.monitor(wo["id"], omnigent, actor=RECONCILER)
                    report["monitored"].append(res)
                    if (omnigent is not None and res.get("session_status") != "running"
                            and res["status"] in ("PR_OPEN", "BLOCKED_EVIDENCE", "VERIFIED")
                            and self.dispatch_reviewer(wo["id"], omnigent, actor)):
                        report["reviewers"].append(wo["id"])
                elif st == WO.COMPILED and omnigent is not None and (
                        (wo["spec"] or {}).get("auto_dispatch") or self._dispatch_requested(wo["id"])):
                    self.dispatch(actor, wo["id"], omnigent)
                    report["dispatched"].append(wo["id"])
            except Exception as exc:  # noqa: BLE001 — one bad work order must not stop the loop
                report["errors"].append({"work_order": wo["id"], "error": str(exc)[:500]})
        with self.db.tx() as conn:
            self._event(conn, "factory", "reconcile", "reconciled", actor.identity,
                        payload={k: len(v) for k, v in report.items()})
        return report

    # ── read-only requirements access for agents (REQ-FAC-100) ───────────
    def agent_work_order(self, wo_id: str) -> dict:
        wo = self.work_order(wo_id)
        with self.db.tx() as conn:
            reqs = self._requirements_for_refs(conn, wo["req_refs"])
        return {"work_order": wo_id, "status": wo["status"], "branch": wo["branch"], "spec": wo["spec"],
                "requirements": [self._public_req(r) for r in reqs]}

    def agent_requirement(self, wo_id: str, req_id: str) -> dict:
        """Only the version pinned in the work order is visible (AC1)."""
        wo = self.work_order(wo_id)
        pinned = [r for r in wo["req_refs"] if parse_ref(r)[0] == req_id]
        if not pinned:
            raise FactoryError(f"{req_id} is not pinned in {wo_id}")
        with self.db.tx() as conn:
            return self._public_req(self._requirements_for_refs(conn, pinned)[0])

    @staticmethod
    def _public_req(r: dict) -> dict:
        keys = ("id", "version", "title", "risk_tier", "description", "acceptance_criteria", "non_goals",
                "constraints", "required_verification", "status")
        return {k: r.get(k) for k in keys}

    # ── metrics (REQ-FAC-101) ────────────────────────────────────────────
    def metrics(self, project_id: str | None = None) -> dict:
        with self.db.tx() as conn:
            p = {"p": project_id}
            scope = "(%(p)s::text IS NULL OR wo.product_id = %(p)s)"
            wos = conn.execute(f"SELECT wo.*, b.limit_usd, b.spent_usd FROM {self.t('work_order')} wo LEFT JOIN "
                               f"{self.t('budget')} b ON b.work_order_id = wo.id WHERE {scope}", p).fetchall()
            dispatched = {r["subject_id"] for r in conn.execute(
                f"SELECT DISTINCT subject_id FROM {self.t('event')} WHERE subject_type = 'work_order' AND "
                "to_status = 'DISPATCHED' AND (%(p)s::text IS NULL OR project_id = %(p)s)", p).fetchall()}
            escalations = conn.execute(
                f"SELECT count(*) AS n FROM {self.t('event')} WHERE subject_type = 'work_order' AND "
                "to_status = 'ESCALATED' AND (%(p)s::text IS NULL OR project_id = %(p)s)", p).fetchone()["n"]
            changes = conn.execute(
                f"SELECT count(*) AS n FROM {self.t('review_decision')} rd JOIN {self.t('work_order')} wo "
                f"ON wo.id = rd.work_order_id WHERE rd.verdict = 'request_changes' AND {scope}", p).fetchone()["n"]
            approved = conn.execute(
                f"SELECT id, version, title, risk_tier FROM {self.t('requirement')} WHERE status = 'APPROVED' "
                "AND (%(p)s::text IS NULL OR product_id = %(p)s) ORDER BY id", p).fetchall()
            passed = {r["requirement_ref"] for r in conn.execute(
                f"SELECT DISTINCT requirement_ref FROM {self.t('evidence')} WHERE result = 'pass' "
                "AND requirement_ref IS NOT NULL").fetchall()}
        merged = [w for w in wos if w["status"] in ("MERGED", "RELEASED")]
        cost: dict[str, float] = {}
        for w in wos:
            refs = w["req_refs"] or []
            spent = float(w["spent_usd"] or 0)
            for r in refs:
                rid = parse_ref(r)[0]
                cost[rid] = cost.get(rid, 0.0) + spent / len(refs)
        per_item: dict[str, int] = {}
        for w in wos:
            per_item[w["work_item_id"]] = per_item.get(w["work_item_id"], 0) + w["revision"]
        return {
            "work_orders": len(wos),
            "dispatched": len(dispatched),
            "merged": len(merged),
            "merge_rate": round(len([w for w in merged if w["id"] in dispatched]) / len(dispatched), 3)
            if dispatched else None,
            "avg_revisions_per_work_item": round(sum(per_item.values()) / len(per_item), 2) if per_item else None,
            "escalations": escalations,
            "change_requests": changes,
            "total_spent_usd": round(sum(float(w["spent_usd"] or 0) for w in wos), 2),
            "cost_per_requirement": {k: round(v, 2) for k, v in sorted(cost.items())},
            "requirements_without_evidence": [r for r in approved if ref(r["id"], r["version"]) not in passed],
        }

    # ── read models ───────────────────────────────────────────────────────
    def events(self, subject_type: str | None = None, subject_id: str | None = None, limit: int = 50,
               project_id: str | None = None) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(
                f"SELECT * FROM {self.t('event')} WHERE (%(t)s::text IS NULL OR subject_type = %(t)s) AND "
                "(%(i)s::text IS NULL OR subject_id = %(i)s) AND (%(p)s::text IS NULL OR project_id = %(p)s) "
                "ORDER BY id DESC LIMIT %(l)s",
                {"t": subject_type, "i": subject_id, "l": limit, "p": project_id}).fetchall()

    def work_order_detail(self, wo_id: str) -> dict:
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn)
            q = lambda sql: conn.execute(sql, (wo_id,)).fetchall()
            return {
                "work_order": wo,
                "work_item": self.work_item(wo["work_item_id"], conn),
                "requirements": self._requirements_for_refs(conn, wo["req_refs"]),
                "dispatches": q(f"SELECT * FROM {self.t('dispatch')} WHERE work_order_id = %s ORDER BY created_at"),
                "runs": q(f"SELECT * FROM {self.t('agent_run')} WHERE work_order_id = %s ORDER BY started_at"),
                "evidence": q(f"SELECT * FROM {self.t('evidence')} WHERE work_order_id = %s ORDER BY ts DESC, id DESC"),
                "reviews": q(f"SELECT * FROM {self.t('review_decision')} WHERE work_order_id = %s ORDER BY ts"),
                "commits": q(f"SELECT * FROM {self.t('commit_link')} WHERE work_order_id = %s ORDER BY ts"),
                "approvals": conn.execute(f"SELECT * FROM {self.t('approval')} WHERE subject_id = %s ORDER BY ts",
                                          (wo_id,)).fetchall(),
                "events": q(f"SELECT * FROM {self.t('event')} WHERE subject_id = %s ORDER BY id DESC"),
                "gate": self.gate(wo_id, conn).as_dict(),
            }

    def traceability(self, req_id: str) -> dict:
        """REQ-FAC-071: requirement → versions, approvals, work orders, runs, PRs, evidence, reviews."""
        versions = self.requirement_versions(req_id)
        with self.db.tx() as conn:
            wos = conn.execute(
                f"SELECT * FROM {self.t('work_order')} WHERE EXISTS (SELECT 1 FROM jsonb_array_elements_text(req_refs) "
                "x WHERE x LIKE %s) ORDER BY created_at", (f"{req_id}@v%",)).fetchall()
            ids = [w["id"] for w in wos]
            many = lambda sql: conn.execute(sql, (ids,)).fetchall() if ids else []
            return {
                "versions": versions,
                "approvals": conn.execute(f"SELECT * FROM {self.t('approval')} WHERE subject_type = 'requirement' "
                                          "AND subject_id = %s ORDER BY ts", (req_id,)).fetchall(),
                "work_orders": wos,
                "runs": many(f"SELECT * FROM {self.t('agent_run')} WHERE work_order_id = ANY(%s)"),
                "evidence": [e for e in many(f"SELECT * FROM {self.t('evidence')} WHERE work_order_id = ANY(%s) "
                                             "ORDER BY ts DESC") if (e["requirement_ref"] or "").startswith(req_id + "@")
                             or e["requirement_ref"] is None],
                "reviews": many(f"SELECT * FROM {self.t('review_decision')} WHERE work_order_id = ANY(%s)"),
            }

    def dashboard(self, project_id: str | None = None) -> dict:
        p = {"p": project_id}
        with self.db.tx() as conn:
            by_status = {r["status"]: r["n"] for r in conn.execute(
                f"SELECT status, count(*) AS n FROM {self.t('work_order')} WHERE (%(p)s::text IS NULL OR "
                "product_id = %(p)s) GROUP BY status", p).fetchall()}
            req_status = {r["status"]: r["n"] for r in conn.execute(
                f"SELECT status, count(*) AS n FROM (SELECT DISTINCT ON (id) id, status FROM {self.t('requirement')} "
                "WHERE (%(p)s::text IS NULL OR product_id = %(p)s) ORDER BY id, version DESC) x GROUP BY status",
                p).fetchall()}
        return {"work_orders_by_status": by_status, "requirements_by_status": req_status}
