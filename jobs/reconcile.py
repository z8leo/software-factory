"""Reconciliation loop (concept §8.3, REQ-FAC-080) — runs as a scheduled Lakeflow Job.

Compares desired and actual state and repairs it through the same controller
code the app uses: monitors in-flight work orders (session status, PRs,
evidence, gate) and dispatches COMPILED work orders whose policy set allows
auto-dispatch. Idempotent: running it twice has the same effect as once.

Runs as the job's identity; Lakebase access needs that role in
FACTORY_DB_GRANT_ROLES of the app (or project-owner rights).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _repo_root() -> Path:
    try:
        return Path(__file__).resolve().parents[1]
    except NameError:  # executed via exec() in some runtimes
        return Path(os.getcwd()).resolve().parent


sys.path.insert(0, str(_repo_root()))

from controller.factory.config import load_settings
from controller.factory.db import Database
from controller.factory.github import GitHubClient
from controller.factory.omnigent import OmnigentClient
from controller.factory.service import Factory


def _lakebase_env(endpoint: str, database: str):
    """Resolve PG* connection settings for the job identity (the app gets them injected).

    Do not export DATABRICKS_HOST here: in a job runtime that switches the SDK away from
    the runtime's native credentials.
    """
    from databricks.sdk import WorkspaceClient

    w = WorkspaceClient()
    ep = w.postgres.get_endpoint(name=endpoint)
    os.environ.setdefault("PGHOST", ep.status.hosts.host)
    os.environ.setdefault("PGDATABASE", database)
    os.environ.setdefault("PGUSER", w.current_user.me().user_name)
    os.environ["FACTORY_LAKEBASE_ENDPOINT"] = endpoint
    os.environ.setdefault("FACTORY_OMNIGENT_URL", f"{w.config.host.rstrip('/')}/api/2.0/omnigent")
    return w


def main(argv: list[str] | None = None) -> dict:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lakebase-endpoint", default="projects/software-factory/branches/production/endpoints/primary")
    ap.add_argument("--database", default="databricks_postgres")
    ap.add_argument("--schema", default="factory")
    ap.add_argument("--omnigent-project-id", default="")
    args, _ = ap.parse_known_args(argv)

    w = _lakebase_env(args.lakebase_endpoint, args.database)
    os.environ["FACTORY_DB_SCHEMA"] = args.schema
    os.environ["FACTORY_SEED_ON_START"] = "false"
    if args.omnigent_project_id:
        os.environ["FACTORY_OMNIGENT_PROJECT_ID"] = args.omnigent_project_id
    settings = load_settings()

    cfg = w.config
    omnigent = OmnigentClient(settings.omnigent_base, lambda: cfg.authenticate()["Authorization"].split(" ", 1)[1])
    probe = omnigent.probe()
    print(json.dumps({"omnigent_probe": probe}))
    db = Database(settings)
    try:
        report = Factory(settings, db, github=GitHubClient()).reconcile(omnigent if probe["ok"] else None)
        report["omnigent_probe"] = probe
    finally:
        db.close()
    print(json.dumps(report, indent=2, default=str))
    return report


if __name__ == "__main__":
    main(sys.argv[1:])
