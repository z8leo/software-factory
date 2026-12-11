"""Factory controller operations (concept §8.2). The only writer of control-plane state.

Every public method is deterministic given the database state and the
responses of Omnigent/GitHub; no LLM decides anything here (concept §8.5).
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import logging
from dataclasses import dataclass
from pathlib import Path

import psycopg
import psycopg.sql
from psycopg.types.json import Jsonb

from . import gate as gate_mod
from . import migrations
from .compiler import GUARDRAIL_PATHS, compile_work_order
from .config import BUILTIN_AGENTS, REPO_ROOT, Settings
from .db import Database
from .github import GitHubAPI
from .omnigent import OmnigentAPI, OmnigentError
from .requirements import RISK_ORDER, RequirementIn, dump_seed, lint, parse_ref, parse_seed, ref
from .risk import classify
from .states import ACTIVE_RUN, HUMAN_ONLY, STALEABLE, WO, check_transition, next_statuses

_log = logging.getLogger(__name__)

CONTROLLER = "factory-controller"
RECONCILER = "factory-reconciler"
SEED_PATH = REPO_ROOT / "specs" / "factory" / "requirements.yaml"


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

    def _event(self, conn: psycopg.Connection, subject_type: str, subject_id: str, kind: str, actor: str,
               from_status: str | None = None, to_status: str | None = None, payload: dict | None = None) -> None:
        conn.execute(
            f"INSERT INTO {self.t('event')} (subject_type, subject_id, kind, from_status, to_status, actor, payload) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (subject_type, subject_id, kind, from_status, to_status, actor, Jsonb(payload or {})))

    # ── bootstrap (REQ-FAC-003, REQ-FAC-092) ─────────────────────────────
    def bootstrap(self) -> dict:
        with self.db.pool.connection() as conn:
            applied = migrations.apply(conn, self.schema)
        granted = self._grant_roles()
        with self.db.tx() as conn:
            self._ensure_self_product(conn)
            seeded = self._seed(conn, SEED_PATH) if self.s.seed_on_start and SEED_PATH.exists() else []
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

    def _ensure_self_product(self, conn: psycopg.Connection) -> None:
        cur = conn.execute(
            f"INSERT INTO {self.t('product')} (id, name, repo_url, default_branch, git_credential_id, created_by) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
            (self.s.self_product_id, "Software Factory (self)", self.s.self_repo_url, self.s.self_default_branch,
             self.s.git_credential_id, CONTROLLER))
        if cur.rowcount:
            self._event(conn, "product", self.s.self_product_id, "registered", CONTROLLER,
                        payload={"repo_url": self.s.self_repo_url})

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
                self._req_params(r, product, f"seed:{path.relative_to(REPO_ROOT)}"))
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

    # ── products ──────────────────────────────────────────────────────────
    def products(self) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('product')} ORDER BY id").fetchall()

    def product(self, product_id: str, conn: psycopg.Connection | None = None) -> dict:
        if conn is None:
            with self.db.tx() as c:
                return self.product(product_id, c)
        row = conn.execute(f"SELECT * FROM {self.t('product')} WHERE id = %s", (product_id,)).fetchone()
        if not row:
            raise FactoryError(f"unknown product {product_id}")
        return row

    def upsert_product(self, actor: Actor, product_id: str, name: str, repo_url: str, default_branch: str,
                       git_credential_id: int | None) -> None:
        self._require_human(actor, "changing a product")
        with self.db.tx() as conn:
            conn.execute(
                f"INSERT INTO {self.t('product')} (id, name, repo_url, default_branch, git_credential_id, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, "
                "repo_url = EXCLUDED.repo_url, default_branch = EXCLUDED.default_branch, "
                "git_credential_id = EXCLUDED.git_credential_id",
                (product_id, name, repo_url, default_branch, git_credential_id, actor.identity))
            self._event(conn, "product", product_id, "updated", actor.identity,
                        payload={"repo_url": repo_url, "default_branch": default_branch,
                                 "git_credential_id": git_credential_id})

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

    def work_items(self) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('work_item')} ORDER BY created_at DESC").fetchall()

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

    def create_work_order(self, actor: Actor, wi_id: str, title: str | None = None) -> str:
        with self.db.tx() as conn:
            wi = self.work_item(wi_id, conn)
            if wi["risk_tier"] != "small" and not wi["req_ids"]:
                raise FactoryError(f"{wi_id} is {wi['risk_tier']} risk: link at least one requirement "
                                   "(a change spec) before creating a work order")
            pinned = self._pinned(conn, wi["req_ids"])
            product = self.product(wi["product_id"], conn)
            wo_id = self._next_id(conn, "WO")
            compiled = compile_work_order(work_order_id=wo_id, work_item=wi, product=product,
                                          requirements=pinned, risk_tier=wi["risk_tier"])
            conn.execute(
                f"INSERT INTO {self.t('work_order')} (id, work_item_id, product_id, title, req_refs, risk_tier, "
                "autonomy, spec, policies, policy_hash, prompt, status, branch, created_by) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'DRAFT', %s, %s)",
                (wo_id, wi_id, wi["product_id"], title or wi["title"], Jsonb(compiled.spec["requirements"]),
                 wi["risk_tier"], compiled.spec["autonomy"], Jsonb(compiled.spec), Jsonb(compiled.policies),
                 compiled.policy_hash, compiled.prompt, compiled.branch, actor.identity))
            conn.execute(f"UPDATE {self.t('work_item')} SET status = 'PLANNED', updated_at = now() WHERE id = %s",
                         (wi_id,))
            self._event(conn, "work_order", wo_id, "created", actor.identity, to_status="DRAFT",
                        payload={"work_item": wi_id, "requirements": compiled.spec["requirements"]})
        return wo_id

    def work_orders(self, status: str | None = None) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(f"SELECT * FROM {self.t('work_order')} WHERE (%(s)s::text IS NULL OR status = %(s)s)"
                                " ORDER BY updated_at DESC", {"s": status}).fetchall()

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
            product = self.product(wo["product_id"], conn)
            compiled = compile_work_order(work_order_id=wo_id, work_item=wi, product=product, requirements=reqs,
                                          risk_tier=wo["risk_tier"], revision=wo["revision"])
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
            product = self.product(wo["product_id"], conn)
            compiled = compile_work_order(work_order_id=wo_id, work_item=wi, product=product, requirements=pinned,
                                          risk_tier=wi["risk_tier"], revision=wo["revision"] + 1)
            self._transition(conn, wo, WO.DRAFT, actor.identity, {"revision": wo["revision"] + 1},
                             revision=wo["revision"] + 1, req_refs=compiled.spec["requirements"],
                             spec=compiled.spec, policies=compiled.policies, policy_hash=compiled.policy_hash,
                             prompt=compiled.prompt, stale_reason=None, session_id=None, pr_url=None, pr_number=None)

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
                                 "AND status = 'ABANDONED'", (wo["id"],)).fetchone()["n"]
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
            return conn.execute(f"SELECT 1 FROM {self.t('dispatch')} WHERE work_order_id = %s AND status = 'REQUESTED'",
                                (wo_id,)).fetchone() is not None

    def dispatch(self, actor: Actor, wo_id: str, omnigent: OmnigentAPI) -> dict:
        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            if wo["status"] != WO.COMPILED:
                active = conn.execute(f"SELECT * FROM {self.t('dispatch')} WHERE work_order_id = %s AND status IN "
                                      "('PENDING', 'ACTIVE') ORDER BY created_at DESC LIMIT 1", (wo_id,)).fetchone()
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
            product = self.product(wo["product_id"], conn)
            self._event(conn, "dispatch", d["id"], "pending", actor.identity, payload={"work_order": wo_id,
                                                                                         "key": key})
        # Long-running external calls happen outside the transaction; the PENDING row is the claim.
        spec = wo["spec"]
        agent = spec["agent"]
        session_id: str | None = None
        try:
            session = omnigent.create_session(
                agent_id=BUILTIN_AGENTS.get(agent["agent"], agent["agent"]),
                title=wo_id,
                repo_workspace=f"{product['repo_url']}#{product['default_branch']}",
                labels={"factory.work_order": wo_id, "factory.revision": str(wo["revision"]),
                        "factory.policy_hash": wo["policy_hash"] or "", "factory.role": "builder",
                        "factory.branch": wo["branch"]},
                project_id=self.s.omnigent_project_id,
                git_credential_id=product.get("git_credential_id"),
                model=agent.get("model"),
                reasoning_effort=agent.get("reasoning_effort"),
            )
            session_id = session.get("id") or session.get("session_id")
            if not session_id:
                raise OmnigentError("Omnigent returned no session id")
            for pol in wo["policies"]:
                omnigent.add_cel_policy(session_id, pol["name"], pol["expression"], pol["reason"])
            omnigent.send_message(session_id, wo["prompt"])
        except Exception as exc:
            with self.db.tx() as conn:
                conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'FAILED', error = %s, "
                             "omnigent_session_id = COALESCE(%s, omnigent_session_id), updated_at = now() "
                             "WHERE id = %s",
                             (str(exc)[:2000], session_id, d["id"]))
                self._event(conn, "dispatch", d["id"], "failed", actor.identity, payload={"error": str(exc)[:500]})
            raise FactoryError(f"dispatch failed: {exc}") from exc
        with self.db.tx() as conn:
            d = conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'ACTIVE', omnigent_session_id = %s, "
                             "updated_at = now() WHERE id = %s RETURNING *", (session_id, d["id"])).fetchone()
            conn.execute(
                f"INSERT INTO {self.t('agent_run')} (id, work_order_id, dispatch_id, omnigent_session_id, role, "
                "agent_id, agent_name, harness, model, run_as, status) VALUES (%s, %s, %s, %s, 'builder', %s, %s, "
                "%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                (f"RUN-{session_id}", wo_id, d["id"], session_id, session.get("agent_id"),
                 session.get("agent_name") or agent["agent"], session.get("harness"), agent.get("model"),
                 f"omnigent-session:{session_id}", session.get("status") or "launching"))
            wo = self.work_order(wo_id, conn, lock=True)
            self._transition(conn, wo, WO.DISPATCHED, actor.identity, {"session_id": session_id,
                                                                       "dispatch": d["id"]}, session_id=session_id)
        return d

    # ── run monitor (REQ-FAC-031) ────────────────────────────────────────
    def monitor(self, wo_id: str, omnigent: OmnigentAPI | None, actor: str = CONTROLLER) -> dict:
        wo = self.work_order(wo_id)
        if WO(wo["status"]) not in ACTIVE_RUN | {WO.VERIFIED, WO.APPROVED}:
            return {"work_order": wo_id, "status": wo["status"], "changed": False}
        notes: list[str] = []
        session = None
        prs: list[dict] = []
        if omnigent and wo["session_id"]:
            try:
                session = omnigent.get_session(wo["session_id"])
                prs = omnigent.pull_requests(wo["session_id"])
            except OmnigentError as exc:
                notes.append(f"omnigent: {exc}")
        pr = self._find_pr(wo, prs, notes)
        product = self.product(wo["product_id"])

        with self.db.tx() as conn:
            wo = self.work_order(wo_id, conn, lock=True)
            status = WO(wo["status"])
            if session is not None:
                conn.execute(f"UPDATE {self.t('agent_run')} SET status = %s, harness = COALESCE(harness, %s), "
                             "updated_at = now() WHERE omnigent_session_id = %s",
                             (session.get("status"), session.get("harness"), wo["session_id"]))
                if session.get("host_id"):
                    conn.execute(f"UPDATE {self.t('dispatch')} SET sandbox_host_id = %s WHERE omnigent_session_id = %s",
                                 (session["host_id"], wo["session_id"]))
            if status == WO.DISPATCHED and session and session.get("status") in ("running", "waiting"):
                wo = self._transition(conn, wo, WO.RUNNING, actor, {"session_status": session.get("status")})
                status = WO.RUNNING
            if pr and status in (WO.DISPATCHED, WO.RUNNING):
                wo = self._transition(conn, wo, WO.PR_OPEN, actor, {"pr": pr["url"]},
                                      pr_url=pr["url"], pr_number=pr["number"])
                status = WO.PR_OPEN
            if pr:
                self._collect_pr_evidence(conn, wo, pr, product)
            # Escalation rules
            if status in (WO.DISPATCHED, WO.RUNNING) and not pr and session is not None:
                reason = self._escalation_reason(wo, session)
                if reason:
                    wo = self._transition(conn, wo, WO.ESCALATED, actor, {"reason": reason})
                    status = WO.ESCALATED
            # Merged on GitHub
            if pr and pr.get("merged") and status in (WO.PR_OPEN, WO.BLOCKED_EVIDENCE, WO.VERIFIED, WO.APPROVED):
                flagged = status != WO.APPROVED
                wo = self._transition(conn, wo, WO.MERGED, actor, {"pr": pr["url"], "merged_without_factory_approval":
                                                                   flagged})
                status = WO.MERGED
                conn.execute(f"UPDATE {self.t('dispatch')} SET status = 'DONE', updated_at = now() "
                             "WHERE work_order_id = %s AND status = 'ACTIVE'", (wo_id,))
            if status in (WO.PR_OPEN, WO.BLOCKED_EVIDENCE, WO.VERIFIED, WO.APPROVED):
                self._apply_gate(conn, wo, actor)
            wo = self.work_order(wo_id, conn)
        return {"work_order": wo_id, "status": wo["status"], "notes": notes,
                "session_status": (session or {}).get("status"), "pr": (pr or {}).get("url")}

    def _find_pr(self, wo: dict, prs: list[dict], notes: list[str]) -> dict | None:
        """PR for the work order: Omnigent-linked PR first, then GitHub lookup by branch."""
        product = self.product(wo["product_id"])
        number = wo.get("pr_number")
        url = wo.get("pr_url")
        repo = "/".join(product["repo_url"].rstrip("/").split("/")[-2:]).removesuffix(".git").lower()
        for p in prs:  # Omnigent SessionPullRequest: url, repository, number, state, is_draft
            if p.get("url") and (p.get("repository") or "").lower().endswith(repo):
                url = url or p["url"]
                number = number or p.get("number")
        if self.github is None:
            return {"url": url, "number": number, "merged": False, "body": "", "head_sha": None} if url else None
        try:
            gh = self.github.get_pr(product["repo_url"], int(number)) if number else \
                self.github.find_pr(product["repo_url"], wo["branch"])
        except Exception as exc:  # noqa: BLE001
            notes.append(f"github: {exc}")
            gh = None
        if not gh:
            return {"url": url, "number": number, "merged": False, "body": "", "head_sha": None} if url else None
        return {"url": gh["html_url"], "number": gh["number"], "merged": bool(gh.get("merged_at")),
                "state": gh.get("state"), "draft": gh.get("draft"), "body": gh.get("body") or "",
                "head_sha": (gh.get("head") or {}).get("sha"), "head_branch": (gh.get("head") or {}).get("ref")}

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

    def _collect_pr_evidence(self, conn: psycopg.Connection, wo: dict, pr: dict, product: dict) -> None:
        """Work-order level outputs the controller can observe itself (pr, scope_check, unit_tests, report)."""
        sha = pr.get("head_sha")
        if sha:
            conn.execute(f"INSERT INTO {self.t('commit_link')} (sha, work_order_id, pr_number, pr_url) "
                         "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING", (sha, wo["id"], pr["number"], pr["url"]))
        seen = {(e["type"], e["commit_sha"]) for e in conn.execute(
            f"SELECT type, commit_sha FROM {self.t('evidence')} WHERE work_order_id = %s AND reported_by = %s",
            (wo["id"], CONTROLLER)).fetchall()}

        def add(etype: str, result: str, details: dict, commit: str | None = sha) -> None:
            if (etype, commit) in seen:
                return
            conn.execute(f"INSERT INTO {self.t('evidence')} (work_order_id, type, result, commit_sha, ci_run_url, "
                         "details, reported_by) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                         (wo["id"], etype, result, commit, pr["url"], Jsonb(details), CONTROLLER))
            seen.add((etype, commit))

        add("pr", "pass", {"number": pr["number"], "draft": pr.get("draft")}, commit=None)
        if not sha:
            return
        if "verification report" in (pr.get("body") or "").lower():
            add("verification_report", "pass", {"source": "PR body"})
        if self.github is not None:
            try:
                files = self.github.pr_files(product["repo_url"], pr["number"])
                deny = wo["spec"]["paths"]["deny"] or list(GUARDRAIL_PATHS)
                denied = [f for f in files if any(fnmatch.fnmatch(f, g) for g in deny)]
                add("scope_check", "fail" if denied else "pass", {"files": len(files), "denied": denied})
                runs = self.github.check_runs(product["repo_url"], sha)
                tests = [r for r in runs if "test" in (r.get("name") or "").lower()]
                if tests and all(r.get("status") == "completed" for r in tests):
                    ok = all(r.get("conclusion") in ("success", "neutral", "skipped") for r in tests)
                    add("unit_tests", "pass" if ok else "fail",
                        {"check_runs": [{"name": r["name"], "conclusion": r.get("conclusion")} for r in tests]})
            except Exception as exc:  # noqa: BLE001
                _log.warning("github evidence collection failed for %s: %s", wo["id"], exc)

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
                conn.execute(
                    f"INSERT INTO {self.t('evidence')} (work_order_id, requirement_ref, type, result, commit_sha, "
                    "ci_run_url, artifact_path, details, reported_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (wo_id, rref, it["type"], it["result"], it.get("commit_sha"), it.get("ci_run_url"),
                     it.get("artifact_path"), Jsonb(it.get("details") or {}), actor.identity))
                if it.get("commit_sha"):
                    conn.execute(f"INSERT INTO {self.t('commit_link')} (sha, work_order_id, pr_number, pr_url) "
                                 "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                                 (it["commit_sha"], wo_id, wo["pr_number"], wo["pr_url"]))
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
            f"SELECT run_as FROM {self.t('agent_run')} WHERE work_order_id = %s", (wo_id,)).fetchall() if r["run_as"]}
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
                f"SELECT run_as FROM {self.t('agent_run')} WHERE work_order_id = %s", (wo_id,)).fetchall()}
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

    # ── reconciliation (REQ-FAC-080) ─────────────────────────────────────
    def reconcile(self, omnigent: OmnigentAPI | None, actor: Actor | None = None) -> dict:
        actor = actor or Actor(RECONCILER)
        report: dict = {"monitored": [], "dispatched": [], "errors": []}
        for wo in self.work_orders():
            st = WO(wo["status"])
            try:
                if st in ACTIVE_RUN | {WO.VERIFIED, WO.APPROVED}:
                    report["monitored"].append(self.monitor(wo["id"], omnigent, actor=RECONCILER))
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

    # ── read models ───────────────────────────────────────────────────────
    def events(self, subject_type: str | None = None, subject_id: str | None = None, limit: int = 50) -> list[dict]:
        with self.db.tx() as conn:
            return conn.execute(
                f"SELECT * FROM {self.t('event')} WHERE (%(t)s::text IS NULL OR subject_type = %(t)s) AND "
                "(%(i)s::text IS NULL OR subject_id = %(i)s) ORDER BY id DESC LIMIT %(l)s",
                {"t": subject_type, "i": subject_id, "l": limit}).fetchall()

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

    def dashboard(self) -> dict:
        with self.db.tx() as conn:
            by_status = {r["status"]: r["n"] for r in conn.execute(
                f"SELECT status, count(*) AS n FROM {self.t('work_order')} GROUP BY status").fetchall()}
            req_status = {r["status"]: r["n"] for r in conn.execute(
                f"SELECT status, count(*) AS n FROM (SELECT DISTINCT ON (id) id, status FROM {self.t('requirement')} "
                "ORDER BY id, version DESC) x GROUP BY status").fetchall()}
        return {"work_orders_by_status": by_status, "requirements_by_status": req_status}
