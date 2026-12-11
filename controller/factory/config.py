"""Runtime settings, read once from the environment (app.yaml / job params)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Omnigent built-in native Claude Code agent (omnigent.db.utils.builtin_agent_id("claude-native-ui")).
CLAUDE_NATIVE_AGENT_ID = "58a1bc5bf0bba6d31ceeb7661f8d751c"
CODEX_NATIVE_AGENT_ID = "16a06503889b0c3034496821afd41b9e"
BUILTIN_AGENTS = {
    "claude-native-ui": CLAUDE_NATIVE_AGENT_ID,
    "codex-native-ui": CODEX_NATIVE_AGENT_ID,
}


def _csv(name: str) -> list[str]:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


def _int_or_none(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else None


@dataclass(frozen=True)
class Settings:
    # Lakebase
    pg_url: str | None = None                 # local/test override, e.g. postgresql://…
    db_schema: str = "factory"
    lakebase_endpoint: str | None = None      # projects/<p>/branches/<b>/endpoints/<e>
    # Omnigent
    databricks_host: str | None = None
    omnigent_url: str | None = None
    omnigent_project_id: str | None = None
    dispatch_auth: str = "job"                # job (reconcile job identity) | app (SP) | user (OBO)
    # Factory
    self_product_id: str = "software-factory"
    self_repo_url: str = "https://github.com/z8leo/software-factory"
    self_default_branch: str = "main"
    git_credential_id: int | None = None
    agent_identities: list[str] = field(default_factory=list)
    db_grant_roles: list[str] = field(default_factory=list)  # Postgres roles granted DML on the schema
    app_url: str | None = None
    uc_schema: str = "supertelco_us_east_2_catalog.software_factory"
    idle_grace_minutes: int = 20
    seed_on_start: bool = True
    seed_path: str | None = None              # default: specs/factory/requirements.yaml
    local_user: str = "local-dev@localhost"

    @property
    def omnigent_base(self) -> str | None:
        if self.omnigent_url:
            return self.omnigent_url.rstrip("/")
        if self.databricks_host:
            return f"{_https(self.databricks_host)}/api/2.0/omnigent"
        return None


def _https(host: str) -> str:
    host = host.rstrip("/")
    return host if host.startswith("http") else f"https://{host}"


def load_settings() -> Settings:
    return Settings(
        pg_url=os.getenv("FACTORY_PG_URL") or None,
        db_schema=os.getenv("FACTORY_DB_SCHEMA", "factory"),
        lakebase_endpoint=os.getenv("LAKEBASE_ENDPOINT") or os.getenv("FACTORY_LAKEBASE_ENDPOINT") or None,
        databricks_host=os.getenv("DATABRICKS_HOST") or None,
        omnigent_url=os.getenv("FACTORY_OMNIGENT_URL") or None,
        omnigent_project_id=os.getenv("FACTORY_OMNIGENT_PROJECT_ID") or None,
        dispatch_auth=os.getenv("FACTORY_DISPATCH_AUTH", "job"),
        self_product_id=os.getenv("FACTORY_SELF_PRODUCT_ID", "software-factory"),
        self_repo_url=os.getenv("FACTORY_SELF_REPO_URL", "https://github.com/z8leo/software-factory"),
        self_default_branch=os.getenv("FACTORY_SELF_DEFAULT_BRANCH", "main"),
        git_credential_id=_int_or_none("FACTORY_GIT_CREDENTIAL_ID"),
        agent_identities=_csv("FACTORY_AGENT_IDENTITIES"),
        db_grant_roles=_csv("FACTORY_DB_GRANT_ROLES"),
        app_url=os.getenv("FACTORY_APP_URL") or None,
        uc_schema=os.getenv("FACTORY_UC_SCHEMA", "supertelco_us_east_2_catalog.software_factory"),
        idle_grace_minutes=int(os.getenv("FACTORY_IDLE_GRACE_MINUTES", "20")),
        seed_on_start=os.getenv("FACTORY_SEED_ON_START", "true").lower() == "true",
        seed_path=os.getenv("FACTORY_SEED_PATH") or None,
        local_user=os.getenv("FACTORY_LOCAL_USER", "local-dev@localhost"),
    )
