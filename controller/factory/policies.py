"""Compile policies/guardrails.yaml + agents/*.yaml into Omnigent session policies and first messages.

Pure and deterministic. CEL policies are evaluated by Omnigent on every native tool call of the
agent (Claude Code PreToolUse hook): writes to denied paths, merges, force pushes, pushes to a default
branch and deploys are denied; a cost-budget policy caps spend per session.
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path

import yaml

from .config import REPO_ROOT

CEL_HANDLER = "omnigent.policies.builtins.cel.cel_policy"
COST_HANDLER = "omnigent.policies.builtins.cost.cost_budget"
# Native write tools and the argument naming the file.
_WRITE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}


@cache
def load_yaml(rel: str, root: str = str(REPO_ROOT)) -> dict:
    return yaml.safe_load((Path(root) / rel).read_text())


def glob_to_regex(glob: str) -> str:
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return "".join(out)


def repo_dir_name(repo_url: str) -> str:
    return repo_url.rstrip("/").split("#")[0].rsplit("/", 1)[-1].removesuffix(".git")


def paths_regex(dirs: list[str], globs: list[str]) -> str:
    """Regex matching an absolute path inside any cloned repo dir against any glob."""
    return f"/(?:{'|'.join(re.escape(d) for d in dirs)})/(?:{'|'.join(glob_to_regex(g) for g in globs)})$"


def _shell_glob(g: str) -> str:
    """Glob as it may appear in a shell command: ``dir/**`` also matches the bare directory name."""
    g = g.removeprefix("**/")
    if g.endswith("/**"):
        return glob_to_regex(g[:-3]) + r"(?:/|\b|$)"
    return glob_to_regex(g)


def _lit(v: str) -> str:
    return json.dumps(v)  # JSON string escaping is valid CEL


def _cel(name: str, expression: str) -> dict:
    return {"name": name, "handler": CEL_HANDLER, "expression": expression, "reason": "software-factory policy"}


def role_paths(role: str, change_id: str, root: str = str(REPO_ROOT)) -> tuple[list[str], list[str]]:
    g = load_yaml("policies/guardrails.yaml", root)
    r = g["roles"][role]
    allow = [p.format(change_id=change_id) for p in r["allow"]]
    deny = list(dict.fromkeys([*g["guardrail_paths"], *(p.format(change_id=change_id) for p in r["deny"])]))
    return allow, deny


def build_policies(role: str, change_id: str, repo_dirs: list[str], default_branches: list[str],
                   root: str = str(REPO_ROOT)) -> list[dict]:
    allow, deny = role_paths(role, change_id, root)
    budget = load_yaml("policies/guardrails.yaml", root)["roles"][role].get("budget_usd")
    names = ", ".join(_lit(t) for t in _WRITE_TOOLS)
    is_write = f'event.type == "tool_call" && event.data.name in [{names}]'
    path = "(" + " : ".join(f'event.data.name == {_lit(t)} ? event.data.arguments.{a}'
                            for t, a in _WRITE_TOOLS.items()) + ' : "")'
    in_repo = _lit(f"/(?:{'|'.join(re.escape(d) for d in repo_dirs)})/")
    cmd = "string(event.data.arguments.command)"
    is_bash = 'event.type == "tool_call" && event.data.name == "Bash"'
    pols = [_cel("factory_deny_paths",
                 f"{is_write} && {path}.matches({_lit(paths_regex(repo_dirs, deny))}) "
                 f'? {{"result": "DENY", "reason": {_lit(f"{change_id}: this path is protected for the {role} agent")}}} : null')]
    if allow != ["**"]:
        pols.append(_cel("factory_allow_paths",
                         f"{is_write} && {path}.matches({in_repo}) && !{path}.matches({_lit(paths_regex(repo_dirs, allow))}) "
                         f'? {{"result": "DENY", "reason": {_lit(f"{change_id}: the {role} agent may only write {allow}")}}} : null'))
    b = "(?:" + "|".join(re.escape(x) for x in dict.fromkeys(default_branches)) + ")"
    dangerous = (r"(gh\s+pr\s+merge|git\s+push\b[^;&|]*(\s--force\b|\s-f\b|\s\+[^\s]+|\s(origin\s+)?(HEAD:)?"
                 + b + r"(\s|$)|:refs/heads/" + b + r"\b)|git\s+merge\b|databricks\s+(bundle\s+deploy|apps\s+deploy)\b"
                 + r"|gh\s+release\s+create|gh\s+api\b[^;&|]*/merge\b)")
    pols.append(_cel("factory_git_release_safety",
                     f"{is_bash} && {cmd}.matches({_lit(dangerous)}) "
                     f'? {{"result": "DENY", "reason": {_lit(f"{change_id}: merging, force-pushing, pushing to a default branch and deploying are not agent actions")}}} : null'))
    guard = "|".join(_shell_glob(g) for g in deny)
    shell_write = (r"(>|>>|\btee\b|\bsed\s+-i|\bperl\s+-i|\brm\b|\bmv\b|\bcp\b|\bgit\s+(rm|mv|checkout|restore)\b"
                   r"|\bchmod\b|\btruncate\b)[^;&|]*(" + guard + r")")
    pols.append(_cel("factory_shell_guardrails",
                     f"{is_bash} && {cmd}.matches({_lit(shell_write)}) "
                     f'? {{"result": "DENY", "reason": {_lit(f"{change_id}: shell writes to protected paths are denied")}}} : null'))
    if role == "requirements":
        pr = _lit(r"gh\s+pr\s+(create|merge)")
        pols.append(_cel("factory_no_pr_in_requirements",
                         f"{is_bash} && {cmd}.matches({pr}) "
                         f'? {{"result": "DENY", "reason": {_lit(f"{change_id}: the requirements agent does not open PRs")}}} : null'))
    if budget:
        pols.append({"name": "factory_cost_budget", "handler": COST_HANDLER,
                     "factory_params": {"max_cost_usd": float(budget), "ask_thresholds_usd": [round(budget * 0.8, 2)]}})
    return pols


def first_message(role: str, *, change: dict, repos: list[dict], intent: str | None = None,
                  root: str = str(REPO_ROOT)) -> str:
    """The agent's first message: role instructions + change context (+ the human's intent)."""
    spec = load_yaml(f"agents/{'builder' if role == 'build' else role}.yaml", root)
    primary = repos[0]
    text = spec["instructions"].format(
        change_id=change["id"], spec_path=change["spec_path"], branch=change["branch"],
        base_branch=primary["default_branch"], spec_commit=change.get("spec_commit") or "",
        signed_off_by=change.get("signed_off_by") or "")
    lines = [f"# {change['id']} — {role} agent", "", text.strip(), "", "## Repositories"]
    lines += [f"- `{r['name']}` ({r['repo_url']}, default branch `{r['default_branch']}`)"
              + (" — primary, holds specs/" if i == 0 else "") for i, r in enumerate(repos)]
    if intent:
        lines += ["", "## The human's intent", "<intent>", intent.strip(), "</intent>"]
    return "\n".join(lines)


def agent_config(role: str, root: str = str(REPO_ROOT)) -> dict:
    spec = load_yaml(f"agents/{'builder' if role == 'build' else role}.yaml", root)
    return {"agent": spec["agent"], "model": spec.get("model"), "reasoning_effort": spec.get("reasoning_effort")}
