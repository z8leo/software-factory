"""Runtime settings, read once from the environment (bundle app config)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Omnigent built-in native agents (omnigent.db.utils.builtin_agent_id(<name>)).
BUILTIN_AGENTS = {
    "claude-native-ui": "58a1bc5bf0bba6d31ceeb7661f8d751c",
    "codex-native-ui": "16a06503889b0c3034496821afd41b9e",
}


def _csv(name: str) -> list[str]:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


@dataclass(frozen=True)
class Settings:
    pg_url: str | None = None                 # local/test override; otherwise the Lakebase app resource
    db_schema: str = "sdlc"
    lakebase_endpoint: str | None = None
    databricks_host: str | None = None
    omnigent_url: str | None = None
    omnigent_project_id: str | None = None    # default Omnigent project for sessions
    self_project_id: str = "software-factory"
    self_repo_url: str = "https://github.com/z8leo/software-factory"
    self_default_branch: str = "main"
    github_secret_scope: str = "software-factory"
    github_secret_key: str = "github-token"
    tick_seconds: int = 30                    # in-app orchestration loop interval
    idle_grace_minutes: int = 30              # build session idle this long without a PR → blocked
    release_workflow: str = "release"         # GitHub Actions workflow name that releases on main
    db_grant_roles: list[str] = field(default_factory=list)
    scheduler: bool = True

    @property
    def omnigent_base(self) -> str | None:
        if self.omnigent_url:
            return self.omnigent_url.rstrip("/")
        if self.databricks_host:
            host = self.databricks_host.rstrip("/")
            return f"{host if host.startswith('http') else 'https://' + host}/api/2.0/omnigent"
        return None


def load_settings() -> Settings:
    return Settings(
        pg_url=os.getenv("FACTORY_PG_URL") or None,
        db_schema=os.getenv("FACTORY_DB_SCHEMA", "sdlc"),
        lakebase_endpoint=os.getenv("LAKEBASE_ENDPOINT") or os.getenv("FACTORY_LAKEBASE_ENDPOINT") or None,
        databricks_host=os.getenv("DATABRICKS_HOST") or None,
        omnigent_url=os.getenv("FACTORY_OMNIGENT_URL") or None,
        omnigent_project_id=os.getenv("FACTORY_OMNIGENT_PROJECT_ID") or None,
        self_project_id=os.getenv("FACTORY_SELF_PROJECT_ID", "software-factory"),
        self_repo_url=os.getenv("FACTORY_SELF_REPO_URL", "https://github.com/z8leo/software-factory"),
        self_default_branch=os.getenv("FACTORY_SELF_DEFAULT_BRANCH", "main"),
        github_secret_scope=os.getenv("FACTORY_GITHUB_SECRET_SCOPE", "software-factory"),
        github_secret_key=os.getenv("FACTORY_GITHUB_SECRET_KEY", "github-token"),
        tick_seconds=int(os.getenv("FACTORY_TICK_SECONDS", "30")),
        idle_grace_minutes=int(os.getenv("FACTORY_IDLE_GRACE_MINUTES", "30")),
        release_workflow=os.getenv("FACTORY_RELEASE_WORKFLOW", "release"),
        db_grant_roles=_csv("FACTORY_DB_GRANT_ROLES"),
        scheduler=os.getenv("FACTORY_SCHEDULER", "true").lower() == "true",
    )
