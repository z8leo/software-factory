"""Omnigent CEL policies compiled from policies/guardrails.yaml, evaluated with the engine Omnigent uses."""

import celpy
import pytest
from celpy.adapter import json_to_cel

from controller.factory.policies import COST_HANDLER, build_policies

W = "/home/sandbox-agent/workspace/software-factory"


def verdict(pols, event):
    env = celpy.Environment()
    for p in pols:
        if "expression" not in p:
            continue
        out = env.program(env.compile(p["expression"])).evaluate({"event": json_to_cel(event)})
        if out is not None and "result" in out and str(out["result"]) == "DENY":
            return "DENY"
    return "ALLOW"


def write(path, tool="Write"):
    return {"type": "tool_call", "target": "", "data": {"name": tool, "arguments": {"file_path": path}}}


def bash(cmd):
    return {"type": "tool_call", "target": "", "data": {"name": "Bash", "arguments": {"command": cmd}}}


REQ = build_policies("requirements", "CH-2026-0001", ["software-factory"], ["main"])
BUILD = build_policies("build", "CH-2026-0001", ["software-factory"], ["main"])


@pytest.mark.parametrize("path,req,build", [
    (f"{W}/specs/CH-2026-0001/requirements.md", "ALLOW", "DENY"),
    (f"{W}/specs/CH-2026-0002/requirements.md", "DENY", "DENY"),
    (f"{W}/controller/app.py", "DENY", "ALLOW"),
    (f"{W}/AGENTS.md", "DENY", "DENY"),
    (f"{W}/.github/workflows/release.yml", "DENY", "DENY"),
    (f"{W}/policies/guardrails.yaml", "DENY", "DENY"),
    ("/tmp/notes.md", "ALLOW", "ALLOW"),
])
def test_paths(path, req, build):
    assert verdict(REQ, write(path)) == req and verdict(BUILD, write(path, "Edit")) == build


@pytest.mark.parametrize("cmd,req,build", [
    ("git push -u origin change/CH-2026-0001", "ALLOW", "ALLOW"),
    ("git push origin main", "DENY", "DENY"),
    ("git push --force", "DENY", "DENY"),
    ("gh pr create --title x", "DENY", "ALLOW"),
    ("gh pr merge 3", "DENY", "DENY"),
    ("databricks bundle deploy", "DENY", "DENY"),
    ("echo x > specs/CH-2026-0001/requirements.md", "ALLOW", "DENY"),
    ("rm -rf .github", "DENY", "DENY"),
    ("pytest -q", "ALLOW", "ALLOW"),
])
def test_commands(cmd, req, build):
    assert verdict(REQ, bash(cmd)) == req and verdict(BUILD, bash(cmd)) == build


def test_budgets_and_other_events():
    assert [p["factory_params"]["max_cost_usd"] for p in REQ + BUILD if p["handler"] == COST_HANDLER] == [5.0, 25.0]
    assert verdict(BUILD, {"type": "request", "target": None, "data": "hi"}) == "ALLOW"
    multi = build_policies("build", "CH-1", ["app", "infra"], ["main", "develop"])
    assert verdict(multi, write("/w/infra/.github/x.yml")) == "DENY"
    assert verdict(multi, bash("git push origin develop")) == "DENY"
