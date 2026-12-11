"""Post per-requirement test evidence from a JUnit report to the factory (REQ-FAC-040/042).

Used by CI on wo/* branches (and runnable locally):

    pytest --junitxml=junit.xml
    python scripts/post_evidence.py --junit junit.xml --branch wo/WO-2026-0001 --sha $GITHUB_SHA \
        --app-url https://software-factory-<id>.aws.databricksapps.com --run-url $RUN_URL

Tests declare the requirement they prove with @pytest.mark.req("REQ-FAC-xxx"); tests/conftest.py
records that as a JUnit property. A requirement passes when all of its tests passed.
Auth: Databricks unified auth (DATABRICKS_HOST + DATABRICKS_CLIENT_ID/SECRET for a service principal
with CAN_USE on the app, or a local CLI profile).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict

import httpx


def per_requirement(junit_path: str) -> dict[str, dict]:
    results: dict[str, dict] = defaultdict(lambda: {"passed": 0, "failed": 0, "tests": []})
    for case in ET.parse(junit_path).getroot().iter("testcase"):
        reqs = [p.get("value") for p in case.iter("property") if p.get("name") == "req"]
        failed = any(case.find(tag) is not None for tag in ("failure", "error"))
        skipped = case.find("skipped") is not None
        for r in reqs:
            if skipped:
                continue
            results[r]["failed" if failed else "passed"] += 1
            results[r]["tests"].append(f"{case.get('classname')}::{case.get('name')}")
    return dict(results)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--junit", required=True)
    ap.add_argument("--branch", required=True)
    ap.add_argument("--sha", required=True)
    ap.add_argument("--app-url", required=True)
    ap.add_argument("--run-url")
    ap.add_argument("--type", default="unit_test")
    args = ap.parse_args()

    m = re.search(r"wo/(WO-\d{4}-\d{4,})", args.branch)
    if not m:
        print(f"{args.branch} is not a work-order branch; nothing to post")
        return 0
    wo_id = m.group(1)
    from databricks.sdk.core import Config

    headers = Config().authenticate()
    base = args.app_url.rstrip("/")
    wo = httpx.get(f"{base}/api/work-orders/{wo_id}", headers=headers, timeout=30).raise_for_status().json()
    pinned = {r.split("@")[0]: r for r in wo["work_order"]["req_refs"]}
    results = per_requirement(args.junit)
    items = []
    for rid, ref in pinned.items():
        res = results.get(rid)
        if not res:
            print(f"warning: no tests marked for {rid}; the gate will report it missing")
            continue
        items.append({"requirement_ref": ref, "type": args.type, "result": "fail" if res["failed"] else "pass",
                      "commit_sha": args.sha, "ci_run_url": args.run_url,
                      "details": {"passed": res["passed"], "failed": res["failed"], "tests": res["tests"][:50]}})
    if not items:
        return 0
    gate = httpx.post(f"{base}/api/work-orders/{wo_id}/evidence", json={"items": items}, headers=headers,
                      timeout=30).raise_for_status().json()
    print(json.dumps(gate, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
