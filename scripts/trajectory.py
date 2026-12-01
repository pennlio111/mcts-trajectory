#!/usr/bin/env python3
"""MCTS Research Trajectory Manager — CLI.

Step 1 surface: init, status, validate, show.
Step 2 surface: propose-sync, pending, discard, commit, jump, amend, register-artifact.
Step 3 surface: render (writes <repo>/.ai_trajectory/trajectory_map.html).

State of truth:  <repo>/.ai_trajectory.json
Pending file:    <repo>/.ai_trajectory.pending.json
HTML map:        <repo>/.ai_trajectory/trajectory_map.html
Schema:          <skill>/schema/trajectory.schema.json
HTML template:   <skill>/templates/trajectory_map.html.tmpl
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import math
import os
import re
import socketserver
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TRAJECTORY_FILE = ".ai_trajectory.json"
PENDING_FILE = ".ai_trajectory.pending.json"
DEFAULT_HTML_REL = ".ai_trajectory/trajectory_map.html"
SCHEMA_VERSION = "1.0"
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema" / "trajectory.schema.json"
TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "templates" / "trajectory_map.html.tmpl"
BRIEF_TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "templates" / "trajectory_brief.html.tmpl"
ROADMAP_TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "templates" / "trajectory_roadmap.html.tmpl"
ROADMAP_REL = ".research/roadmap.json"
ROADMAP_STATUSES = ("done", "active", "planned", "blocked", "parked", "rejected")

ID_PATTERNS = {
    "S": re.compile(r"^S\d+$"),
    "A": re.compile(r"^A\d+$"),
    "O": re.compile(r"^O\d+$"),
}
ALLOWED_STATE_STATUS = {"default", "success", "paused", "dead_end"}
ALLOWED_ACTION_STATUS = {"in_progress", "complete", "failed"}
ALLOWED_ACTION_KIND   = {"implementation", "decision"}
ALLOWED_OBS_VERDICT = {"success", "dead_end", "insight", "neutral", "pending"}
# Only durable deliverables count as artifacts. Eval results, logs, charts,
# reports and notebooks are NOT artifacts — eval numbers live in an
# observation's metrics, not the registry.
ALLOWED_ARTIFACT_KIND = {
    "dataset", "model", "adapter", "prompt", "config", "code",
}
# Kinds that older trajectories (pre artifact-rule hardening) may still carry.
# `validate --allow-legacy-kinds` tolerates these instead of erroring, so a
# repo that hasn't migrated yet can still be inspected. New writes never accept
# them.
LEGACY_ARTIFACT_KIND = {
    "eval_result", "chart", "log", "report", "notebook", "other",
}
ALLOWED_EDGE_KIND = {"executes", "yields", "transitions", "amends"}

# Extension → inferred kind. Only resolves to the 6 valid kinds; anything else
# falls through to "other" (an invalid kind) so it gets refused at registration
# rather than silently registered as a non-deliverable.
KIND_BY_EXT = {
    ".gguf": "model", ".pt": "model", ".ckpt": "model",
    ".bin": "model", ".safetensors": "model", ".pth": "model",
    ".json": "config", ".yaml": "config", ".yml": "config", ".toml": "config", ".cfg": "config",
    ".jsonl": "dataset", ".parquet": "dataset", ".csv": "dataset", ".tsv": "dataset", ".arrow": "dataset",
    ".py": "code", ".sh": "code", ".js": "code", ".ts": "code", ".rs": "code", ".go": "code",
    ".html": "code", ".ipynb": "code",
    ".tpl": "prompt", ".j2": "prompt", ".jinja": "prompt", ".prompt": "prompt", ".txt": "prompt",
}


# ---------- profile / config layer ----------
#
# The ontology above (which artifact kinds exist, which paths hold throwaway
# code, which experiment categories the Ledger groups by, which formulas the
# Dev-mode Plan card offers) is ML-research-shaped by default. Any repo can
# override it with an optional `.ai_trajectory.config.json` at its root:
#
#     { "profile": "software" }                       # swap the whole preset
#     { "profile": "ml-research",                     # preset + targeted edits
#       "categories": ["infra", "data", "eval"],
#       "transient_code_prefixes": ["sandbox/"] }
#
# Resolution order: built-in profile → repo config overrides. Scalars and lists
# REPLACE the profile value; dict-valued keys (kind_by_ext, element_categories,
# synthetic_literals, kind_sub_icon, formulas) MERGE key-by-key so a repo can
# add one ext or one formula without restating the preset.

CONFIG_FILE = ".ai_trajectory.config.json"
PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"
DEFAULT_PROFILE = "ml-research"
_MERGE_KEYS = {"kind_by_ext", "element_categories", "synthetic_literals",
               "kind_sub_icon", "formulas"}

# Populated by apply_config(); the Dev-mode UI reads it at render time.
CONFIG: dict[str, Any] = {}


def available_profiles() -> list[str]:
    if not PROFILES_DIR.is_dir():
        return []
    return sorted(p.stem for p in PROFILES_DIR.glob("*.json"))


def load_profile(name: str) -> dict[str, Any]:
    """Read a built-in profile by name. Falls back to the default profile with
    a warning if the requested one doesn't ship with this install."""
    path = PROFILES_DIR / f"{name}.json"
    if not path.exists():
        known = ", ".join(available_profiles()) or "<none installed>"
        print(f"[trajectory] unknown profile '{name}' (available: {known}); "
              f"falling back to '{DEFAULT_PROFILE}'.", file=sys.stderr)
        path = PROFILES_DIR / f"{DEFAULT_PROFILE}.json"
        if not path.exists():
            return {}
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as e:
        print(f"[trajectory] profile {path} is not valid JSON: {e}", file=sys.stderr)
        return {}


def config_path(repo_path: Path) -> Path:
    return repo_path / CONFIG_FILE


def resolve_config(repo_path: Path) -> dict[str, Any]:
    """Built-in profile merged with the repo's optional override file."""
    override: dict[str, Any] = {}
    cp = config_path(repo_path)
    if cp.exists():
        try:
            override = json.loads(cp.read_text())
        except json.JSONDecodeError as e:
            print(f"[trajectory] {cp} is not valid JSON ({e}); ignoring overrides.",
                  file=sys.stderr)
            override = {}
    cfg = load_profile(override.get("profile", DEFAULT_PROFILE))
    for key, val in override.items():
        if key == "profile":
            continue
        if key in _MERGE_KEYS and isinstance(val, dict) and isinstance(cfg.get(key), dict):
            cfg[key] = {**cfg[key], **val}
        else:
            cfg[key] = val
    cfg.setdefault("name", override.get("profile", DEFAULT_PROFILE))
    return cfg


def apply_config(cfg: dict[str, Any]) -> None:
    """Rebind the module-level ontology globals from a resolved config. Every
    consumer looks these up by name at call time, so rebinding here is enough."""
    global CONFIG, ALLOWED_ARTIFACT_KIND, KIND_BY_EXT, TRANSIENT_CODE_PREFIXES
    CONFIG = cfg
    if cfg.get("artifact_kinds"):
        ALLOWED_ARTIFACT_KIND = set(cfg["artifact_kinds"])
    if cfg.get("kind_by_ext"):
        KIND_BY_EXT = dict(cfg["kind_by_ext"])
    if cfg.get("transient_code_prefixes") is not None:
        TRANSIENT_CODE_PREFIXES = tuple(cfg["transient_code_prefixes"])


def _permanent_code_hint() -> str:
    return CONFIG.get("permanent_code_hint") or "your project's permanent source dirs"


def _transient_hint() -> str:
    return ", ".join(p.rstrip("/") + "/" for p in TRANSIENT_CODE_PREFIXES) or "<none>"


# ---------- io helpers ----------

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def traj_path(repo_path: Path) -> Path:
    return repo_path / TRAJECTORY_FILE


def pending_path(repo_path: Path) -> Path:
    return repo_path / PENDING_FILE


def load(repo_path: Path) -> dict[str, Any] | None:
    p = traj_path(repo_path)
    if not p.exists():
        print(f"[trajectory] {p} not found. Run 'trajectory init' first.", file=sys.stderr)
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as e:
        print(f"[trajectory] {p} is not valid JSON: {e}", file=sys.stderr)
        return None


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content)
    tmp.replace(path)


def save(repo_path: Path, traj: dict[str, Any]) -> None:
    traj["updated_at"] = utc_now()
    _atomic_write(traj_path(repo_path), json.dumps(traj, indent=2, ensure_ascii=False) + "\n")


def load_pending(repo_path: Path) -> dict[str, Any] | None:
    p = pending_path(repo_path)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as e:
        print(f"[trajectory] pending file is not valid JSON: {e}", file=sys.stderr)
        return None


def save_pending(repo_path: Path, proposal: dict[str, Any]) -> None:
    _atomic_write(pending_path(repo_path), json.dumps(proposal, indent=2, ensure_ascii=False) + "\n")


def delete_pending(repo_path: Path) -> bool:
    p = pending_path(repo_path)
    if p.exists():
        p.unlink()
        return True
    return False


def get_git_info(repo_path: Path) -> dict[str, Any]:
    def _run(args: list[str]) -> str | None:
        try:
            return subprocess.check_output(
                ["git", "-C", str(repo_path), *args],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None
    commit = _run(["rev-parse", "HEAD"])
    branch = _run(["rev-parse", "--abbrev-ref", "HEAD"])
    dirty_out = _run(["status", "--porcelain"])
    dirty = bool(dirty_out) if dirty_out is not None else False
    return {"commit": commit, "branch": branch, "dirty": dirty}


# ---------- validation ----------

def _check_amend_history(node: dict[str, Any], errs: list[str], label: str) -> None:
    for entry in node.get("amend_history") or []:
        if not isinstance(entry, dict) or not {"at", "reason", "before"}.issubset(entry):
            errs.append(f"{label}: malformed amend_history entry")


def _check_string_list(val: Any, label: str) -> list[str]:
    """Validate that val is a list[str] of non-empty strings. Empty list ok."""
    errs: list[str] = []
    if not isinstance(val, list):
        errs.append(f"{label} must be an array of strings")
        return errs
    for i, item in enumerate(val):
        if not isinstance(item, str) or not item.strip():
            errs.append(f"{label}[{i}] must be a non-empty string")
    return errs


def _check_primary_metric(pm: Any, label: str) -> list[str]:
    """Validate an optional observation.primary_metric object.

    Schema: { name: str, value: number, unit?: str, higher_is_better?: bool }.
    The renderer joins observations along a parent-state chain when their
    primary_metric.name values match, drawing a trend overlay across them.
    """
    errs: list[str] = []
    if not isinstance(pm, dict):
        errs.append(f"{label}: primary_metric must be an object")
        return errs
    name = pm.get("name")
    if not isinstance(name, str) or not name:
        errs.append(f"{label}: primary_metric.name must be a non-empty string")
    value = pm.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errs.append(f"{label}: primary_metric.value must be a number")
    if "unit" in pm and not isinstance(pm["unit"], str):
        errs.append(f"{label}: primary_metric.unit must be a string")
    if "higher_is_better" in pm and not isinstance(pm["higher_is_better"], bool):
        errs.append(f"{label}: primary_metric.higher_is_better must be a boolean")
    allowed = {"name", "value", "unit", "higher_is_better"}
    extra = set(pm.keys()) - allowed
    if extra:
        errs.append(f"{label}: primary_metric has unknown keys: {sorted(extra)}")
    return errs


SPENT_KEYS = ("human_h", "agent_h", "machine_h")


def _check_spent(val: Any, label: str) -> list[str]:
    """Validate an optional action.spent object: hours that were measured or
    noted while the step was done.

    Schema: { human_h?, agent_h?, machine_h? }, each a number >= 0, at least one.
    People's time, agents' time, and device time of runs.
    A key that is left out means "not recorded"; 0 is a claim that none was
    spent. Not an estimate, and not back-filled from memory.
    """
    if not isinstance(val, dict):
        return [f"{label}: spent must be an object like {{\"human_h\": 3, \"machine_h\": 12}}"]
    errs: list[str] = []
    extra = set(val) - set(SPENT_KEYS)
    if extra:
        errs.append(f"{label}: spent has unknown keys: {sorted(extra)}")
    if not any(k in val for k in SPENT_KEYS):
        errs.append(f"{label}: spent needs human_h, agent_h or machine_h (leave the whole field out if none is known)")
    for k in SPENT_KEYS:
        v = val.get(k)
        if k in val and (isinstance(v, bool) or not isinstance(v, (int, float))
                         or not math.isfinite(v) or v < 0):
            errs.append(f"{label}: spent.{k} must be a number of hours, 0 or more")
    return errs


_DAY = re.compile(r"^20\d\d-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?$")


def _is_when(v: Any) -> bool:
    """A month, a day, or a moment. As exact as the record is, and no more."""
    if not isinstance(v, str):
        return False
    if _DAY.match(v):
        return True
    try:
        return "T" in v and bool(datetime.fromisoformat(v.replace("Z", "+00:00")))
    except ValueError:
        return False


def _check_happened(val: Any, label: str) -> list[str]:
    """Validate an optional action.happened: when it was done, for a step that
    was logged later. created_at stays the time it was logged."""
    if not isinstance(val, dict):
        return [f"{label}: happened must be an object like {{\"at\": \"2026-11-04\"}}"]
    errs: list[str] = []
    extra = set(val) - {"at", "to", "note"}
    if extra:
        errs.append(f"{label}: happened has unknown keys: {sorted(extra)}")
    if not _is_when(val.get("at")):
        errs.append(f"{label}: happened.at must be YYYY-MM, YYYY-MM-DD or an ISO time")
    if "to" in val and not _is_when(val["to"]):
        errs.append(f"{label}: happened.to must be YYYY-MM, YYYY-MM-DD or an ISO time")
    elif "to" in val and not errs and str(val["to"]) < str(val["at"])[: len(str(val["to"]))]:
        errs.append(f"{label}: happened.to is before happened.at")
    if "note" in val and not (isinstance(val["note"], str) and val["note"].strip()):
        errs.append(f"{label}: happened.note must be a non-empty string")
    return errs


def _state_valid_artifacts(traj: dict[str, Any], sid: str) -> list[str]:
    """Artifact ids owned by state `sid` that exist in the registry AND have a
    valid (deliverable) kind. This is what Rule 1 counts and what the renderer
    shows."""
    arts = traj.get("artifacts", {})
    owned = traj.get("states", {}).get(sid, {}).get("artifacts") or []
    return [a for a in owned if a in arts and arts[a].get("kind") in ALLOWED_ARTIFACT_KIND]


def validate_tree(traj: dict[str, Any], allow_legacy: bool = False) -> list[str]:
    """Return a list of error strings. Empty = valid.

    With allow_legacy=True, pre-migration trees are tolerated: legacy artifact
    kinds (eval_result/chart/log/report/notebook/other) and non-root states
    that own no valid-kind artifact are downgraded from errors to nothing (the
    soft hints in cmd_validate still surface them). New writes always pass
    allow_legacy=False at the proposal/registration layer.
    """
    errs: list[str] = []
    required_top = {"version", "current_state", "counters", "states",
                    "actions", "observations", "artifacts", "edges"}
    for k in required_top:
        if k not in traj:
            errs.append(f"missing top-level key: '{k}'")
    if errs:
        return errs

    counters = traj["counters"]
    for k in ("S", "A", "O"):
        if not isinstance(counters.get(k), int) or counters[k] < 0:
            errs.append(f"counters.{k} must be a non-negative integer")

    states = traj["states"]
    actions = traj["actions"]
    observations = traj["observations"]
    artifacts = traj["artifacts"]

    cur = traj["current_state"]
    if not ID_PATTERNS["S"].match(cur):
        errs.append(f"current_state '{cur}' is not a valid state id")
    elif cur not in states:
        errs.append(f"current_state '{cur}' not present in states")

    for sid, node in states.items():
        if not ID_PATTERNS["S"].match(sid):
            errs.append(f"state key '{sid}' is not a valid state id")
        if node.get("id") != sid:
            errs.append(f"state {sid}: id mismatch (got '{node.get('id')}')")
        if node.get("type") != "state":
            errs.append(f"state {sid}: type must be 'state'")
        if not node.get("title"):
            errs.append(f"state {sid}: missing title")
        if node.get("status") not in ALLOWED_STATE_STATUS:
            errs.append(f"state {sid}: invalid status '{node.get('status')}'")
        pa = node.get("parent_action")
        if pa is not None and pa not in actions:
            errs.append(f"state {sid}: parent_action '{pa}' not found")
        for aid in node.get("artifacts", []):
            if aid not in artifacts:
                errs.append(f"state {sid}: artifact '{aid}' not in registry")
        if "known_issues" in node:
            errs.extend(_check_string_list(node["known_issues"], f"state {sid}.known_issues"))
        if "dev_doc" in node and (not isinstance(node["dev_doc"], str) or not node["dev_doc"].strip()):
            errs.append(f"state {sid}: dev_doc must be a non-empty string")
        _check_amend_history(node, errs, f"state {sid}")

    for aid, node in actions.items():
        if not ID_PATTERNS["A"].match(aid):
            errs.append(f"action key '{aid}' is not a valid action id")
        if node.get("id") != aid:
            errs.append(f"action {aid}: id mismatch")
        if node.get("type") != "action":
            errs.append(f"action {aid}: type must be 'action'")
        fs = node.get("from_state")
        if fs not in states:
            errs.append(f"action {aid}: from_state '{fs}' not found")
        if node.get("status") not in ALLOWED_ACTION_STATUS:
            errs.append(f"action {aid}: invalid status '{node.get('status')}'")
        if "dev_doc" in node and (not isinstance(node["dev_doc"], str) or not node["dev_doc"].strip()):
            errs.append(f"action {aid}: dev_doc must be a non-empty string")
        if "kind" in node and node["kind"] not in ALLOWED_ACTION_KIND:
            errs.append(f"action {aid}: invalid kind '{node['kind']}' (allowed: {sorted(ALLOWED_ACTION_KIND)})")
        if "spent" in node:
            errs.extend(_check_spent(node["spent"], f"action {aid}"))
        if "happened" in node:
            errs.extend(_check_happened(node["happened"], f"action {aid}"))
        if "builds_on" in node and not (isinstance(node["builds_on"], str) and node["builds_on"].strip()):
            errs.append(f"action {aid}: builds_on must say, in words, what it uses")
        actioned = node.get("actioned")
        if actioned is not None:
            if not isinstance(actioned, list) or not all(isinstance(x, str) for x in actioned):
                errs.append(f"action {aid}: actioned must be a list of artifact ids")
            else:
                for ref in actioned:
                    if ref not in artifacts:
                        errs.append(f"action {aid}: actioned references unknown artifact '{ref}'")
        _check_amend_history(node, errs, f"action {aid}")

    for oid, node in observations.items():
        if not ID_PATTERNS["O"].match(oid):
            errs.append(f"observation key '{oid}' is not a valid observation id")
        if node.get("id") != oid:
            errs.append(f"observation {oid}: id mismatch")
        if node.get("type") != "observation":
            errs.append(f"observation {oid}: type must be 'observation'")
        fa = node.get("from_action")
        if fa not in actions:
            errs.append(f"observation {oid}: from_action '{fa}' not found")
        lts = node.get("leads_to_state")
        if lts is not None and lts not in states:
            errs.append(f"observation {oid}: leads_to_state '{lts}' not found")
        v = node.get("verdict")
        if v is not None and v not in ALLOWED_OBS_VERDICT:
            errs.append(f"observation {oid}: invalid verdict '{v}'")
        pm = node.get("primary_metric")
        if pm is not None:
            errs.extend(_check_primary_metric(pm, f"observation {oid}"))
        if "open_questions" in node:
            errs.extend(_check_string_list(node["open_questions"], f"observation {oid}.open_questions"))
        if "dev_doc" in node and (not isinstance(node["dev_doc"], str) or not node["dev_doc"].strip()):
            errs.append(f"observation {oid}: dev_doc must be a non-empty string")
        _check_amend_history(node, errs, f"observation {oid}")

    for aid, node in artifacts.items():
        if node.get("id") != aid:
            errs.append(f"artifact {aid}: id mismatch")
        if not node.get("path"):
            errs.append(f"artifact {aid}: missing path")
        k = node.get("kind")
        if k not in ALLOWED_ARTIFACT_KIND:
            if not (allow_legacy and k in LEGACY_ARTIFACT_KIND):
                errs.append(f"artifact {aid}: invalid kind '{k}' "
                            f"(allowed: {sorted(ALLOWED_ARTIFACT_KIND)})")
        if node.get("originating_state") not in states:
            errs.append(f"artifact {aid}: originating_state '{node.get('originating_state')}' not found")

    # Rule 1 — every non-root state must own at least one valid-kind artifact.
    if not allow_legacy:
        for sid, node in states.items():
            if not node.get("parent_action"):
                continue  # root is exempt
            if not _state_valid_artifacts(traj, sid):
                errs.append(f"state {sid}: no valid-kind artifact "
                            f"(every non-root state must own >=1 of {sorted(ALLOWED_ARTIFACT_KIND)})")

    for i, edge in enumerate(traj["edges"]):
        if edge.get("kind") not in ALLOWED_EDGE_KIND:
            errs.append(f"edge[{i}]: invalid kind '{edge.get('kind')}'")
        for endpoint in ("from", "to"):
            ref = edge.get(endpoint)
            if ref not in states and ref not in actions and ref not in observations:
                errs.append(f"edge[{i}].{endpoint}: '{ref}' is not a known node")

    if counters["S"] < len(states) - 1:
        errs.append(f"counters.S ({counters['S']}) inconsistent with {len(states)} states")
    if counters["A"] < len(actions):
        errs.append(f"counters.A ({counters['A']}) inconsistent with {len(actions)} actions")
    if counters["O"] < len(observations):
        errs.append(f"counters.O ({counters['O']}) inconsistent with {len(observations)} observations")

    return errs


# ---------- id + artifact helpers ----------

def _next_id(traj: dict[str, Any], kind: str) -> str:
    """Allocate a new id of kind 'S'/'A'/'O'. Mutates counters in place."""
    n = traj["counters"][kind] + 1
    traj["counters"][kind] = n
    return f"{kind}{n}"


def _artifact_id_from_path(repo_path: Path, path: Path) -> str:
    abs_p = str(path.resolve())
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", path.stem.lower()).strip("_") or "artifact"
    h = hashlib.sha256(abs_p.encode()).hexdigest()[:8]
    return f"{slug}_{h}"


def _infer_kind(path: Path) -> str:
    return KIND_BY_EXT.get(path.suffix.lower(), "other")


def _path_from_root(traj: dict[str, Any], state_id: str) -> list[tuple[str, str, str]]:
    """Return chain [(kind, id, title), ...] from root S0 → state_id."""
    chain: list[tuple[str, str, str]] = []
    cur: str | None = state_id
    seen: set[str] = set()
    while cur is not None and cur not in seen:
        seen.add(cur)
        node = traj["states"].get(cur)
        if node is None:
            break
        chain.append(("S", cur, node.get("title", "?")))
        pa = node.get("parent_action")
        if pa is None:
            break
        action = traj["actions"].get(pa, {})
        obs_id = None
        for oid, o in traj["observations"].items():
            if o.get("leads_to_state") == cur and o.get("from_action") == pa:
                obs_id = oid
                break
        if obs_id:
            chain.append(("O", obs_id, traj["observations"][obs_id].get("title", "?")))
        chain.append(("A", pa, action.get("title", "?")))
        cur = action.get("from_state")
    return list(reversed(chain))


# ---------- lineage: where a step may start from ----------
#
# A step is (state, action, observation, next state). When an action fails and
# makes nothing, the next state IS the state: s' = s. So the next action starts
# from the state before it, however much was learned; a lesson is linked
# ("informed by"), not stood on. An action starts from a failed step's state
# only when it uses something that step made.


def _producer(traj: dict[str, Any], sid: str) -> tuple[str | None, str | None]:
    """(action, verdict) of the step that made a state."""
    aid = (traj["states"].get(sid) or {}).get("parent_action")
    if not aid:
        return None, None
    obs = [o for o in traj["observations"].values() if o.get("from_action") == aid]
    led = [o for o in obs if o.get("leads_to_state") == sid] or obs
    return aid, (led[-1].get("verdict") if led else None)


def _is_failed(traj: dict[str, Any], sid: str) -> bool:
    return (_producer(traj, sid)[1] == "dead_end"
            or (traj["states"].get(sid) or {}).get("status") == "dead_end")


def _made_at(traj: dict[str, Any], sid: str) -> set[str]:
    """What the step that reached a state made, or changed in place: a path is
    registered once, so a later step's work on it is kept in modified_at."""
    return {k for k, a in traj.get("artifacts", {}).items()
            if a.get("originating_state") == sid or sid in (a.get("modified_at") or [])}


def _state_before(traj: dict[str, Any], sid: str) -> str:
    """The nearest state back along the line that no failed step made."""
    seen: set[str] = set()
    while sid not in seen and _is_failed(traj, sid):
        seen.add(sid)
        aid = traj["states"][sid].get("parent_action")
        prev = (traj["actions"].get(aid) or {}).get("from_state") if aid else None
        if prev not in traj["states"]:
            break
        sid = prev
    return sid


def _lineage_problem(traj: dict[str, Any], from_state: str, action: dict[str, Any]) -> str | None:
    """Why this action may not start from this state, or None."""
    if not _is_failed(traj, from_state):
        return None
    if set(action.get("actioned") or []) & _made_at(traj, from_state):
        return None
    if isinstance(action.get("builds_on"), str) and action["builds_on"].strip():
        return None
    pa, _ = _producer(traj, from_state)
    made = sorted(_made_at(traj, from_state))
    return (f"{from_state} was made by a failed step ({pa}) and this uses nothing {pa} made"
            + (f" (it made: {', '.join(made)})" if made else " (it registered nothing)")
            + f". Start from {_state_before(traj, from_state)} and put \"{from_state}\" in informed_by; or list what it uses "
              "in action.actioned; or, if that cannot be an artifact, name it in action.builds_on.")


def _lineage_hint(traj: dict[str, Any], from_state: str, action: dict[str, Any]) -> str | None:
    """Softer: it uses nothing this state made, and something else owns it all."""
    arts = traj.get("artifacts", {})
    used = [x for x in action.get("actioned") or [] if x in arts]
    if not used or set(used) & _made_at(traj, from_state) or action.get("builds_on"):
        return None
    # Each thing used was last touched somewhere; that is its owner now.
    origins = [([arts[x]["originating_state"]] + list(arts[x].get("modified_at") or []))[-1] for x in used]
    line = [x for k, x, _ in _path_from_root(traj, from_state) if k == "S"]
    on_line = [o for o in origins if o in line]
    best = max(on_line, key=line.index) if on_line else max(set(origins), key=origins.count)
    if best == from_state:
        return None
    return (f"it uses nothing made at {from_state}; the nearest owner of what it uses is {best}. "
            f"If it did not need what {from_state} changed, branch from {best}.")


def lineage_report(traj: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(wrong branch points, worth a look) over a whole tree."""
    bad: list[str] = []
    look: list[str] = []
    for aid, a in traj["actions"].items():
        fs = a.get("from_state")
        if fs not in traj["states"]:
            continue
        p = _lineage_problem(traj, fs, a)
        if p:
            bad.append(f"{aid}: {p}")
            continue
        h = _lineage_hint(traj, fs, a) if traj["states"][fs].get("parent_action") else None
        if h:
            look.append(f"{aid}: {h}")
    for sid, st in traj["states"].items():
        if _producer(traj, sid)[1] == "dead_end" and not _made_at(traj, sid) \
                and not any(a.get("from_state") == sid for a in traj["actions"].values()):
            look.append(f"{sid} ('{st.get('title', '?')[:50]}'): a failed step made this state and registered nothing new; "
                        "it is the state before, so it could be dropped (new_state: null).")
    return bad, look


# ---------- proposal helpers ----------

PROPOSAL_TEMPLATE = {
    "kind": "sync_proposal",
    "schema_version": SCHEMA_VERSION,
    "from_state": "S0",
    "action": {
        "title": "<required: short imperative title>",
        "hypothesis": "<optional: what you expected>",
        "commands": [],
        "kind": "implementation",
        "actioned": [],
        "informed_by": [],
        "spent": {"human_h": "<optional: hours of a person's time, measured or noted; drop what is not known>",
                  "agent_h": "<optional: hours agents worked on it>",
                  "machine_h": "<optional: hours devices ran for it, summed; never an estimate>"},
        "happened": {"at": "<only when logging later than it happened: YYYY-MM-DD or an ISO time>",
                     "to": "<optional: last day>", "note": "<optional: how sure the date is>"},
        "dev_doc": "<optional: path to dev doc relative to repo root, e.g. 'docs/daily/YYYY-MM-DD.md'>",
        "tags": [],
    },
    "observation": {
        "title": "<required: result one-liner>",
        "summary": "<optional: dense bullets>",
        "metrics": {},
        "primary_metric": {
            "name": "<optional: shared metric name (e.g. 'e_human_acc'); observations sharing this name form a trend overlay in the rendered map>",
            "value": 0,
            "unit": "%",
            "higher_is_better": True,
        },
        "open_questions": [
            "<optional: unresolved questions this observation raises (one per item); surfaces in the Loose Ends panel>",
        ],
        "dev_doc": "<optional: path to dev doc relative to repo root, e.g. 'docs/daily/YYYY-MM-DD.md'>",
        "verdict": "neutral",
        "tags": [],
    },
    "roadmap": {
        "item": "<optional: id of the roadmap item this step moves, e.g. 'D3'; or set the whole 'roadmap' block to null>",
        "status": "<optional: done | active | planned | blocked | parked | rejected>",
        "evidence": "<optional: what this step showed, for the item>",
        "next": "<optional: the item's next concrete step>",
    },
    "new_state": {
        "title": "<optional: title for new state, or set whole 'new_state' to null>",
        "summary": "",
        "status": "default",
        "known_issues": [
            "<optional: known flaws/limitations of this snapshot (one per item); surfaces in the Loose Ends panel>",
        ],
        "dev_doc": "<optional: path to dev doc relative to repo root, e.g. 'docs/daily/YYYY-MM-DD.md'>",
        "tags": [],
    },
    "artifacts": [],
}


def _read_proposal_input(arg: str) -> dict[str, Any]:
    text = sys.stdin.read() if arg == "-" else Path(arg).read_text()
    return json.loads(text)


def _validate_proposal(proposal: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if proposal.get("kind") != "sync_proposal":
        errs.append("proposal.kind must be 'sync_proposal'")
    act = proposal.get("action") or {}
    if not act.get("title"):
        errs.append("proposal.action.title is required")
    obs = proposal.get("observation") or {}
    if not obs.get("title"):
        errs.append("proposal.observation.title is required")
    v = obs.get("verdict")
    if v is not None and v not in ALLOWED_OBS_VERDICT:
        errs.append(f"proposal.observation.verdict invalid: '{v}'")
    pm = obs.get("primary_metric")
    if pm is not None:
        # Reject the placeholder template object (name still starts with '<')
        name = pm.get("name") if isinstance(pm, dict) else None
        if isinstance(name, str) and name.startswith("<"):
            errs.append("proposal.observation.primary_metric.name still has the placeholder text; either fill it in or remove the whole primary_metric block")
        else:
            errs.extend(_check_primary_metric(pm, "proposal.observation"))
    oq = obs.get("open_questions")
    if oq is not None:
        # Reject placeholder strings ('<...')
        filtered = [q for q in oq if isinstance(q, str) and not q.startswith("<")] if isinstance(oq, list) else oq
        if isinstance(oq, list) and filtered != oq:
            errs.append("proposal.observation.open_questions contains placeholder text; remove unfilled items or drop the whole open_questions block")
        else:
            errs.extend(_check_string_list(oq, "proposal.observation.open_questions"))
    ns = proposal.get("new_state")
    if ns is not None:
        if not ns.get("title"):
            errs.append("proposal.new_state.title is required when new_state is given")
        s = ns.get("status")
        if s is not None and s not in ALLOWED_STATE_STATUS:
            errs.append(f"proposal.new_state.status invalid: '{s}'")
        ki = ns.get("known_issues")
        if ki is not None:
            filtered_ki = [q for q in ki if isinstance(q, str) and not q.startswith("<")] if isinstance(ki, list) else ki
            if isinstance(ki, list) and filtered_ki != ki:
                errs.append("proposal.new_state.known_issues contains placeholder text; remove unfilled items or drop the whole known_issues block")
            else:
                errs.extend(_check_string_list(ki, "proposal.new_state.known_issues"))
    for key, what in (("informed_by", "state ids it learned from"), ("actioned", "artifact ids it used")):
        v = act.get(key)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, str) for x in v)):
            errs.append(f"proposal.action.{key} must be a list of {what}")
    if "builds_on" in act and not (isinstance(act["builds_on"], str) and act["builds_on"].strip()):
        errs.append("proposal.action.builds_on must say, in words, what it uses")
    when = act.get("happened")
    if when is not None:
        if isinstance(when, dict) and any(isinstance(v, str) and v.startswith("<") for v in when.values()):
            errs.append("proposal.action.happened still has the placeholder text; fill it in, or remove it when logging as it happens")
        else:
            errs.extend(_check_happened(when, "proposal.action"))
    spent = act.get("spent")
    if spent is not None:
        if isinstance(spent, dict) and any(isinstance(v, str) and v.startswith("<") for v in spent.values()):
            errs.append("proposal.action.spent still has the placeholder text; either fill it in or remove the whole spent block")
        else:
            errs.extend(_check_spent(spent, "proposal.action"))
    actioned = act.get("actioned")
    if actioned is not None and not (isinstance(actioned, list) and all(isinstance(x, str) for x in actioned)):
        errs.append("proposal.action.actioned must be a list of artifact-id strings")
    for i, art in enumerate(proposal.get("artifacts") or []):
        if not art.get("path"):
            errs.append(f"proposal.artifacts[{i}].path is required")
        # Non-deliverable kinds (report/eval_result/chart/log/notebook/other)
        # are not errors here — propose-sync drops them with a note, mirroring
        # the existing log / transient-code handling.
    return errs


# ---------- commands: Step 1 ----------

def cmd_init(args) -> int:
    repo = Path(args.repo).resolve()
    if not repo.exists():
        print(f"[trajectory] repo path does not exist: {repo}", file=sys.stderr)
        return 2
    p = traj_path(repo)
    if p.exists() and not args.force:
        print(f"[trajectory] {p} already exists. Use --force to reinitialize.", file=sys.stderr)
        return 1
    now = utc_now()
    git = get_git_info(repo)
    summary = args.summary or "Baseline snapshot at trajectory initialization."
    trajectory = {
        "version": SCHEMA_VERSION,
        "repo": str(repo),
        "created_at": now,
        "updated_at": now,
        "current_state": "S0",
        "counters": {"S": 0, "A": 0, "O": 0},
        "states": {
            "S0": {
                "id": "S0",
                "type": "state",
                "title": args.title or "Initial Repo State",
                "summary": summary,
                "created_at": now,
                "parent_action": None,
                "git": git,
                "artifacts": [],
                "status": "default",
                "tags": ["root"],
            }
        },
        "actions": {},
        "observations": {},
        "artifacts": {},
        "edges": [],
    }
    errs = validate_tree(trajectory)
    if errs:
        print("[trajectory] internal error: init produced invalid tree:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 3
    save(repo, trajectory)
    commit_short = (git.get("commit") or "no-git")[:8]
    print(f"[trajectory] initialized {p}")
    print(f"[trajectory] root: S0 '{trajectory['states']['S0']['title']}' @ {commit_short} ({git.get('branch') or 'no-branch'})")
    # Also write the default PROGRESS.md companion doc — every project that
    # starts with this skill gets both the JSON tree and a paired Markdown
    # progress tracker.
    ok, msg = write_progress_doc(repo, trajectory)
    if ok:
        print(f"[trajectory] {msg}")
    return 0


def cmd_status(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    cur = traj["current_state"]
    node = traj["states"].get(cur, {})
    print(f"[trajectory] repo:           {traj.get('repo', repo)}")
    print(f"[trajectory] current_state:  {cur} — {node.get('title','?')} [{node.get('status','?')}]")
    print(f"[trajectory] totals:         {len(traj['states'])}S  {len(traj['actions'])}A  {len(traj['observations'])}O  {len(traj['artifacts'])} artifacts")
    print(f"[trajectory] updated_at:     {traj.get('updated_at','?')}")
    if node.get("summary"):
        print(f"[trajectory] summary:        {node['summary']}")
    if node.get("git"):
        g = node["git"]
        commit = g.get("commit") or "no-git"
        print(f"[trajectory] git@{cur}:        {commit[:8]} on {g.get('branch') or 'no-branch'}{'  [dirty]' if g.get('dirty') else ''}")
    arts = node.get("artifacts", [])
    if arts:
        print(f"[trajectory] artifacts@{cur}:  {', '.join(arts)}")
    pending = load_pending(repo)
    if pending:
        a = pending.get("action", {}).get("title", "?")
        o = pending.get("observation", {}).get("title", "?")
        ns_title = (pending.get("new_state") or {}).get("title")
        ns_label = f" → new state '{ns_title}'" if ns_title else " (no new state)"
        fs = pending.get("from_state", "?")
        print(f"[trajectory] PENDING:        from {fs}: A:'{a}' → O:'{o}'{ns_label}")
    return 0


def _metric_chain_hints(traj: dict[str, Any]) -> list[str]:
    """Soft hints — not errors. Surface observations that COULD form a trend chain
    along the parent-state path if they declared a shared primary_metric.name."""
    hints: list[str] = []
    obs_by_action = {o["from_action"]: o for o in traj["observations"].values()}

    def chain_for_state(sid: str) -> list[dict[str, Any]]:
        """All observations along the root→sid path, in order."""
        out: list[dict[str, Any]] = []
        cur = sid
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            st = traj["states"].get(cur, {})
            pa = st.get("parent_action")
            if pa and pa in obs_by_action:
                out.append(obs_by_action[pa])
            cur = traj["actions"].get(pa, {}).get("from_state") if pa else None
        return list(reversed(out))

    leaf_states = [
        sid for sid in traj["states"]
        if not any(a["from_state"] == sid for a in traj["actions"].values())
    ]
    seen_chains: set[tuple[str, ...]] = set()
    for leaf in leaf_states:
        chain = chain_for_state(leaf)
        if len(chain) < 2:
            continue
        key = tuple(o["id"] for o in chain)
        if key in seen_chains:
            continue
        seen_chains.add(key)
        from collections import Counter
        counts: Counter[str] = Counter()
        for o in chain:
            for k in (o.get("metrics") or {}).keys():
                counts[k] += 1
            pm = o.get("primary_metric")
            if pm and pm.get("name"):
                counts[f"primary:{pm['name']}"] += 1
        for k, n in counts.items():
            if k.startswith("primary:") or n < 2:
                continue
            owners = [
                o["id"] for o in chain
                if k in (o.get("metrics") or {})
                and not (o.get("primary_metric") and o["primary_metric"].get("name") == k)
            ]
            if len(owners) >= 2:
                hints.append(
                    f"chain ending at {leaf}: observations {owners} all carry metrics['{k}'] "
                    f"but none declare primary_metric — set primary_metric.name='{k}' to enable the trend overlay."
                )
    return hints


def _terminal_continuation_hints(traj: dict[str, Any]) -> list[str]:
    """Soft hints — paused AND dead_end states must be terminal (no outgoing
    actions). If a state has downstream work, it's not really paused/dead — it's
    either still active (default) or success."""
    hints: list[str] = []
    for sid, s in traj["states"].items():
        status = s.get("status")
        if status not in {"paused", "dead_end"}:
            continue
        kids = [aid for aid, a in traj["actions"].items() if a.get("from_state") == sid]
        if kids:
            hints.append(
                f"{sid} ('{s.get('title','?')[:50]}') is '{status}' but has {len(kids)} outgoing "
                f"action(s) {kids}. {status} states must be terminal — either change status to "
                f"'default' or 'success', or re-parent the action(s)."
            )
    return hints


def _artifact_continuity_hints(traj: dict[str, Any]) -> list[str]:
    """Soft hints — under the actioned-inheritance model, every state transition
    S_from --A--> S_to should declare which input artifact(s) A operated on, via
    `action.actioned`. An implementation action that spawns a new state with NO
    `actioned` and NO newly-produced artifact (i.e. the child only inherits
    nothing) is suspicious: either it's a genuine first-time build (tag 'infra')
    or the carrier input is missing. Actions tagged 'infra' or kind 'decision'
    are exempt."""
    hints: list[str] = []
    for aid, a in traj["actions"].items():
        if "infra" in (a.get("tags") or []):
            continue                                       # genuine first-time build
        if a.get("kind") == "decision":
            continue                                       # a judgement, no carrier transformation
        fs = a["from_state"]
        obs = next((o for o in traj["observations"].values() if o.get("from_action") == aid), None)
        ts = obs.get("leads_to_state") if obs else None
        if not ts:
            continue
        # Root transitions are exempt — there's nothing upstream to action yet.
        if not _state_valid_artifacts(traj, fs):
            continue
        actioned = [x for x in (a.get("actioned") or []) if x in traj["artifacts"]]
        if actioned:
            continue                                       # carrier input is explicit — good
        produced = [x for x in _state_valid_artifacts(traj, ts)
                    if traj["artifacts"][x].get("originating_state") == ts]
        if produced:
            continue                                       # it built something new — fine
        hints.append(
            f"{fs} ─{aid}─→ {ts}: action declares no `actioned` input and {ts} "
            f"produced nothing. Either tag {aid} 'infra' (first-time build), add "
            f"the parent artifact(s) it used to action.actioned, or re-parent {aid}."
        )
    return hints


def _anchor_artifact_hints(traj: dict[str, Any]) -> list[str]:
    """Soft hints — every non-root state should own at least one concrete
    artifact that is the durable result of its parent action. States that are
    pure decisions/plans/brainstorms should be re-modeled as kind=decision
    actions that DON'T spawn a new state."""
    hints: list[str] = []
    for sid, s in traj["states"].items():
        if not s.get("parent_action"):
            continue                # root — exempt
        own = s.get("artifacts") or []
        own = [a for a in own if a in traj["artifacts"]]   # only counted if still in registry
        if not own:
            hints.append(
                f"{sid} ('{s.get('title','?')[:60]}'): no anchor artifact at all. "
                f"Register a concrete result (model / data / code / recipe / report / "
                f"eval_result / chart / log) of the parent action, OR re-model this "
                f"as a decision-kind action that doesn't spawn a new state."
            )
    return hints


def cmd_validate(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    errs = validate_tree(traj, allow_legacy=getattr(args, "allow_legacy_kinds", False))
    if errs:
        print(f"[trajectory] INVALID — {len(errs)} error(s):", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(f"[trajectory] OK — {len(traj['states'])}S {len(traj['actions'])}A {len(traj['observations'])}O {len(traj['artifacts'])} artifacts")
    chain_hints = _metric_chain_hints(traj)
    if chain_hints:
        print(f"[trajectory] {len(chain_hints)} chain hint(s) (soft; safe to ignore):")
        for h in chain_hints:
            print(f"  • {h}")
    anchor_hints = _anchor_artifact_hints(traj)
    if anchor_hints:
        print(f"[trajectory] {len(anchor_hints)} anchor-artifact hint(s) (soft):")
        for h in anchor_hints:
            print(f"  • {h}")
    continuity_hints = _artifact_continuity_hints(traj)
    if continuity_hints:
        print(f"[trajectory] {len(continuity_hints)} artifact-continuity hint(s) (soft; suspicious S→S links):")
        for h in continuity_hints:
            print(f"  • {h}")
    wrong, _ = lineage_report(traj)
    if wrong:
        print(f"[trajectory] {len(wrong)} wrong branch point(s) — see 'trajectory check':")
        for h in wrong:
            print(f"  • {h}")
    terminal_hints = _terminal_continuation_hints(traj)
    if terminal_hints:
        print(f"[trajectory] {len(terminal_hints)} terminal-status hint(s) (soft; paused/dead_end must be terminal):")
        for h in terminal_hints:
            print(f"  • {h}")
    return 0


# ---------- check: will it load and read right elsewhere ----------

CARD = ".research/project.json"
CARD_STANDARD = "research-log/1"
NOTE_SUFFIXES = {".md", ".markdown", ".txt"}


def _structure_problems(traj: dict[str, Any]) -> list[str]:
    """What validate allows and a reader of the file cannot make sense of."""
    out: list[str] = []
    by_action: dict[str, list[str]] = {}
    for oid, o in traj["observations"].items():
        by_action.setdefault(o.get("from_action"), []).append(oid)
        sid = o.get("leads_to_state")
        if sid and (traj["states"].get(sid) or {}).get("parent_action") != o.get("from_action"):
            out.append(f"{oid} leads to {sid}, but {sid}.parent_action is not {o.get('from_action')}")
        if not o.get("verdict"):
            out.append(f"{oid} has no verdict, so it will show as neutral")
    for aid, a in traj["actions"].items():
        n = len(by_action.get(aid, []))
        if n == 0 and a.get("status") != "in_progress":
            out.append(f"{aid} has no observation (log one with verdict 'pending', or set status in_progress)")
        if n > 1:
            out.append(f"{aid} has {n} observations; only the last one's verdict will show")
    for sid, st in traj["states"].items():
        pa = st.get("parent_action")
        if pa and not any(o.get("leads_to_state") == sid for o in traj["observations"].values()):
            out.append(f"{sid} comes from {pa}, but no observation leads to it")
    for part in ("states", "actions", "observations"):
        for nid, n in traj[part].items():
            try:
                datetime.fromisoformat(str(n.get("created_at")).replace("Z", "+00:00"))
            except ValueError:
                out.append(f"{nid}.created_at is not an ISO date: {n.get('created_at')!r}")
    cur, seen = traj["current_state"], set()
    while cur in traj["states"] and cur not in seen:
        seen.add(cur)
        pa = traj["states"][cur].get("parent_action")
        cur = (traj["actions"].get(pa) or {}).get("from_state") if pa else None
    if cur in seen:
        out.append(f"the line back from {traj['current_state']} loops at {cur}")
    if _is_failed(traj, traj["current_state"]):
        out.append(f"current_state {traj['current_state']} was made by a failed step; jump {_state_before(traj, traj['current_state'])}")
    return out


def _card_problems(repo: Path, traj: dict[str, Any]) -> list[str]:
    """.research/project.json, if there is one (research-log/1)."""
    f = repo / CARD
    if not f.exists():
        return []
    try:
        card = json.loads(f.read_text("utf-8"))
    except (OSError, ValueError) as e:
        return [f"{CARD}: not valid JSON ({e})"]
    if not isinstance(card, dict):
        return [f"{CARD}: not a JSON object"]
    out = [f"{CARD}: '{k}' is missing" for k in ("standard", "name", "trajectory", "updated") if not card.get(k)]
    if card.get("standard") and not re.fullmatch(r"research-log/1(\.\d+)?", str(card["standard"])):
        out.append(f"{CARD}: standard is {card['standard']!r}; readers of {CARD_STANDARD} will show it as plain text")
    ids = set(traj["states"]) | set(traj["actions"]) | set(traj["observations"])

    def rows(key: str) -> list[dict[str, Any]]:
        v = card.get(key)
        if v is not None and not (isinstance(v, list) and all(isinstance(x, dict) for x in v)):
            out.append(f"{CARD}: '{key}' must be a list of objects")
            return []
        return v or []

    for i, b in enumerate(rows("board")):
        name = b.get("id") or f"board[{i}]"
        if not b.get("text"):
            out.append(f"{CARD}: {name} has no text")
        if b.get("state") not in {"todo", "doing", "blocked", "done"}:
            out.append(f"{CARD}: {name} state must be todo, doing, blocked or done (got {b.get('state')!r})")
        if b.get("state") == "blocked" and not b.get("why"):
            out.append(f"{CARD}: {name} is blocked without a why")
        if b.get("ref") and b["ref"] not in ids:
            out.append(f"{CARD}: {name} refers to {b['ref']}, which is not in the trajectory")
    root = repo.resolve()
    for n in rows("notes"):
        rel = str(n.get("path") or "")
        full = (root / rel).resolve()
        if not rel or Path(rel).is_absolute() or not full.is_relative_to(root):
            out.append(f"{CARD}: note path {rel!r} must be relative and inside the repo")
        elif not full.is_file():
            out.append(f"{CARD}: note {rel} does not exist")
        elif full.suffix.lower() not in NOTE_SUFFIXES:
            out.append(f"{CARD}: note {rel} must be Markdown or text to be shown")
    for link in rows("links"):
        if not re.match(r"https?://", str(link.get("url") or ""), re.I):
            out.append(f"{CARD}: link {link.get('url')!r} is not an http(s) address")
    if "parent" in card:
        out += _parent_problems(repo, card.get("parent"))
    return out


def _slug(s: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (s or "").lower())).strip("-")


def _parent_problems(repo: Path, parent: Any) -> list[str]:
    """A sub-project (research-log/1.2) names its parent, and lives inside the
    parent's folder: some folder above this one has a project.json whose name
    (or its slug, the workbench key) is that parent. A viewer adopts the
    sub-project only through that match, so a typo here hides it."""
    if not isinstance(parent, str) or not parent.strip():
        return [f"{CARD}: 'parent' must be the parent project's name or key"]
    want = parent.strip()
    for up in list(repo.resolve().parents)[:4]:
        f = up / CARD
        if not f.is_file():
            continue
        try:
            name = str(json.loads(f.read_text("utf-8")).get("name") or "")
        except (OSError, ValueError):
            continue
        if want in (name, _slug(name)) or _slug(want) == _slug(name):
            return []
        return [f"{CARD}: parent {want!r} does not match the project above it ({up}: name {name!r}, "
                f"key {_slug(name)!r})"]
    return [f"{CARD}: parent {want!r} is set, but no folder above this one has a {CARD}; "
            "a sub-project lives inside its parent's folder"]


_CHANGE = re.compile(r"\d\s*(?:%|[a-zA-Z]{1,3})?\s*(?:to\b|→|->)\s*[-+−]?\d|(?<![\w.+])\+\d")


def _reading_hints(traj: dict[str, Any]) -> list[str]:
    """Legal, and will read worse than it could: no time, no direction."""
    out: list[str] = []
    obs = {o.get("from_action"): o for o in traj["observations"].values()}
    at: dict[str, list[str]] = {}
    for aid, a in traj["actions"].items():
        if "happened" not in a:
            at.setdefault(str(a.get("created_at")), []).append(aid)
    for when, ids in at.items():
        if len(ids) > 1:
            out.append(f"{', '.join(ids)} were logged at one moment ({when}) and do not say when they happened; "
                       "if a record does, set action.happened")
    for aid, a in traj["actions"].items():
        o = obs.get(aid) or {}
        pm = o.get("primary_metric")
        if isinstance(pm, dict):
            if not isinstance(pm.get("higher_is_better"), bool):
                out.append(f"{o['id']}: primary_metric '{pm.get('name')}' has no higher_is_better, so no gain can be read from it")
            cur, seen = a.get("from_state"), {aid}
            while cur in traj["states"]:
                prev = traj["states"][cur].get("parent_action")
                if not prev or prev in seen:
                    break
                seen.add(prev)
                was = (obs.get(prev) or {}).get("primary_metric")
                if isinstance(was, dict) and was.get("name") == pm.get("name"):
                    if was.get("unit") != pm.get("unit"):
                        out.append(f"{o['id']}: '{pm['name']}' is in {pm.get('unit')!r} here and {was.get('unit')!r} at "
                                   f"{obs[prev]['id']}, so the two are not compared")
                    break
                cur = (traj["actions"].get(prev) or {}).get("from_state")
        elif o.get("verdict") == "success" and _CHANGE.search(o.get("title") or ""):
            out.append(f"{o['id']}: the result states a change ('{o['title'][:60]}') and has no primary_metric to measure it by")
    return out


_ISO = r"20\d\d-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?"
_DATED = re.compile(rf"^(?:#{{1,6}}\s.*\b{_ISO}\b|\s*\|\s*\**{_ISO}\b|\s*(?:[-*+]|\d+[.)])?\s*[*_]*\[?{_ISO}\b)", re.M)


def _note_hints(repo: Path) -> list[str]:
    """Notes a log can be read from are dated ones."""
    try:
        card = json.loads((repo / CARD).read_text("utf-8"))
        notes = [n for n in card.get("notes") or [] if isinstance(n, dict)]
    except (OSError, ValueError, AttributeError):
        return []
    out: list[str] = []
    for n in notes:
        kind, rel = n.get("kind"), str(n.get("path") or "")
        f = repo / rel
        if kind not in {"decisions", "ledger", "notes"} or not f.is_file():
            continue
        text = f.read_text("utf-8", errors="replace")
        if not _DATED.search(text):
            out.append(f"{rel}: no dated heading, row or item (YYYY-MM-DD), so nothing in it shows in a log")
        if kind == "decisions":
            head = next((x.lower() for x in text.splitlines() if x.lstrip().startswith("|")), "")
            if "date" not in head or "decision" not in head:
                out.append(f"{rel}: the table needs the columns Date and Decision")
    return out


NOTE_TEMPLATES = {
    "decisions.md": """# Decisions and changes of direction

What was believed, what changed it, and what was done instead. Newest last. Only what a record shows; step ids link to the map.

| Date | Before | What changed it | Decision | Step |
|---|---|---|---|---|

## Claims withdrawn or corrected

| Claim | What was wrong | Found |
|---|---|---|
""",
    "reflection.md": """# Reflection

What paid off, what misled, open risks. Monthly, or when the direction changes. Every number names its step.

## What paid off

## What did not

## Where we misled ourselves

## Open risks
""",
    "ideas.md": """# Ideas not tried yet

One idea per heading. An idea leaves this file when its test is a trajectory step.

""",
}


def cmd_notes(args) -> int:
    """Make the .research files that are missing. Never touches one that is there."""
    repo = Path(args.repo).resolve()
    d = repo / ".research"
    d.mkdir(exist_ok=True)
    made: list[str] = []
    for name, text in NOTE_TEMPLATES.items():
        if not (d / name).exists():
            (d / name).write_text(text, "utf-8")
            made.append(name)
    if not (repo / CARD).exists():
        card = {"standard": CARD_STANDARD, "name": repo.name, "one_line": "", "status": "active",
                "trajectory": TRAJECTORY_FILE, "focus": "", "updated": datetime.now().strftime("%Y-%m-%d"), "board": [],
                "notes": [{"title": "Decisions and changes of direction", "path": ".research/decisions.md", "kind": "decisions"},
                          {"title": "Reflection", "path": ".research/reflection.md", "kind": "reflection"},
                          {"title": "Ideas not tried yet", "path": ".research/ideas.md", "kind": "ideas"}], "links": []}
        (repo / CARD).write_text(json.dumps(card, indent=1, ensure_ascii=False) + "\n", "utf-8")
        made.append("project.json")
    print(f"[trajectory] .research: made {', '.join(made)}" if made else "[trajectory] .research: nothing missing")
    return 0


def cmd_check(args) -> int:
    """Everything that decides whether this repo loads and reads right in a
    viewer that has only its files."""
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    bad, look = lineage_report(traj)
    look += _reading_hints(traj) + _note_hints(repo)
    rm, why = _load_roadmap(repo)
    rm_probs = _roadmap_problems(rm) if rm else ([why] if (repo / ROADMAP_REL).exists() else [])
    groups = [("file", validate_tree(traj, allow_legacy=True)), ("branch point", bad),
              ("structure", _structure_problems(traj)), ("project card", _card_problems(repo, traj)),
              ("roadmap", rm_probs)]
    if rm:
        look += [f"roadmap: {a}" for a in _roadmap_advice(rm, _roadmap_steps_since(repo, rm.get("updated", "")))]
    else:
        look.append(f"no {ROADMAP_REL}: start the road to the north star with `trajectory roadmap init --title ..`")
    n = sum(len(g) for _, g in groups)
    for name, items in groups:
        for x in items:
            print(f"[trajectory] {name}: {x}")
    if args.all:
        for x in look:
            print(f"[trajectory] look: {x}")
    elif look:
        print(f"[trajectory] {len(look)} more worth a look (check --all)")
    print(f"[trajectory] check: {n} problem(s)" if n else "[trajectory] check: OK")
    return 1 if n else 0


def cmd_show(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    nid = args.id
    for bucket in ("states", "actions", "observations", "artifacts"):
        if nid in traj[bucket]:
            print(json.dumps(traj[bucket][nid], indent=2, ensure_ascii=False))
            return 0
    print(f"[trajectory] no node with id '{nid}'", file=sys.stderr)
    return 1


# ---------- commands: Step 2 ----------

def _refuse_lineage(traj: dict[str, Any], proposal: dict[str, Any]) -> int:
    """Non-zero, with the reason said, if this step does not belong there."""
    act = proposal.get("action") or {}
    unknown = [x for x in act.get("informed_by") or [] if x not in traj["states"]]
    if unknown:
        print(f"[trajectory] refused: informed_by names no such state: {', '.join(unknown)}", file=sys.stderr)
        return 4
    problem = _lineage_problem(traj, proposal["from_state"], act)
    if problem:
        print(f"[trajectory] refused: {problem}", file=sys.stderr)
        return 4
    if (proposal.get("observation") or {}).get("verdict") == "dead_end" and proposal.get("new_state"):
        if not [a for a in proposal.get("artifacts") or []
                if (a.get("kind") or _infer_kind(Path(a.get("path", "")))) in ALLOWED_ARTIFACT_KIND]:
            print("[trajectory] refused: this step failed and made nothing, so it reaches no new state (s' = s). Set new_state "
                  "to null and keep the lesson in observation.summary and open_questions; or register what it made in "
                  "artifacts, if later work will use it.", file=sys.stderr)
            return 4
    return 0


def cmd_propose_sync(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    if args.template:
        tpl = json.loads(json.dumps(PROPOSAL_TEMPLATE))  # deep copy
        tpl["from_state"] = _state_before(traj, traj["current_state"])
        print(json.dumps(tpl, indent=2, ensure_ascii=False))
        return 0
    if not args.from_json:
        print("[trajectory] propose-sync requires --from-json <file|-> (or --template to print one)", file=sys.stderr)
        return 2
    try:
        proposal = _read_proposal_input(args.from_json)
    except (OSError, json.JSONDecodeError) as e:
        print(f"[trajectory] cannot read proposal: {e}", file=sys.stderr)
        return 2
    if not isinstance(proposal, dict):
        print("[trajectory] proposal must be a JSON object", file=sys.stderr)
        return 2
    proposal.setdefault("kind", "sync_proposal")
    proposal.setdefault("schema_version", SCHEMA_VERSION)
    proposal.setdefault("from_state", _state_before(traj, traj["current_state"]))
    proposal.setdefault("created_at", utc_now())
    # Where the tree stood when this was written. An explicit from_state is how
    # a tree branches and is not drift; the tree moving on since is.
    proposal["authored_at"] = traj["current_state"]
    errs = _validate_proposal(proposal)
    if errs:
        print("[trajectory] invalid proposal:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    if proposal["from_state"] not in traj["states"]:
        print(f"[trajectory] from_state '{proposal['from_state']}' not in tree", file=sys.stderr)
        return 1
    rerrs = _roadmap_block_errors(repo, proposal)
    if rerrs:
        print("[trajectory] invalid proposal:", file=sys.stderr)
        for e in rerrs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    refusal = _refuse_lineage(traj, proposal)
    if refusal:
        return refusal
    hint = _lineage_hint(traj, proposal["from_state"], proposal["action"])
    if hint:
        print(f"[trajectory] branch point: {hint}", file=sys.stderr)
    if load_pending(repo) is not None and not args.force:
        print("[trajectory] a pending proposal already exists. Use --force to overwrite, or run 'discard' first.", file=sys.stderr)
        return 1
    # Drop non-artifacts by default. Two cuts:
    #   1) Only durable deliverables are artifacts: dataset / model / adapter /
    #      prompt / config / code. Eval results, logs, charts, reports and
    #      notebooks are NOT artifacts — eval numbers belong in observation
    #      metrics; logs in outputs/logs/.
    #   2) `kind: code` under `scripts/`, `notebooks/`, `tmp/`, `experimental/`
    #      is throwaway/one-off — register permanent code (harness, agents,
    #      engine, training, RL, frontend, tests) only. Override with
    #      --keep-scripts when a utility script IS the permanent deliverable.
    raw_arts = proposal.get("artifacts") or []
    if raw_arts:
        keep, dropped_scripts, dropped_invalid = [], [], []
        for a in raw_arts:
            kind, path = a.get("kind"), a.get("path", "")
            inferred = kind or _infer_kind(Path(path))
            if inferred not in ALLOWED_ARTIFACT_KIND:
                dropped_invalid.append(a); continue
            if (inferred == "code" and _is_transient_code(path)
                    and not getattr(args, "keep_scripts", False)):
                dropped_scripts.append(a); continue
            keep.append(a)
        if dropped_scripts or dropped_invalid:
            proposal["artifacts"] = keep
        if dropped_invalid:
            print(f"[trajectory] dropped {len(dropped_invalid)} non-deliverable artifact(s) "
                  f"(only {sorted(ALLOWED_ARTIFACT_KIND)} count as artifacts; eval results/logs/charts/reports go elsewhere):", file=sys.stderr)
            for a in dropped_invalid:
                print(f"  · {a.get('path','?')} ({a.get('kind') or _infer_kind(Path(a.get('path','')))})", file=sys.stderr)
        if dropped_scripts:
            print(f"[trajectory] dropped {len(dropped_scripts)} transient-code artifact(s) "
                  f"under {_transient_hint()} (convention; pass --keep-scripts to override):",
                  file=sys.stderr)
            for a in dropped_scripts:
                print(f"  · {a.get('path','?')}", file=sys.stderr)
    save_pending(repo, proposal)
    print(f"[trajectory] proposal saved → {pending_path(repo)}")
    act_t = proposal["action"]["title"]
    obs_t = proposal["observation"]["title"]
    ns = proposal.get("new_state")
    ns_label = f" → new state '{ns['title']}'" if ns else " (no new state)"
    print(f"[trajectory] {proposal['from_state']} → A:'{act_t}' → O:'{obs_t}'{ns_label}")
    arts = proposal.get("artifacts") or []
    if arts:
        print(f"[trajectory] artifacts: {', '.join(a['path'] for a in arts)}")
    print("[trajectory] run 'trajectory commit' to accept, or 'trajectory discard' to drop.")
    return 0


def cmd_pending(args) -> int:
    repo = Path(args.repo).resolve()
    pending = load_pending(repo)
    if pending is None:
        print("[trajectory] no pending proposal")
        return 1
    print(json.dumps(pending, indent=2, ensure_ascii=False))
    return 0


def cmd_discard(args) -> int:
    repo = Path(args.repo).resolve()
    if delete_pending(repo):
        print("[trajectory] pending proposal discarded")
        return 0
    print("[trajectory] no pending proposal")
    return 1


def cmd_commit(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    pending = load_pending(repo)
    if pending is None:
        print("[trajectory] no pending proposal to commit. Run 'propose-sync' first.", file=sys.stderr)
        return 1
    errs = _validate_proposal(pending)
    if errs:
        print("[trajectory] pending proposal is invalid:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    from_state = pending["from_state"]
    if from_state not in traj["states"]:
        print(f"[trajectory] proposal from_state '{from_state}' missing from tree", file=sys.stderr)
        return 1
    authored = pending.get("authored_at", from_state)
    if authored != traj["current_state"] and not args.allow_drift:
        print(f"[trajectory] DRIFT: proposal was authored when current_state was {authored}; it is now {traj['current_state']}.", file=sys.stderr)
        print("[trajectory] check that its from_state still holds, then discard + re-author, or pass --allow-drift.", file=sys.stderr)
        return 1
    rerrs = _roadmap_block_errors(repo, pending)
    if rerrs:
        print("[trajectory] pending proposal is invalid:", file=sys.stderr)
        for e in rerrs:
            print(f"  - {e}", file=sys.stderr)
        return 1
    refusal = _refuse_lineage(traj, pending)
    if refusal:
        return refusal

    now = utc_now()
    a_id = _next_id(traj, "A")
    o_id = _next_id(traj, "O")
    new_state_node = pending.get("new_state")
    s_id: str | None = _next_id(traj, "S") if new_state_node else None

    action_node = {
        "id": a_id, "type": "action",
        "title": pending["action"]["title"],
        "hypothesis": pending["action"].get("hypothesis", "") or "",
        "commands": pending["action"].get("commands", []) or [],
        "from_state": from_state,
        "created_at": now,
        "status": "complete",
        "tags": pending["action"].get("tags", []) or [],
        "amend_history": [],
    }
    a_dev_doc = pending["action"].get("dev_doc")
    if isinstance(a_dev_doc, str) and a_dev_doc.strip() and not a_dev_doc.startswith("<"):
        action_node["dev_doc"] = a_dev_doc.strip()
    a_kind = pending["action"].get("kind")
    if a_kind in ALLOWED_ACTION_KIND:
        action_node["kind"] = a_kind
    if pending["action"].get("spent") is not None:
        action_node["spent"] = pending["action"]["spent"]
    # Rule 2 — the action declares which parent/sibling artifacts it operated
    # on; the child inherits ONLY these (validated against the registry).
    actioned = [aid for aid in (pending["action"].get("actioned") or [])
                if isinstance(aid, str) and aid in traj["artifacts"]]
    missing_actioned = [aid for aid in (pending["action"].get("actioned") or [])
                        if aid not in traj["artifacts"]]
    if actioned:
        action_node["actioned"] = actioned
    if pending["action"].get("happened") is not None:
        action_node["happened"] = pending["action"]["happened"]
    if pending["action"].get("builds_on"):
        action_node["builds_on"] = pending["action"]["builds_on"].strip()
    traj["actions"][a_id] = action_node
    obs_node = {
        "id": o_id, "type": "observation",
        "title": pending["observation"]["title"],
        "summary": pending["observation"].get("summary", "") or "",
        "metrics": pending["observation"].get("metrics", {}) or {},
        "from_action": a_id,
        "created_at": now,
        "leads_to_state": s_id,
        "verdict": pending["observation"].get("verdict", "neutral"),
        "tags": pending["observation"].get("tags", []) or [],
        "amend_history": [],
    }
    pm = pending["observation"].get("primary_metric")
    if pm:
        obs_node["primary_metric"] = pm
    oq = pending["observation"].get("open_questions")
    if oq:
        obs_node["open_questions"] = [q for q in oq if not (isinstance(q, str) and q.startswith("<"))]
        if not obs_node["open_questions"]:
            del obs_node["open_questions"]
    o_dev_doc = pending["observation"].get("dev_doc")
    if isinstance(o_dev_doc, str) and o_dev_doc.strip() and not o_dev_doc.startswith("<"):
        obs_node["dev_doc"] = o_dev_doc.strip()
    traj["observations"][o_id] = obs_node
    traj["edges"].append({"from": from_state, "to": a_id, "kind": "executes"})
    traj["edges"].append({"from": a_id, "to": o_id, "kind": "yields"})
    # What it used from, and learned from, other branches.
    line = {sid for (kind, sid, _t) in _path_from_root(traj, from_state) if kind == "S"} | {from_state}
    used = list(dict.fromkeys(traj["artifacts"][x].get("originating_state") for x in actioned))
    for origin in used:
        if origin in traj["states"] and origin not in line:
            traj["edges"].append({"from": origin, "to": a_id, "kind": "transitions"})
            print(f"[trajectory] cross-link {origin} → {a_id} (uses something made there)")
    for src in dict.fromkeys(pending["action"].get("informed_by") or []):
        if src not in line and src not in used:
            traj["edges"].append({"from": src, "to": a_id, "kind": "transitions", "note": "informed by"})

    # Inherited artifacts = the ones the action actioned (Rule 2). The child
    # starts from these; produced artifacts (Rule 3) are appended below.
    inherited = list(dict.fromkeys(actioned))
    if s_id is not None:
        git = get_git_info(repo)
        new_state_record = {
            "id": s_id, "type": "state",
            "title": new_state_node["title"],
            "summary": new_state_node.get("summary", "") or "",
            "created_at": now,
            "parent_action": a_id,
            "git": git,
            "artifacts": list(inherited),
            "status": new_state_node.get("status") or "default",
            "tags": new_state_node.get("tags", []) or [],
            "amend_history": [],
        }
        ki = new_state_node.get("known_issues")
        if ki:
            cleaned = [q for q in ki if not (isinstance(q, str) and q.startswith("<"))]
            if cleaned:
                new_state_record["known_issues"] = cleaned
        s_dev_doc = new_state_node.get("dev_doc")
        if isinstance(s_dev_doc, str) and s_dev_doc.strip() and not s_dev_doc.startswith("<"):
            new_state_record["dev_doc"] = s_dev_doc.strip()
        traj["states"][s_id] = new_state_record
        traj["edges"].append({"from": o_id, "to": s_id, "kind": "transitions"})
        state_owner = s_id
    else:
        state_owner = from_state

    added_arts: list[str] = []
    skipped_arts: list[str] = []
    dropped_invalid: list[str] = []
    for art in pending.get("artifacts") or []:
        art_path_rel = Path(art["path"])
        abs_path = (repo / art_path_rel).resolve() if not art_path_rel.is_absolute() else art_path_rel.resolve()
        kind = art.get("kind") or _infer_kind(art_path_rel)
        if kind not in ALLOWED_ARTIFACT_KIND:
            dropped_invalid.append(f"{art_path_rel} ({kind})")
            continue
        size: int | None = None
        if abs_path.exists() and abs_path.is_file():
            try:
                size = abs_path.stat().st_size
            except OSError:
                size = None
        art_id = _artifact_id_from_path(repo, art_path_rel)
        if art_id in traj["artifacts"]:
            # A step with no state of its own changed it where it stands.
            known = traj["artifacts"][art_id]
            if state_owner != known["originating_state"] and state_owner not in known.get("modified_at", []):
                known.setdefault("modified_at", []).append(state_owner)
            if art_id not in traj["states"][state_owner]["artifacts"]:
                traj["states"][state_owner]["artifacts"].append(art_id)
            skipped_arts.append(f"{art_id} (registered under {known['originating_state']}; recorded as modified at {state_owner})")
            continue
        traj["artifacts"][art_id] = {
            "id": art_id,
            "path": str(art_path_rel),
            "kind": kind,
            "created_at": now,
            "originating_state": state_owner,
            "size_bytes": size,
            "checksum": None,
            "description": art.get("description", "") or "",
            "tags": art.get("tags", []) or [],
        }
        traj["states"][state_owner]["artifacts"].append(art_id)
        added_arts.append(art_id)

    # A failed step does not move the project: the next one starts where this
    # one did, unless it names this state because it uses what was made here.
    moved = s_id is not None and obs_node["verdict"] != "dead_end"
    if moved:
        traj["current_state"] = s_id

    # Rule 1 — the state this commit writes must own >=1 valid-kind artifact
    # (inherited via `actioned` and/or produced this step). Root is exempt.
    if traj["states"][state_owner].get("parent_action") and not _state_valid_artifacts(traj, state_owner):
        print(f"[trajectory] commit refused: {state_owner} would own no valid-kind artifact.", file=sys.stderr)
        print(f"[trajectory] every non-root state needs >=1 of {sorted(ALLOWED_ARTIFACT_KIND)} — either", file=sys.stderr)
        print("[trajectory]   • register a produced artifact in proposal.artifacts (Rule 3), or", file=sys.stderr)
        print("[trajectory]   • list the parent artifact(s) the action used in action.actioned (Rule 2), or", file=sys.stderr)
        print("[trajectory]   • set new_state to null if this step produced nothing (model it as a decision).", file=sys.stderr)
        return 3

    # final integrity check — tolerate pre-existing legacy artifacts elsewhere
    # in the tree (Rule 1 for THIS state is already enforced strictly above).
    final_errs = validate_tree(traj, allow_legacy=True)
    if final_errs:
        print("[trajectory] commit would produce invalid tree; aborting:", file=sys.stderr)
        for e in final_errs:
            print(f"  - {e}", file=sys.stderr)
        return 3

    save(repo, traj)
    roadmap_line = _apply_roadmap_block(repo, pending, s_id or a_id)
    delete_pending(repo)
    chain = f"{from_state} → {a_id} → {o_id}" + (f" → {s_id}" if s_id else "")
    print(f"[trajectory] committed: {chain}")
    if roadmap_line:
        print(f"[trajectory] {roadmap_line}")
    else:
        rm, _ = _load_roadmap(repo)
        since = _roadmap_steps_since(repo, (rm or {}).get("updated", "")) if rm else 0
        if since >= ROADMAP_STALE_STEPS:
            print(f"[trajectory] roadmap: {since} steps since it was updated ({rm.get('updated')}) — "
                  "move the item this work belongs to (`trajectory roadmap set <ID> --status .. --evidence .. --next ..`)")
    if added_arts:
        print(f"[trajectory] artifacts registered: {', '.join(added_arts)}")
    if inherited:
        print(f"[trajectory] artifacts inherited (actioned): {', '.join(inherited)}")
    for s in skipped_arts:
        print(f"[trajectory] artifact: {s}")
    if dropped_invalid:
        print(f"[trajectory] dropped {len(dropped_invalid)} non-deliverable artifact(s) "
              f"(only {sorted(ALLOWED_ARTIFACT_KIND)} are artifacts; eval numbers go in observation.metrics):", file=sys.stderr)
        for d in dropped_invalid:
            print(f"  · {d}", file=sys.stderr)
    if missing_actioned:
        print(f"[trajectory] WARN: actioned referenced {len(missing_actioned)} unknown artifact id(s) "
              f"(ignored): {', '.join(missing_actioned)}", file=sys.stderr)
    if moved:
        print(f"[trajectory] current_state advanced to {s_id}")
    elif obs_node["verdict"] == "dead_end":
        print(f"[trajectory] failed step: current_state stays at {traj['current_state']}")
    _maybe_render(repo)
    _maybe_progress(repo)
    return 0


def cmd_jump(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    if args.list or args.state_id == "--list":
        print("[trajectory] all states:")
        for sid, node in sorted(traj["states"].items(), key=lambda kv: int(kv[0][1:])):
            marker = " * " if sid == traj["current_state"] else "   "
            g = (node.get("git") or {}).get("commit") or "no-git"
            print(f"{marker}{sid:>4}  [{node.get('status','?'):<8}]  {node.get('title','?')}  @{g[:8]}")
        return 0
    target = args.state_id
    if target is None:
        print("[trajectory] jump requires a state id (e.g. 'jump S2') or --list", file=sys.stderr)
        return 2
    if not ID_PATTERNS["S"].match(target):
        print(f"[trajectory] '{target}' is not a state id (expected S<n>)", file=sys.stderr)
        return 2
    if target not in traj["states"]:
        print(f"[trajectory] state '{target}' not found", file=sys.stderr)
        return 1
    prev = traj["current_state"]
    if target == prev:
        print(f"[trajectory] already at {target}; no-op")
        return 0
    if load_pending(repo) is not None:
        print(f"[trajectory] warning: a pending proposal exists (authored from {prev}). It will not auto-update; commit will refuse unless --allow-drift.")
    traj["current_state"] = target
    save(repo, traj)
    node = traj["states"][target]
    print(f"[trajectory] jumped: {prev} → {target}")
    print(f"[trajectory] === RELOAD CONTEXT ===")
    print(f"  title:   {node.get('title','?')}")
    print(f"  status:  {node.get('status','?')}")
    if node.get("summary"):
        print(f"  summary: {node['summary']}")
    g = node.get("git") or {}
    if g.get("commit"):
        print(f"  git:     {g['commit'][:8]} on {g.get('branch') or '?'}{'  [dirty when recorded]' if g.get('dirty') else ''}")
        print(f"  (to recreate this code state: git checkout {g['commit'][:12]})")
    arts = node.get("artifacts", [])
    if arts:
        print("  artifacts:")
        for aid in arts:
            a = traj["artifacts"].get(aid, {})
            print(f"    - {aid}: {a.get('path','?')}  [{a.get('kind','?')}]")
    chain = _path_from_root(traj, target)
    if chain:
        print("  path from root:")
        print("    " + "  →  ".join(f"{kind}:{nid}" for kind, nid, _ in chain))
    print(f"[trajectory] next propose-sync will branch FROM {target}.")
    return 0


def _coerce_value(s: str) -> Any:
    try:
        return json.loads(s)
    except (ValueError, json.JSONDecodeError):
        return s


def cmd_amend(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    nid = args.id
    bucket_name: str | None = None
    for bn in ("states", "actions", "observations", "artifacts"):
        if nid in traj[bn]:
            bucket_name = bn
            break
    if bucket_name is None:
        print(f"[trajectory] no node with id '{nid}'", file=sys.stderr)
        return 1
    if not args.reason:
        print("[trajectory] amend requires --reason", file=sys.stderr)
        return 2

    sets: dict[str, Any] = {}
    for kv in args.set or []:
        if "=" not in kv:
            print(f"[trajectory] --set expects key=value, got: {kv}", file=sys.stderr)
            return 2
        k, _, v = kv.partition("=")
        sets[k] = _coerce_value(v)

    if args.from_json:
        try:
            patch = _read_proposal_input(args.from_json)
        except (OSError, json.JSONDecodeError) as e:
            print(f"[trajectory] cannot read patch: {e}", file=sys.stderr)
            return 2
        if not isinstance(patch, dict):
            print("[trajectory] --from-json patch must be a JSON object", file=sys.stderr)
            return 2
        sets.update(patch)

    if not sets:
        print("[trajectory] amend requires at least one --set or --from-json", file=sys.stderr)
        return 2

    forbidden = {"id", "type", "created_at", "amend_history"}
    if bucket_name == "states":
        forbidden |= {"parent_action"}
    elif bucket_name == "actions":
        # action.from_state IS now reparentable (rare correction — wrongly
        # attached branch). Validity is checked below.
        pass
    elif bucket_name == "observations":
        forbidden |= {"from_action", "leads_to_state"}
    # Artifacts: originating_state IS now amendable so misclassified artifacts
    # can be moved to the state they actually belong to (e.g. early-backfill
    # mistakes). The state-array sync happens below.
    for k in sets:
        if k in forbidden:
            print(f"[trajectory] field '{k}' cannot be amended on {bucket_name[:-1]}; use a new branch instead", file=sys.stderr)
            return 2

    node = traj[bucket_name][nid]
    snapshot = {k: v for k, v in node.items() if k != "amend_history"}
    for k, v in sets.items():
        node[k] = v
    # When an action's from_state is changed, validate the new state exists
    # and update the corresponding "executes" edge in the edges[] array so
    # it matches the new linkage.
    if bucket_name == "actions" and "from_state" in sets:
        new_origin = sets["from_state"]
        if new_origin not in traj["states"]:
            print(f"[trajectory] new from_state '{new_origin}' is not a known state", file=sys.stderr)
            return 2
        for e in traj.get("edges", []):
            if e.get("kind") == "executes" and e.get("to") == nid:
                e["from"] = new_origin
    # When an artifact's originating_state is changed, update the source state's
    # `artifacts` array (remove) and the new state's array (add).
    if bucket_name == "artifacts" and "originating_state" in sets:
        old_origin = snapshot.get("originating_state")
        new_origin = sets["originating_state"]
        if new_origin not in traj["states"]:
            print(f"[trajectory] new originating_state '{new_origin}' is not a known state", file=sys.stderr)
            return 2
        if old_origin and old_origin in traj["states"]:
            traj["states"][old_origin]["artifacts"] = [a for a in traj["states"][old_origin].get("artifacts", []) if a != nid]
        new_arts = traj["states"][new_origin].setdefault("artifacts", [])
        if nid not in new_arts:
            new_arts.append(nid)

    if bucket_name != "artifacts":
        node.setdefault("amend_history", []).append({
            "at": utc_now(),
            "reason": args.reason,
            "before": snapshot,
        })
        traj["edges"].append({"from": nid, "to": nid, "kind": "amends"})

    if bucket_name == "actions" and {"from_state", "actioned", "builds_on"} & set(sets):
        problem = _lineage_problem(traj, node["from_state"], node)
        if problem:
            print(f"[trajectory] refused: {problem}", file=sys.stderr)
            return 4
    if bucket_name == "observations" and node.get("verdict") == "dead_end" and "verdict" in sets:
        sid = node.get("leads_to_state")
        for aid, a in traj["actions"].items():
            if a.get("from_state") == sid and _lineage_problem(traj, sid, a):
                print(f"[trajectory] look: {aid} starts from {sid}, which this now marks as failed. "
                      f"Move it: amend {aid} --set from_state={_state_before(traj, sid)} --reason …", file=sys.stderr)
        if traj["current_state"] == sid:
            print(f"[trajectory] look: current_state is {sid}, now a failed step's state; jump {_state_before(traj, sid)}", file=sys.stderr)
    errs = validate_tree(traj, allow_legacy=True)
    if errs:
        print("[trajectory] amend would produce invalid tree; aborting:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 3
    save(repo, traj)
    print(f"[trajectory] amended {nid}: {', '.join(sorted(sets.keys()))}")
    _maybe_render(repo)
    _maybe_progress(repo)
    return 0


# ---------------------------------------------------------------------------
# Helpers for destructive edits (merge / delete)
# ---------------------------------------------------------------------------

BACKUP_REL = ".ai_trajectory/backups"
BACKUP_MAX_KEEP = 20

# Paths considered transient — utility scripts, notebooks, temp dirs. By
# default we refuse to register `kind: code` artifacts under these prefixes
# because they tend to be throwaway / one-off / experiment-specific code that
# bloats the artifact registry without future-reference value. Only permanent
# source code earns a registry entry; which dirs those are is per-project, so
# both this tuple and the matching `permanent_code_hint` come from the active
# profile (see the profile/config layer above and `profiles/*.json`). The value
# below is the `ml-research` default, rebound by apply_config() at startup.
# Override per-call with --keep-scripts / --allow-script-code.
TRANSIENT_CODE_PREFIXES = ("scripts/", "notebooks/", "tmp/", "experimental/")


def _is_transient_code(path: str | Path) -> bool:
    p = str(path).lstrip("./")
    return any(p.startswith(pref) for pref in TRANSIENT_CODE_PREFIXES)


def _write_backup(repo: Path, op_kind: str, op_ids: list[str]) -> Path | None:
    """Snapshot the current `.ai_trajectory.json` before a destructive op
    (merge/delete). Filename encodes `<UTC>_<op>_<ids>.json`. Rotates: keeps
    the newest BACKUP_MAX_KEEP files in `.ai_trajectory/backups/`."""
    src = repo / TRAJECTORY_FILE
    if not src.exists():
        return None
    backup_dir = repo / BACKUP_REL
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = utc_now().replace(":", "-").replace("+00-00", "Z").rstrip("Z") + "Z"
    safe_ids = "_".join(op_ids)[:60]
    target = backup_dir / f"{ts}_{op_kind}_{safe_ids}.json"
    target.write_bytes(src.read_bytes())
    # Rotate
    existing = sorted(backup_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in existing[BACKUP_MAX_KEEP:]:
        try:
            old.unlink()
        except OSError:
            pass
    return target


def _append_devlog(repo: Path, lines: list[str]) -> Path | None:
    """Append a one-section note to today's `docs/daily/YYYY-MM-DD.md` so the
    written record stays in sync with destructive tree edits. Creates the
    daily file (with minimal header) and the `## Trajectory edits` section
    if they don't exist."""
    from datetime import date
    today = date.today().isoformat()
    daily_dir = repo / "docs" / "daily"
    if not daily_dir.exists():
        return None  # repo doesn't follow the daily-log convention; skip
    path = daily_dir / f"{today}.md"
    timestamp = utc_now()[:19] + "Z"
    block = [f"- `{timestamp}` — " + l for l in lines]
    header = "## Trajectory edits"
    if not path.exists():
        path.write_text(
            f"---\ndate: {today}\ntitle: \"Trajectory edits\"\ntags:\n  - tldr\n"
            f"  - trajectory\n---\n\n# {today} — Trajectory edits\n\n{header}\n\n"
            + "\n".join(block) + "\n",
            encoding="utf-8",
        )
        return path
    content = path.read_text(encoding="utf-8")
    if header in content:
        # Append under existing section
        content = content.rstrip() + "\n" + "\n".join(block) + "\n"
    else:
        content = content.rstrip() + f"\n\n{header}\n\n" + "\n".join(block) + "\n"
    path.write_text(content, encoding="utf-8")
    return path


def _node_summary_snapshot(node: dict[str, Any]) -> dict[str, Any]:
    """Compact snapshot for amend_history entries (drops verbose fields)."""
    keep = {"id", "title", "summary", "status", "verdict", "tags",
            "known_issues", "artifacts", "metrics", "parent_action",
            "from_action", "leads_to_state", "from_state", "dev_doc", "spent", "happened", "builds_on"}
    return {k: v for k, v in node.items() if k in keep}


def cmd_merge(args) -> int:
    """Merge ≥2 states into a primary. Folds artifacts/known_issues/tags into
    the primary; the parent-action+observation chains of the non-primaries
    are deleted (lost branching history is the cost of merging — use amend
    if you want to preserve provenance). Any descendant actions hanging off
    a non-primary state are re-parented to the primary so the subtree
    survives. Records a snapshot on the primary's amend_history."""
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    if not args.reason:
        print("[trajectory] merge requires --reason", file=sys.stderr)
        return 2

    ids = list(args.ids)
    if len(ids) < 2:
        print("[trajectory] merge requires ≥2 state ids", file=sys.stderr)
        return 2
    for sid in ids:
        if sid not in traj["states"]:
            print(f"[trajectory] '{sid}' is not a state id", file=sys.stderr)
            return 2

    primary = args.primary or sorted(ids, key=lambda s: int(s.lstrip("S") or 0))[0]
    if primary not in ids:
        print(f"[trajectory] --primary '{primary}' must be in the id list", file=sys.stderr)
        return 2
    others = [s for s in ids if s != primary]

    # Backup *before* any mutation so revert is always possible without
    # needing /tmp leftovers (the way the 2026-05-24 revert had to lean on).
    backup_path = _write_backup(repo, "merge", [primary] + others)

    primary_node = traj["states"][primary]
    # Snapshot the primary BEFORE folding others in, so amend_history captures
    # the pre-merge state of the surviving node (validator requires `before`).
    primary_before = _node_summary_snapshot(primary_node)
    merged_snapshots: list[dict[str, Any]] = []

    for sid in others:
        snode = traj["states"][sid]
        merged_snapshots.append(_node_summary_snapshot(snode))

        # 1. Fold the state's own narrative — title + summary. Without this,
        # the survivor's detail panel looks identical to pre-merge and the
        # folded state's story only lives buried in amend_history. We use the
        # same concat convention as actions/observations (`;` for titles,
        # `\n` for summaries — preserves bullet structure on both sides).
        if snode.get("title"):
            primary_title = (primary_node.get("title") or "").strip()
            s_title = snode["title"].strip()
            if s_title and s_title not in primary_title:
                primary_node["title"] = f"{primary_title}; {s_title}".strip("; ")
        if snode.get("summary"):
            primary_summary = (primary_node.get("summary") or "").rstrip()
            s_summary = snode["summary"].lstrip()
            if s_summary and s_summary not in primary_summary:
                sep = "\n" if primary_summary else ""
                primary_node["summary"] = primary_summary + sep + s_summary

        # 2. Fold artifacts (dedup)
        existing = set(primary_node.setdefault("artifacts", []))
        for aid in snode.get("artifacts", []):
            if aid not in existing:
                primary_node["artifacts"].append(aid)
                existing.add(aid)
            if aid in traj.get("artifacts", {}):
                traj["artifacts"][aid]["originating_state"] = primary

        # 3. Fold known_issues, tags (union)
        for issue in snode.get("known_issues", []) or []:
            primary_node.setdefault("known_issues", []).append(issue)
        for tag in snode.get("tags", []) or []:
            if tag not in primary_node.setdefault("tags", []):
                primary_node["tags"].append(tag)

        # 3. Re-parent any descendants hanging off this state (so we don't
        # orphan a whole subtree). Any action.from_state == sid gets moved.
        for aid, act in traj["actions"].items():
            if act.get("from_state") == sid:
                act["from_state"] = primary
        # Same for edges of kind=executes
        for e in traj.get("edges", []):
            if e.get("kind") == "executes" and e.get("from") == sid:
                e["from"] = primary

        # 4. Fold the merged state's parent action+observation INTO the
        # primary's parent action+observation (lossless: titles concat,
        # hypotheses/summaries concat, commands appended, metrics merged
        # with collision suffixing, tags unioned). Then drop the now-empty
        # A_X / O_X records.
        a_x_id = snode.get("parent_action")
        o_x_id = next(
            (oid for oid, o in traj["observations"].items()
             if o.get("leads_to_state") == sid),
            None,
        )
        a_p_id = primary_node.get("parent_action")
        o_p_id = next(
            (oid for oid, o in traj["observations"].items()
             if o.get("leads_to_state") == primary),
            None,
        )

        if a_x_id and a_x_id in traj["actions"] and a_p_id and a_p_id in traj["actions"]:
            a_x = traj["actions"][a_x_id]
            a_p = traj["actions"][a_p_id]
            a_p_before = _node_summary_snapshot(a_p)
            joined_title = f"{a_p.get('title','').strip()}; {a_x.get('title','').strip()}".strip("; ")
            a_p["title"] = joined_title
            if a_x.get("hypothesis"):
                sep = "\n" if a_p.get("hypothesis") else ""
                a_p["hypothesis"] = (a_p.get("hypothesis", "") + sep + a_x["hypothesis"]).strip()
            a_p["commands"] = (a_p.get("commands") or []) + (a_x.get("commands") or [])
            # Hours add up, but only where both sides recorded them: a sum over
            # one known and one unknown would read as the whole.
            both = [x["spent"] for x in (a_p, a_x) if isinstance(x.get("spent"), dict)]
            if both:
                total = {k: sum(x[k] for x in both) for k in SPENT_KEYS
                         if len(both) == 2 and all(k in x for x in both)}
                a_p.pop("spent", None)
                if total:
                    a_p["spent"] = total
            for tag in a_x.get("tags") or []:
                if tag not in a_p.setdefault("tags", []):
                    a_p["tags"].append(tag)
            a_p.setdefault("amend_history", []).append({
                "at": utc_now(),
                "reason": f"merge: folded action {a_x_id} into {a_p_id}",
                "before": a_p_before,
                "merged_from": _node_summary_snapshot(a_x),
            })
            traj["edges"].append({"from": a_p_id, "to": a_p_id, "kind": "amends"})

        if o_x_id and o_p_id and o_x_id in traj["observations"] and o_p_id in traj["observations"]:
            o_x = traj["observations"][o_x_id]
            o_p = traj["observations"][o_p_id]
            o_p_before = _node_summary_snapshot(o_p)
            joined_title = f"{o_p.get('title','').strip()}; {o_x.get('title','').strip()}".strip("; ")
            o_p["title"] = joined_title
            if o_x.get("summary"):
                sep = "\n" if o_p.get("summary") else ""
                o_p["summary"] = (o_p.get("summary", "") + sep + o_x["summary"]).strip()
            merged_metrics = dict(o_p.get("metrics") or {})
            for k, v in (o_x.get("metrics") or {}).items():
                if k in merged_metrics and merged_metrics[k] != v:
                    merged_metrics[f"{k}__from_{sid}"] = v
                elif k not in merged_metrics:
                    merged_metrics[k] = v
            o_p["metrics"] = merged_metrics
            for tag in o_x.get("tags") or []:
                if tag not in o_p.setdefault("tags", []):
                    o_p["tags"].append(tag)
            o_p.setdefault("amend_history", []).append({
                "at": utc_now(),
                "reason": f"merge: folded observation {o_x_id} into {o_p_id}",
                "before": o_p_before,
                "merged_from": _node_summary_snapshot(o_x),
            })
            traj["edges"].append({"from": o_p_id, "to": o_p_id, "kind": "amends"})

        # 5. Delete the merged state's now-redundant action+observation. (Their
        # content already lives in A_P / O_P after step 4. If the primary had
        # no parent action — i.e. primary is S0 — A_X / O_X get dropped
        # without a fold target; that's the documented edge case.)
        dropped = {sid}
        if a_x_id and a_x_id in traj["actions"]:
            traj["actions"].pop(a_x_id, None)
            dropped.add(a_x_id)
        if o_x_id and o_x_id in traj["observations"]:
            traj["observations"].pop(o_x_id, None)
            dropped.add(o_x_id)
        traj["edges"] = [
            e for e in traj.get("edges", [])
            if e.get("from") not in dropped and e.get("to") not in dropped
        ]

        # 6. Delete the state itself
        traj["states"].pop(sid, None)

    # 7. Record merge on primary's amend_history
    primary_node.setdefault("amend_history", []).append({
        "at": utc_now(),
        "reason": f"merge: {args.reason}",
        "before": primary_before,
        "merged_from": merged_snapshots,
    })
    traj["edges"].append({"from": primary, "to": primary, "kind": "amends"})

    # 8. If current_state pointed at a removed state, redirect to primary.
    if traj.get("current_state") in others:
        traj["current_state"] = primary

    errs = validate_tree(traj, allow_legacy=True)
    if errs:
        print("[trajectory] merge would produce invalid tree; aborting:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 3

    save(repo, traj)
    print(f"[trajectory] merged {','.join(others)} into {primary}")
    if backup_path:
        print(f"[trajectory] pre-mutation backup → {backup_path.relative_to(repo)}")
    devlog_path = _append_devlog(repo, [
        f"**merge** — merged the `{','.join(others)}` triplet"
        f"{'s' if len(others) > 1 else ''} into `{primary}` "
        f"(reason: {args.reason}). Lossless on all three nodes: state "
        f"(artifacts / known_issues / tags), action (title / hypothesis / "
        f"commands / tags), observation (title / summary / metrics / tags) "
        f"all merged into the survivor; descendants re-parented to `{primary}`."
    ])
    if devlog_path:
        print(f"[trajectory] logged edit to {devlog_path.relative_to(repo)}")
    _maybe_render(repo)
    _maybe_progress(repo)
    return 0


def cmd_delete(args) -> int:
    """Delete a state node plus its incoming action+observation. If the state
    has descendants (other actions where from_state == this), refuse unless
    --cascade is passed (which then recursively deletes the subtree)."""
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    if not args.reason:
        print("[trajectory] delete requires --reason", file=sys.stderr)
        return 2

    sid = args.id
    if sid not in traj["states"]:
        print(f"[trajectory] '{sid}' is not a state id", file=sys.stderr)
        return 2
    if sid == "S0":
        print("[trajectory] cannot delete root state S0", file=sys.stderr)
        return 2

    # Backup *before* any mutation so revert is always possible.
    backup_path = _write_backup(repo, "delete" + ("_cascade" if args.cascade else ""), [sid])

    # Collect the set of states to delete (leaf only by default, subtree if --cascade)
    to_delete_states: list[str] = [sid]
    if args.cascade:
        # BFS down through descendants
        frontier = [sid]
        seen = {sid}
        while frontier:
            nxt = []
            for s in frontier:
                for aid, act in traj["actions"].items():
                    if act.get("from_state") == s:
                        # action's observation may lead to a child state
                        for o in traj["observations"].values():
                            if o.get("from_action") == aid and o.get("leads_to_state"):
                                child = o["leads_to_state"]
                                if child in traj["states"] and child not in seen:
                                    seen.add(child)
                                    nxt.append(child)
                                    to_delete_states.append(child)
            frontier = nxt
    else:
        # Refuse if this state has any descendants
        has_child = any(
            act.get("from_state") == sid for act in traj["actions"].values()
        )
        if has_child:
            print(f"[trajectory] '{sid}' has descendant actions; pass --cascade "
                  f"to delete the subtree, or merge first", file=sys.stderr)
            return 2

    to_delete = set(to_delete_states)
    to_delete_actions: set[str] = set()
    to_delete_obs: set[str] = set()
    to_delete_artifacts: set[str] = set()

    for ds in to_delete_states:
        node = traj["states"][ds]
        # Incoming action+observation
        for oid, o in traj["observations"].items():
            if o.get("leads_to_state") == ds:
                to_delete_obs.add(oid)
        pa = node.get("parent_action")
        if pa and pa in traj["actions"]:
            to_delete_actions.add(pa)
        # If --cascade, also drop any descendant actions hanging off ds
        if args.cascade:
            for aid, act in traj["actions"].items():
                if act.get("from_state") == ds:
                    to_delete_actions.add(aid)
                    for oid, o in traj["observations"].items():
                        if o.get("from_action") == aid:
                            to_delete_obs.add(oid)
        # Artifacts originating from this state
        for art_id in list(node.get("artifacts", []) or []):
            to_delete_artifacts.add(art_id)

    # Snapshot for the dev log before mutation
    snapshot_blob = {
        "states": [
            _node_summary_snapshot(traj["states"][s]) for s in to_delete_states
        ],
        "actions": sorted(to_delete_actions),
        "observations": sorted(to_delete_obs),
        "artifacts": sorted(to_delete_artifacts),
    }
    # Cache fallback target for current_state BEFORE deletion (we lose this
    # info once the action row is gone). Fallback = the from_state of the
    # deleted root's parent_action (i.e. the state we came from to reach it).
    fallback_for_current = "S0"
    if traj.get("current_state") in to_delete:
        root_pa = snapshot_blob["states"][0].get("parent_action")
        if root_pa and root_pa in traj["actions"]:
            fallback_for_current = traj["actions"][root_pa].get("from_state", "S0")

    # Apply deletes
    for aid in to_delete_actions:
        traj["actions"].pop(aid, None)
    for oid in to_delete_obs:
        traj["observations"].pop(oid, None)
    for art in to_delete_artifacts:
        traj.get("artifacts", {}).pop(art, None)
    for ds in to_delete_states:
        traj["states"].pop(ds, None)

    dropped = to_delete | to_delete_actions | to_delete_obs | to_delete_artifacts
    traj["edges"] = [
        e for e in traj.get("edges", [])
        if e.get("from") not in dropped and e.get("to") not in dropped
    ]

    # If current_state was deleted, fall back to the parent state we cached
    # above (before the action row was removed).
    if traj.get("current_state") in to_delete:
        traj["current_state"] = (
            fallback_for_current if fallback_for_current in traj["states"] else "S0"
        )

    errs = validate_tree(traj, allow_legacy=True)
    if errs:
        print("[trajectory] delete would produce invalid tree; aborting:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 3

    save(repo, traj)
    cascade_note = " (cascade)" if args.cascade else ""
    print(f"[trajectory] deleted state(s) {','.join(to_delete_states)}{cascade_note}; "
          f"actions {','.join(sorted(to_delete_actions)) or '—'}; "
          f"observations {','.join(sorted(to_delete_obs)) or '—'}")
    if backup_path:
        print(f"[trajectory] pre-mutation backup → {backup_path.relative_to(repo)}")
    devlog_path = _append_devlog(repo, [
        f"**delete**{cascade_note} — removed states `{','.join(to_delete_states)}` "
        f"+ actions `{','.join(sorted(to_delete_actions)) or '—'}` "
        f"+ observations `{','.join(sorted(to_delete_obs)) or '—'}` "
        f"+ artifacts `{','.join(sorted(to_delete_artifacts)) or '—'}` "
        f"(reason: {args.reason})."
    ])
    if devlog_path:
        print(f"[trajectory] logged edit to {devlog_path.relative_to(repo)}")
    _maybe_render(repo)
    _maybe_progress(repo)
    return 0


def cmd_register_artifact(args) -> int:
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    art_path = Path(args.path)
    abs_path = (repo / art_path).resolve() if not art_path.is_absolute() else art_path.resolve()
    if not abs_path.exists() and not args.allow_missing:
        print(f"[trajectory] artifact path does not exist: {abs_path} (use --allow-missing to register anyway)", file=sys.stderr)
        return 1
    kind = args.kind or _infer_kind(art_path)
    if kind not in ALLOWED_ARTIFACT_KIND:
        print(f"[trajectory] invalid kind '{kind}'", file=sys.stderr)
        return 2
    # Convention: process logs belong in `outputs/logs/` next to the action's
    # commands; they don't need a registry entry. Refuse unless the user
    # explicitly opts in (e.g. when a log IS the deliverable — long benchmark
    # report, etc.).
    if kind == "log" and not getattr(args, "allow_log", False):
        print(f"[trajectory] refusing to register kind='log' artifact (process logs don't belong in the registry; "
              f"pass --allow-log if this log is itself the deliverable). path: {art_path}", file=sys.stderr)
        return 2
    # Convention: `kind: code` under transient prefixes (scripts/, notebooks/,
    # tmp/, experimental/) is throwaway. Register permanent code only: harness
    # (core/), agents/, engine, training/, rl/, frontend/, tests/. Override
    # with --allow-script-code for the rare case where a utility script IS the
    # permanent deliverable.
    if (kind == "code" and _is_transient_code(art_path)
            and not getattr(args, "allow_script_code", False)):
        print(f"[trajectory] refusing to register kind='code' artifact under "
              f"{_transient_hint()} (throwaway/utility code doesn't belong in the registry; "
              f"permanent code lives in {_permanent_code_hint()}; "
              f"pass --allow-script-code if this file is itself the permanent deliverable). path: {art_path}", file=sys.stderr)
        return 2
    size: int | None = None
    if abs_path.exists() and abs_path.is_file():
        try:
            size = abs_path.stat().st_size
        except OSError:
            size = None
    art_id = _artifact_id_from_path(repo, art_path)
    cur = traj["current_state"]
    if art_id in traj["artifacts"]:
        existing = traj["artifacts"][art_id]
        if existing.get("originating_state") == cur:
            print(f"[trajectory] artifact '{art_id}' already registered under {cur}; no-op")
            return 0
        print(f"[trajectory] artifact '{art_id}' already registered (originated at {existing.get('originating_state')}); use 'amend {art_id}' to update fields", file=sys.stderr)
        return 1
    if abs_path.exists():
        rel_path = os.path.relpath(str(abs_path), str(repo))
    else:
        rel_path = str(art_path)
    traj["artifacts"][art_id] = {
        "id": art_id,
        "path": rel_path,
        "kind": kind,
        "created_at": utc_now(),
        "originating_state": cur,
        "size_bytes": size,
        "checksum": None,
        "description": args.description or "",
        "tags": args.tag or [],
    }
    traj["states"][cur]["artifacts"].append(art_id)
    errs = validate_tree(traj, allow_legacy=True)
    if errs:
        print("[trajectory] register would produce invalid tree; aborting:", file=sys.stderr)
        for e in errs:
            print(f"  - {e}", file=sys.stderr)
        return 3
    save(repo, traj)
    print(f"[trajectory] registered: {art_id} → {rel_path}  [{kind}]  under {cur}")
    return 0


# ---------- commands: Step 3 (render) ----------

def _resolve_html_path(repo: Path, out: str | None) -> Path:
    if out:
        p = Path(out)
        return p if p.is_absolute() else (repo / p)
    return repo / DEFAULT_HTML_REL


def _collect_available_dev_docs(repo: Path) -> list[str]:
    """Return repo-relative paths for daily dev docs that exist on disk.
    The renderer uses this to surface a fallback dev_doc link when a node has
    no explicit dev_doc but its created_at date matches an existing daily file.
    """
    docs: list[str] = []
    daily_dir = repo / "docs" / "daily"
    if daily_dir.is_dir():
        for p in sorted(daily_dir.glob("*.md")):
            try:
                docs.append(str(p.relative_to(repo)))
            except ValueError:
                continue
    return docs


def _render_html(repo: Path, out_path: Path) -> tuple[bool, str]:
    """Render the HTML map. Returns (ok, message)."""
    traj = load(repo)
    if traj is None:
        return False, "no trajectory file"
    if not TEMPLATE_PATH.exists():
        return False, f"template missing at {TEMPLATE_PATH}"
    tmpl = TEMPLATE_PATH.read_text()
    repo_name = Path(traj.get("repo", str(repo))).name or "repo"
    available_dev_docs = _collect_available_dev_docs(repo)
    # Embed dev-doc list inside trajectory JSON so the template only has one
    # JSON-blob substitution to handle. Stripped on load if downstream tools
    # round-trip through this object (validate ignores unknown top-level keys
    # via the additionalProperties=false check — but render isn't a write path).
    render_payload = dict(traj)
    render_payload["__render__"] = {"available_dev_docs": available_dev_docs}
    json_str = json.dumps(render_payload, ensure_ascii=False)
    json_str = json_str.replace("</", "<\\/")  # script-tag safety
    # Dev-mode ontology (element categories, synthetic literals, formulas) comes
    # from the repo's resolved profile rather than being baked into the template.
    dev_cfg = {k: CONFIG.get(k, {}) for k in
               ("element_categories", "synthetic_literals", "kind_sub_icon",
                "formulas", "formula_icons")}
    dev_cfg["profile"] = CONFIG.get("name", DEFAULT_PROFILE)
    dev_cfg["categories"] = CONFIG.get("categories", [])
    # Drives VALID_KINDS in the UI — without it the renderer would filter every
    # non-ml-research artifact out of the badges, detail panel and Dev library.
    dev_cfg["artifact_kinds"] = sorted(ALLOWED_ARTIFACT_KIND)
    dev_json = json.dumps(dev_cfg, ensure_ascii=False).replace("</", "<\\/")
    # Copy-pasteable CLI prefix for the commands the UI prints. Resolved from
    # this file's own location so it stays correct wherever the plugin installs.
    cli_cmd = f"python3 {Path(__file__).resolve()}"
    html = (tmpl
            .replace("{{REPO_NAME}}", repo_name)
            .replace("{{GENERATED_AT}}", utc_now())
            .replace("{{DEV_CONFIG_JSON}}", dev_json)
            .replace("{{CLI_CMD_JSON}}", json.dumps(cli_cmd))
            .replace("{{TRAJECTORY_JSON}}", json_str))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(out_path, html)
    # The Brief page (index.html) is the landing view: TL;DR, live leads, the
    # trail to any leaf, a prunable S-A-O tree. It sits next to the map and
    # deep-links into it (trajectory_map.html#S12).
    if BRIEF_TEMPLATE_PATH.exists():
        brief_payload = dict(render_payload)
        brief_payload["__render__"] = dict(render_payload["__render__"],
                                           pitch=_progress_section(repo, "Project pitch"),
                                           findings=_progress_section(repo, "Recent notable findings"),
                                           map_file=out_path.name)
        brief_json = json.dumps(brief_payload, ensure_ascii=False).replace("</", "<\\/")
        brief = (BRIEF_TEMPLATE_PATH.read_text()
                 .replace("{{REPO_NAME}}", repo_name)
                 .replace("{{GENERATED_AT}}", utc_now())
                 .replace("{{TRAJECTORY_JSON}}", brief_json))
        _atomic_write(out_path.parent / "index.html", brief)
    if (repo / ROADMAP_REL).exists():
        _render_roadmap(repo, out_path.parent / "roadmap.html", out_path.name)
    return True, str(out_path)


# --------------------------------------------------------------------------
# Roadmap to north star — .research/roadmap.json (format: docs/ROADMAP_FORMAT.md)
#
# The tree is what was done; the roadmap is the road ahead. Both are written
# here, together: a proposal may carry a `roadmap` block, applied when the step
# is committed, so a step and the item it moves never drift apart. Viewers (the
# research workbench, roadmap.html) only read the file.
# --------------------------------------------------------------------------

ROADMAP_OPEN = ("active", "planned", "blocked")
ROADMAP_FIELDS = ("title", "lane", "status", "kind", "resolving", "why", "evidence", "next")
ROADMAP_STALE_STEPS = 3


def _roadmap_problems(rm: dict) -> list:
    """Does it hold together: unique ids, known statuses, deps exist, no cycles."""
    probs, ids = [], {}
    if not (rm.get("north_star") or {}).get("title"):
        probs.append("north_star.title missing")
    for n in rm.get("nodes", []):
        if n.get("id") in ids:
            probs.append(f"duplicate id {n.get('id')}")
        ids[n.get("id")] = n
        if n.get("status") not in ROADMAP_STATUSES:
            probs.append(f"{n.get('id')}: status {n.get('status')!r} not in {ROADMAP_STATUSES}")
        if not n.get("title"):
            probs.append(f"{n.get('id')}: title missing")
    for n in rm.get("nodes", []):
        for d in n.get("depends", []):
            if d not in ids:
                probs.append(f"{n['id']}: depends on unknown {d}")
    for d in (rm.get("north_star") or {}).get("depends", []):
        if d not in ids:
            probs.append(f"north_star depends on unknown {d}")
    state = {}
    def dfs(i, path):
        if state.get(i) == 1:
            probs.append("cycle: " + " -> ".join(path + [i])); return
        if state.get(i) == 2 or i not in ids:
            return
        state[i] = 1
        for d in ids[i].get("depends", []):
            dfs(d, path + [i])
        state[i] = 2
    for i in ids:
        dfs(i, [])
    return probs


def _roadmap_steps_since(repo: Path, updated: str) -> int:
    """States logged after the roadmap's `updated` date (0 when unknown)."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", updated or ""):
        return 0
    try:
        traj = json.loads(traj_path(repo).read_text())
    except (OSError, ValueError):
        return 0
    def local_day(at: str) -> str:
        # `updated` is the writer's local date; step times are UTC.
        try:
            return datetime.fromisoformat(str(at).replace("Z", "+00:00")).astimezone().date().isoformat()
        except ValueError:
            return str(at)[:10]
    return sum(1 for st in (traj.get("states") or {}).values() if local_day(st.get("created_at", "")) > updated)


def _roadmap_advice(rm: dict, steps_since: int = 0) -> list:
    """What would make it read clearly at a glance — the same rules the research
    workbench shows on its Roadmap page. Advice, not errors."""
    out, nodes = [], [n for n in rm.get("nodes", []) if isinstance(n, dict)]
    ns = rm.get("north_star") or {}
    missing = [k for k in ("metric", "target") if not ns.get(k)]
    if missing:
        out.append(f"north star has no {' or '.join(missing)}: say how it is measured and what counts as reaching it")
    if nodes and not any(n.get("status") == "active" for n in nodes):
        out.append("nothing is active: mark what is being worked on now")
    star = ns.get("id") or "NS"
    unlocks: dict[str, list] = {}
    for n in nodes:
        for d in n.get("depends", []):
            unlocks.setdefault(d, []).append(n.get("id"))
    for d in ns.get("depends", []):
        unlocks.setdefault(d, []).append(star)
    memo: dict[str, bool] = {}
    def leads(i, stack=frozenset()):
        if i == star:
            return True
        if i in memo:
            return memo[i]
        if i in stack:
            return False
        memo[i] = any(leads(j, stack | {i}) for j in unlocks.get(i, []))
        return memo[i]
    adrift = [n.get("id") for n in nodes if n.get("status") in ROADMAP_OPEN and not leads(n.get("id"))]
    if adrift:
        out.append(f"not on the road to the north star: {', '.join(adrift)} — name what each unlocks in its `depends`, or park it")
    for n in nodes:
        i, st = n.get("id"), n.get("status")
        if st == "active" and not n.get("next"):
            out.append(f"{i} is active with no `next`: say the next concrete step")
        if st == "blocked" and not (n.get("next") or n.get("evidence")):
            out.append(f"{i} is blocked: say by what (`evidence`) and what would unblock it (`next`)")
        if st in ROADMAP_OPEN and not n.get("why"):
            out.append(f"{i} has no `why`: name its link to the north star")
        if st == "rejected" and not n.get("evidence"):
            out.append(f"{i} is rejected with no `evidence`: say what showed it does not work")
    if steps_since >= ROADMAP_STALE_STEPS:
        out.append(f"{steps_since} steps logged since the roadmap was updated ({rm.get('updated')}): "
                   "bring statuses, evidence and next up to date")
    return out


def _load_roadmap(repo: Path) -> tuple[dict | None, str]:
    """(roadmap, '') — or (None, why) when there is none or it cannot be read."""
    f = repo / ROADMAP_REL
    if not f.exists():
        return None, f"no {ROADMAP_REL}"
    try:
        rm = json.loads(f.read_text("utf-8"))
    except (OSError, ValueError) as e:
        return None, f"{ROADMAP_REL} is not valid JSON: {e}"
    if not isinstance(rm, dict):
        return None, f"{ROADMAP_REL} is not an object"
    rm.setdefault("nodes", [])
    return rm, ""


def _save_roadmap(repo: Path, rm: dict) -> None:
    """Written back in the indent the file already uses, so a diff shows only
    what changed."""
    f = repo / ROADMAP_REL
    indent = 1
    if f.exists():
        m = re.search(r"\n( +)\S", f.read_text("utf-8"))
        indent = len(m.group(1)) if m else 1
    f.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(f, json.dumps(rm, indent=indent, ensure_ascii=False) + "\n")


def _today() -> str:
    return datetime.now().date().isoformat()


def _roadmap_block(proposal: dict) -> dict | None:
    """A proposal's `roadmap` block with placeholders ('<...') dropped, or None."""
    rb = proposal.get("roadmap")
    if not isinstance(rb, dict):
        return None
    clean = {k: v for k, v in rb.items()
             if not (isinstance(v, str) and (v.startswith("<") or not v.strip()))}
    return clean if clean.get("item") else None


def _roadmap_block_errors(repo: Path, proposal: dict) -> list:
    rb = _roadmap_block(proposal)
    if rb is None:
        return []
    rm, why = _load_roadmap(repo)
    if rm is None:
        return [f"proposal.roadmap: {why} — run `trajectory roadmap init` first, or drop the block"]
    errs = []
    if rb["item"] not in {n.get("id") for n in rm["nodes"]}:
        errs.append(f"proposal.roadmap.item {rb['item']!r} is not on the roadmap (add it: trajectory roadmap set {rb['item']} --lane .. --title ..)")
    if rb.get("status") and rb["status"] not in ROADMAP_STATUSES:
        errs.append(f"proposal.roadmap.status {rb['status']!r} not in {ROADMAP_STATUSES}")
    unknown = sorted(set(rb) - {"item", "status", "evidence", "next", "why"})
    if unknown:
        errs.append(f"proposal.roadmap: unknown field(s) {unknown} (item, status, evidence, next, why)")
    return errs


def _apply_roadmap_block(repo: Path, proposal: dict, step_ref: str) -> str:
    """Move the roadmap item a committed step was about. Returns a one-line report."""
    rb = _roadmap_block(proposal)
    if rb is None:
        return ""
    rm, why = _load_roadmap(repo)
    if rm is None:
        return f"roadmap not updated: {why}"
    node = next(n for n in rm["nodes"] if n.get("id") == rb["item"])
    for k in ("status", "evidence", "next", "why"):
        if rb.get(k):
            node[k] = rb[k]
    if step_ref and step_ref not in node.setdefault("refs", []):
        node["refs"].append(step_ref)
    rm["updated"] = _today()
    _save_roadmap(repo, rm)
    return f"roadmap {rb['item']}: " + ", ".join(
        [f"status {node.get('status')}"] + [k for k in ("evidence", "next", "why") if rb.get(k)] + [f"ref {step_ref}"])


def _render_roadmap(repo: Path, out: Path, map_file: str = "trajectory_map.html"):
    rm = json.loads((repo / ROADMAP_REL).read_text())
    probs = _roadmap_problems(rm)
    if probs:
        return False, "; ".join(probs[:8])
    html = (ROADMAP_TEMPLATE_PATH.read_text()
            .replace("{{REPO_NAME}}", repo.name)
            .replace("{{GENERATED_AT}}", utc_now())
            .replace("{{MAP_FILE}}", map_file)
            .replace("{{ROADMAP_JSON}}", json.dumps(rm, ensure_ascii=False).replace("</", "<\\/")))
    out.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(out, html)
    return True, str(out)


def _roadmap_init(repo: Path, args) -> int:
    f = repo / ROADMAP_REL
    if f.exists():
        print(f"[trajectory] {ROADMAP_REL} already exists — edit it with `trajectory roadmap set`", file=sys.stderr)
        return 1
    if not args.title:
        print("[trajectory] roadmap init needs --title (the north star, one sentence); "
              "--metric and --target say how it is measured and what counts as reaching it", file=sys.stderr)
        return 1
    rm = {"updated": _today(),
          "north_star": {"id": "NS", "title": args.title, "metric": args.metric or "", "target": args.target or "",
                         "depends": []},
          "lanes": [x.strip() for x in (args.lanes or "").split(",") if x.strip()],
          "nodes": []}
    _save_roadmap(repo, rm)
    print(f"[trajectory] wrote {ROADMAP_REL}; add items with `trajectory roadmap set <ID> --lane .. --title .. --status ..`")
    for a in _roadmap_advice(rm):
        print(f"[trajectory] roadmap advice: {a}")
    return 0


def _roadmap_set(repo: Path, args) -> int:
    rm, why = _load_roadmap(repo)
    if rm is None:
        print(f"[trajectory] {why} — start one with `trajectory roadmap init --title ..`", file=sys.stderr)
        return 1
    if not args.item:
        print("[trajectory] roadmap set needs an item id, e.g. `trajectory roadmap set D3 --status done`", file=sys.stderr)
        return 1
    split = lambda v: [x.strip() for x in v.split(",") if x.strip()]  # noqa: E731
    node = next((n for n in rm["nodes"] if n.get("id") == args.item), None)
    created = node is None
    if created:
        if not (args.title and args.lane):
            print(f"[trajectory] {args.item} is not on the roadmap; to add it give --title and --lane", file=sys.stderr)
            return 1
        node = {"id": args.item, "status": "planned"}
        rm["nodes"].append(node)
    for k in ROADMAP_FIELDS:
        v = getattr(args, k, None)
        if v is not None:
            node[k] = v
    if args.depends is not None:
        node["depends"] = split(args.depends)
    if args.ref:
        node.setdefault("refs", [])
        node["refs"] += [r for r in split(args.ref) if r not in node["refs"]]
    if args.star:
        star = rm.setdefault("north_star", {}).setdefault("depends", [])
        if args.item not in star:
            star.append(args.item)
    if node.get("lane") and node["lane"] not in rm.setdefault("lanes", []):
        rm["lanes"].append(node["lane"])
    probs = _roadmap_problems(rm)
    if probs:
        print("[trajectory] not written — the roadmap would not hold together:", file=sys.stderr)
        for p in probs:
            print(f"  - {p}", file=sys.stderr)
        return 1
    rm["updated"] = _today()
    _save_roadmap(repo, rm)
    print(f"[trajectory] roadmap {'added' if created else 'updated'} {args.item}: {node.get('status')} · {node.get('title', '')}")
    return 0


def cmd_roadmap(args) -> int:
    """Roadmap to north star: start one, move an item, or validate + render it."""
    repo = Path(args.repo).resolve()
    if args.op == "init":
        return _roadmap_init(repo, args)
    if args.op == "set":
        return _roadmap_set(repo, args)
    rm, why = _load_roadmap(repo)
    if rm is None:
        print(f"[trajectory] {why} - start one with `trajectory roadmap init --title ..` (see docs/ROADMAP_FORMAT.md)", file=sys.stderr)
        return 1
    probs = _roadmap_problems(rm)
    nodes = rm.get("nodes", [])
    counts = {s: sum(1 for n in nodes if n.get("status") == s) for s in ROADMAP_STATUSES}
    print(f"[trajectory] roadmap: {len(nodes)} items · " + " · ".join(f"{k} {v}" for k, v in counts.items() if v))
    for n in nodes:
        if n.get("status") in ("active", "blocked"):
            print(f"  {'●' if n['status'] == 'active' else '■'} {n['id']:<6} {n['title']}")
    for a in _roadmap_advice(rm, _roadmap_steps_since(repo, rm.get("updated", ""))):
        print(f"[trajectory] roadmap advice: {a}")
    if probs:
        for p in probs:
            print(f"[trajectory] roadmap problem: {p}", file=sys.stderr)
        return 1
    if args.check:
        return 0
    out = Path(args.out) if args.out else _resolve_html_path(repo, None).parent / "roadmap.html"
    ok, msg = _render_roadmap(repo, out, _resolve_html_path(repo, None).name)
    print(f"[trajectory] rendered {msg}" if ok else f"[trajectory] roadmap render failed: {msg}")
    return 0 if ok else 1


def _progress_section(repo: Path, heading: str) -> str:
    """Manual prose under '## <heading>' in PROGRESS.md (HTML comments dropped),
    or '' when the file or section is missing."""
    p = repo / "PROGRESS.md"
    if not p.exists():
        return ""
    m = re.search(r"^##\s+" + re.escape(heading) + r"\s*$(.*?)(?=^##\s|\Z)",
                  p.read_text(), flags=re.M | re.S)
    if not m:
        return ""
    body = re.sub(r"<!--.*?-->", "", m.group(1), flags=re.S)
    return body.strip()


def _maybe_render(repo: Path) -> None:
    """Auto-render after commit/amend, but only if the default HTML already exists.
    First render is opt-in via `trajectory render`."""
    default_out = repo / DEFAULT_HTML_REL
    if default_out.exists():
        ok, msg = _render_html(repo, default_out)
        if ok:
            print(f"[trajectory] re-rendered {msg}")


PROGRESS_DOC_NAME = "PROGRESS.md"

PROGRESS_DOC_TEMPLATE = """# Project Progress Tracker

> Trajectory-managed dev log for **{repo_name}**.
>
> This doc is paired with `.ai_trajectory.json`. Sections marked with
> `<!-- TRAJECTORY:* -->` are auto-regenerated by `trajectory progress` (and
> also auto-refire on `commit`/`amend` if this file exists). Edit any prose
> *outside* those markers freely.

## Project pitch

<!-- Manual: describe what this project is in 2-3 sentences. What problem does
it solve, who's it for, where did it start. -->

_(fill in)_

## Status

<!-- TRAJECTORY:STATUS:START -->
{status}
<!-- TRAJECTORY:STATUS:END -->

## Trajectory outline

<!-- TRAJECTORY:OUTLINE:START -->
```text
{outline}
```
<!-- TRAJECTORY:OUTLINE:END -->

## Loose ends

<!-- TRAJECTORY:LOOSE_ENDS:START -->
{loose_ends}
<!-- TRAJECTORY:LOOSE_ENDS:END -->

## Recent notable findings

<!-- Manual: bullet list of recent insights. Add as you make them. -->

- _(none yet)_

## How to update

1. Make code / data / model changes.
2. Stage with:
   ```bash
   cat <<JSON | trajectory propose-sync --from-json -
   {{ "kind": "sync_proposal", "from_state": "<S_n>", "action": {{...}}, "observation": {{...}}, "new_state": {{...}}, "artifacts": [...] }}
   JSON
   ```
3. Review with `trajectory pending`, accept with `trajectory commit` (or discard).
4. This doc auto-refreshes on commit. Run `trajectory progress` manually to
   re-sync at any time. Run `trajectory render` to update the HTML map.
5. The ASCII outline above lives in the trajectory data — keep titles/summaries
   tight and informative.

## Visual map

The HTML workbench at `.ai_trajectory/trajectory_map.html` (open it in a
browser) renders the same tree as the outline above, plus interactive Dev /
Compose modes. Run `trajectory render` to (re)generate it, or `trajectory serve`
to make its inline edits write straight back to `.ai_trajectory.json`.
"""


def _render_status_block(traj: dict[str, Any]) -> str:
    cur_sid = traj.get("current_state", "?")
    cur = traj.get("states", {}).get(cur_sid, {})
    parts = [
        f"- **Counts:** {len(traj['states'])} states · {len(traj['actions'])} actions · "
        f"{len(traj['observations'])} observations · {len(traj['artifacts'])} artifacts",
        f"- **Current frontier:** `{cur_sid}` — {cur.get('title', '?')}",
        f"- **Last update:** {traj.get('updated_at', '?')}",
    ]
    return "\n".join(parts)


def _render_loose_ends_block(traj: dict[str, Any]) -> str:
    has_children = {a.get("from_state") for a in traj["actions"].values()}
    frontier: list[dict] = []
    parked: list[dict] = []
    pending: list[dict] = []
    open_qs: list[tuple[str, str]] = []
    known_issues: list[tuple[str, str]] = []
    for sid, s in traj["states"].items():
        st = s.get("status")
        if st in ("default", None) and sid not in has_children:
            frontier.append(s)
        if st == "paused":
            parked.append(s)
        for issue in (s.get("known_issues") or []):
            known_issues.append((sid, issue))
    for o in traj["observations"].values():
        if o.get("verdict") == "pending":
            pending.append(o)
        for q in (o.get("open_questions") or []):
            open_qs.append((o["id"], q))

    def section(title: str, items: list[str]) -> list[str]:
        out = [f"### {title} ({len(items)})", ""]
        if items:
            out.extend(items)
        else:
            out.append("_(none)_")
        out.append("")
        return out

    parts: list[str] = []
    parts += section("Frontier (active leaves, default-status)",
                     [f"- `{s['id']}` — {s.get('title','?')}" for s in frontier])
    parts += section("Pending decisions",
                     [f"- `{o['id']}` — {o.get('title','?')}" for o in pending])
    parts += section("Open questions",
                     [f"- `{oid}`: {q}" for oid, q in open_qs])
    parts += section("Known issues",
                     [f"- `{sid}`: {issue}" for sid, issue in known_issues])
    parts += section("Parked (paused, terminal)",
                     [f"- `{s['id']}` — {s.get('title','?')}" for s in parked])
    return "\n".join(parts).rstrip()


def _replace_between(text: str, marker_name: str, replacement: str) -> str:
    """Replace content between <!-- TRAJECTORY:NAME:START --> and
    <!-- TRAJECTORY:NAME:END --> with replacement. Markers themselves are
    preserved. If markers don't exist, returns text unchanged."""
    pattern = re.compile(
        rf"(<!-- TRAJECTORY:{re.escape(marker_name)}:START -->)(.*?)(<!-- TRAJECTORY:{re.escape(marker_name)}:END -->)",
        re.DOTALL,
    )
    return pattern.sub(lambda m: f"{m.group(1)}\n{replacement}\n{m.group(3)}", text)


def write_progress_doc(repo: Path, traj: dict[str, Any]) -> tuple[bool, str]:
    """Write or refresh PROGRESS.md at the repo root."""
    doc_path = repo / PROGRESS_DOC_NAME
    repo_name = Path(traj.get("repo", str(repo))).name or "repo"
    status = _render_status_block(traj)
    outline = render_outline(traj).rstrip()
    loose_ends = _render_loose_ends_block(traj)

    if doc_path.exists():
        content = doc_path.read_text()
        content = _replace_between(content, "STATUS", status)
        content = _replace_between(content, "OUTLINE", f"```text\n{outline}\n```")
        content = _replace_between(content, "LOOSE_ENDS", loose_ends)
        doc_path.write_text(content)
        return True, f"refreshed {doc_path}"
    else:
        content = PROGRESS_DOC_TEMPLATE.format(
            repo_name=repo_name,
            status=status,
            outline=outline,
            loose_ends=loose_ends,
        )
        doc_path.write_text(content)
        return True, f"created {doc_path}"


def _maybe_progress(repo: Path) -> None:
    """Auto-refresh PROGRESS.md after commit/amend if it already exists.
    First creation is opt-in via `trajectory init` or `trajectory progress`."""
    doc_path = repo / PROGRESS_DOC_NAME
    if doc_path.exists():
        traj = load(repo)
        if traj is None:
            return
        ok, msg = write_progress_doc(repo, traj)
        if ok:
            print(f"[trajectory] {msg}")


def _apply_inline_amend(repo: Path, body: dict[str, Any]) -> tuple[bool, str | dict[str, Any]]:
    """Apply a UI-inline amend (same semantics as cmd_amend but invoked from
    the local server). Returns (ok, message_or_node)."""
    traj = load(repo)
    if traj is None:
        return False, "no trajectory"
    nid = body.get("node_id")
    patch = body.get("patch") or {}
    reason = (body.get("reason") or "").strip() or "UI inline edit"
    if not nid or not isinstance(patch, dict) or not patch:
        return False, "request must include node_id + non-empty patch"
    bucket = None
    for bn in ("states", "actions", "observations", "artifacts"):
        if nid in traj[bn]:
            bucket = bn; break
    if bucket is None:
        return False, f"node '{nid}' not found"
    forbidden = {"id", "type", "created_at", "amend_history"}
    if bucket == "states":
        forbidden |= {"parent_action"}
    elif bucket == "observations":
        forbidden |= {"from_action", "leads_to_state"}
    bad = forbidden & set(patch.keys())
    if bad:
        return False, f"cannot amend {sorted(bad)} on {bucket[:-1]}"
    node = traj[bucket][nid]
    snapshot = {k: v for k, v in node.items() if k != "amend_history"}
    for k, v in patch.items():
        node[k] = v
    # Auto-sync for relations (mirrors cmd_amend behavior)
    if bucket == "actions" and "from_state" in patch:
        new_origin = patch["from_state"]
        if new_origin not in traj["states"]:
            return False, f"new from_state '{new_origin}' is not a known state"
        for e in traj.get("edges", []):
            if e.get("kind") == "executes" and e.get("to") == nid:
                e["from"] = new_origin
    if bucket == "artifacts" and "originating_state" in patch:
        old_origin = snapshot.get("originating_state")
        new_origin = patch["originating_state"]
        if new_origin not in traj["states"]:
            return False, f"new originating_state '{new_origin}' is not a known state"
        if old_origin and old_origin in traj["states"]:
            traj["states"][old_origin]["artifacts"] = [a for a in traj["states"][old_origin].get("artifacts", []) if a != nid]
        new_arts = traj["states"][new_origin].setdefault("artifacts", [])
        if nid not in new_arts:
            new_arts.append(nid)
    if bucket != "artifacts":
        node.setdefault("amend_history", []).append({
            "at": utc_now(), "reason": reason, "before": snapshot,
        })
        traj["edges"].append({"from": nid, "to": nid, "kind": "amends"})
    if bucket == "actions" and {"from_state", "actioned", "builds_on"} & set(patch):
        problem = _lineage_problem(traj, node["from_state"], node)
        if problem:
            return False, problem
    errs = validate_tree(traj, allow_legacy=True)
    if errs:
        return False, "validation failed: " + "; ".join(errs[:3])
    save(repo, traj)
    _maybe_render(repo)
    _maybe_progress(repo)
    return True, node


def cmd_serve(args) -> int:
    """Run a tiny local HTTP server so the rendered map can persist UI edits
    directly to disk via POST /api/amend. Without this server (file:// view),
    UI edits are localStorage-only and require copying a CLI command."""
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    # Ensure the HTML exists; if not, render it.
    html_path = repo / DEFAULT_HTML_REL
    if not html_path.exists():
        ok, msg = _render_html(repo, html_path)
        if not ok:
            print(f"[trajectory] cannot render initial HTML: {msg}", file=sys.stderr)
            return 1
        print(f"[trajectory] {msg}")
    serve_dir = html_path.parent
    port = args.port

    class TrajectoryHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(serve_dir), **kw)

        def end_headers(self):
            # The page is re-rendered in place on every commit/amend; never let
            # the browser show a stale copy.
            if self.command == "GET":
                self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def do_GET(self):
            if self.path.split("?", 1)[0].split("#", 1)[0] in ("/", ""):
                self.path = "/index.html" if (serve_dir / "index.html").exists() else "/trajectory_map.html"
            if self.path == "/favicon.ico":
                self.send_response(204); self.end_headers(); return
            return super().do_GET()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except json.JSONDecodeError as e:
                return self._json(400, {"ok": False, "error": f"bad JSON: {e}"})
            if self.path == "/api/amend":
                ok, result = _apply_inline_amend(repo, body)
                if ok:
                    return self._json(200, {"ok": True, "node": result})
                return self._json(400, {"ok": False, "error": str(result)})
            if self.path == "/api/merge":
                # Body: {ids: [...], primary?: str, reason: str}
                ids = body.get("ids") or []
                primary = body.get("primary")
                reason = body.get("reason") or ""
                if len(ids) < 2 or not reason:
                    return self._json(400, {"ok": False, "error": "merge requires ids (>=2) and reason"})
                ns = argparse.Namespace(repo=str(repo), ids=ids, primary=primary, reason=reason)
                rc = cmd_merge(ns)
                if rc == 0:
                    return self._json(200, {"ok": True, "primary": primary or sorted(ids, key=lambda s: int(s.lstrip("S") or 0))[0]})
                return self._json(400, {"ok": False, "error": f"merge failed (rc={rc}); see server logs"})
            if self.path == "/api/delete":
                # Body: {id: str, reason: str, cascade?: bool}
                sid = body.get("id")
                reason = body.get("reason") or ""
                cascade = bool(body.get("cascade", False))
                if not sid or not reason:
                    return self._json(400, {"ok": False, "error": "delete requires id and reason"})
                ns = argparse.Namespace(repo=str(repo), id=sid, reason=reason, cascade=cascade)
                rc = cmd_delete(ns)
                if rc == 0:
                    return self._json(200, {"ok": True, "deleted": sid, "cascade": cascade})
                return self._json(400, {"ok": False, "error": f"delete failed (rc={rc}); see server logs"})
            self._json(404, {"ok": False, "error": "not found"})

        def _json(self, status, payload):
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            # Quieter than the noisy default — only log API calls.
            if any(s in (str(args[0]) if args else "") for s in ("/api/", "POST")):
                sys.stderr.write(f"[trajectory.serve] {self.address_string()} {format % args}\n")

    class ReusableServer(socketserver.TCPServer):
        allow_reuse_address = True

    try:
        httpd = ReusableServer(("127.0.0.1", port), TrajectoryHandler)
    except OSError as e:
        print(f"[trajectory] cannot bind 127.0.0.1:{port} — {e}", file=sys.stderr)
        return 1
    url = f"http://localhost:{port}/"
    print(f"[trajectory] serving at {url} (Ctrl+C to stop)")
    print(f"[trajectory] UI edits will persist to {repo / '.ai_trajectory.json'} via POST /api/amend")
    if not args.no_open:
        threading.Thread(target=lambda: webbrowser.open(url), daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[trajectory] stopping server")
    finally:
        httpd.server_close()
    return 0


def cmd_progress(args) -> int:
    """Create or refresh PROGRESS.md with the auto-generated sections."""
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    ok, msg = write_progress_doc(repo, traj)
    if not ok:
        print(f"[trajectory] failed: {msg}", file=sys.stderr)
        return 1
    print(f"[trajectory] {msg}")
    return 0


def render_outline(traj: dict[str, Any]) -> str:
    """Render the trajectory as an indented ASCII tree — designed to be
    pasted into dev docs / daily logs / commit messages as an accuracy check.
    Mirrors the in-UI Outline panel one-to-one so the same tree is visible
    in both places."""
    STATUS_TAG = {"default": "○", "success": "●", "paused": "◯", "dead_end": "✗"}
    VERDICT_TAG = {"success": "●", "dead_end": "✗", "insight": "★",
                   "neutral": "·", "pending": "?"}

    state_children: dict[str, list[tuple[str, str | None, dict | None]]] = {sid: [] for sid in traj["states"]}
    for aid, a in traj["actions"].items():
        obs = next((o for o in traj["observations"].values() if o.get("from_action") == aid), None)
        ts = obs.get("leads_to_state") if obs else None
        fs = a["from_state"]
        state_children.setdefault(fs, []).append((aid, ts, obs))
    for sid in state_children:
        state_children[sid].sort(key=lambda x: int(x[0][1:]))

    root = next((s for s in traj["states"].values() if not s.get("parent_action")), None)
    if not root:
        return "(no root state)\n"

    lines: list[str] = []
    def pad(prefix: str, is_last: bool) -> str:
        return prefix + ("└─ " if is_last else "├─ ")
    def next_prefix(prefix: str, is_last: bool) -> str:
        return prefix + ("   " if is_last else "│  ")

    def render_state(sid: str, prefix: str, is_last: bool, is_root: bool) -> None:
        s = traj["states"].get(sid)
        if not s:
            return
        tag = STATUS_TAG.get(s.get("status"), "?")
        title = " ".join((s.get("title") or "").split())
        issues = len(s.get("known_issues") or [])
        issue_tag = f"  ⚠{issues}" if issues else ""
        art_count = len(s.get("artifacts") or [])
        art_tag = f"  [{art_count} art]" if art_count else ""
        head = "" if is_root else pad(prefix, is_last)
        lines.append(f"{head}{tag} {sid}  {title}  [{s.get('status')}]{issue_tag}{art_tag}")
        children = state_children.get(sid, [])
        child_prefix = prefix if is_root else next_prefix(prefix, is_last)
        for i, (aid, ts_id, obs) in enumerate(children):
            is_last_child = i == len(children) - 1
            a = traj["actions"][aid]
            is_decision = a.get("kind") == "decision"
            glyph = "⚖" if is_decision else "◆"
            a_title = " ".join((a.get("title") or "").split())
            lines.append(f"{pad(child_prefix, is_last_child)}{glyph} {aid}  {a_title}")
            if obs:
                o_tag = VERDICT_TAG.get(obs.get("verdict"), "·")
                o_title = " ".join((obs.get("title") or "").split())
                qs = len(obs.get("open_questions") or [])
                qs_tag = f"  ?{qs}" if qs else ""
                obs_prefix = next_prefix(child_prefix, is_last_child)
                lines.append(f"{obs_prefix}   {o_tag} {obs['id']}  {o_title}{qs_tag}")
            if ts_id and ts_id in traj["states"]:
                render_state(ts_id, next_prefix(child_prefix, is_last_child), True, False)

    render_state(root["id"], "", True, True)
    header = "\n".join([
        f"Trajectory outline — {traj.get('repo', '?')}",
        f"Counts: {len(traj['states'])}S · {len(traj['actions'])}A · {len(traj['observations'])}O · {len(traj['artifacts'])} artifacts",
        f"Current frontier: {traj.get('current_state', '?')}",
        "",
        "Legend:",
        "  state markers:  ○ default   ● success   ◯ paused   ✗ dead_end",
        "  action glyphs:  ◆ implementation   ⚖ decision",
        "  observation:    ● success   ✗ dead_end   ★ insight   · neutral   ? pending",
        "  badges:         ⚠N = known issues   ?N = open questions   [N art] = artifact count",
        "",
        "═" * 72,
        "",
    ])
    return header + "\n".join(lines) + "\n"


def cmd_outline(args) -> int:
    """Print (or write) the ASCII outline of the trajectory tree.
    Intended for embedding into dev docs / daily logs / commit messages as an
    accuracy check — same content as the in-UI 📋 Outline panel."""
    repo = Path(args.repo).resolve()
    traj = load(repo)
    if traj is None:
        return 1
    txt = render_outline(traj)
    if args.out:
        Path(args.out).write_text(txt)
        print(f"[trajectory] outline written to {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(txt)
    return 0


def cmd_render(args) -> int:
    repo = Path(args.repo).resolve()
    if load(repo) is None:
        return 1
    out_path = _resolve_html_path(repo, args.out)
    ok, msg = _render_html(repo, out_path)
    if not ok:
        print(f"[trajectory] render failed: {msg}", file=sys.stderr)
        return 1
    size_kb = out_path.stat().st_size / 1024
    print(f"[trajectory] rendered {msg} ({size_kb:.1f} KB)")
    print(f"[trajectory] open with: open {out_path}")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    repo = Path(args.repo).resolve()
    cp = config_path(repo)

    if args.list_profiles:
        for name in available_profiles():
            prof = load_profile(name)
            mark = "*" if name == DEFAULT_PROFILE else " "
            print(f" {mark} {name:<14} {prof.get('description', '')}")
        print(f"\n(* = default when no {CONFIG_FILE} is present)")
        return 0

    if args.init:
        if cp.exists() and not args.force:
            print(f"[trajectory] {cp} already exists. Use --force to overwrite.", file=sys.stderr)
            return 1
        name = args.profile or DEFAULT_PROFILE
        if name not in available_profiles():
            print(f"[trajectory] unknown profile '{name}'. Available: "
                  f"{', '.join(available_profiles())}", file=sys.stderr)
            return 1
        _atomic_write(cp, json.dumps({"profile": name}, indent=2) + "\n")
        print(f"[trajectory] wrote {cp} (profile: {name})")
        print(f"[trajectory] override any profile key inline; dicts merge, lists replace.")
        return 0

    cfg = resolve_config(repo)
    if args.show_json:
        print(json.dumps(cfg, indent=2, ensure_ascii=False))
        return 0

    src = str(cp) if cp.exists() else f"<none — built-in '{DEFAULT_PROFILE}'>"
    print(f"profile         : {cfg.get('name', '?')}")
    print(f"config file     : {src}")
    print(f"artifact kinds  : {', '.join(sorted(cfg.get('artifact_kinds', [])))}")
    print(f"transient code  : {', '.join(cfg.get('transient_code_prefixes', [])) or '<none>'}")
    print(f"permanent code  : {cfg.get('permanent_code_hint', '?')}")
    print(f"cat: vocabulary : {', '.join(cfg.get('categories', [])) or '<none>'}")
    print(f"dev formulas    : {', '.join(sorted(cfg.get('formulas', {}))) or '<none>'}")
    print(f"ext mappings    : {len(cfg.get('kind_by_ext', {}))} extensions")
    return 0


# ---------- arg parsing ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="trajectory",
        description="MCTS-style research trajectory manager (per-repo .ai_trajectory.json).",
    )
    p.add_argument("--repo", default=".", help="Repo path (default: cwd).")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="Initialize .ai_trajectory.json with root S0.")
    pi.add_argument("--force", action="store_true", help="Overwrite existing trajectory file.")
    pi.add_argument("--title", help="Root state title (default: 'Initial Repo State').")
    pi.add_argument("--summary", help="Root state summary.")
    pi.set_defaults(func=cmd_init)

    ps = sub.add_parser("status", help="Show current state, totals, pending status.")
    ps.set_defaults(func=cmd_status)

    pcf = sub.add_parser("config", help=f"Show or initialise the repo's {CONFIG_FILE} (ontology profile).")
    pcf.add_argument("--init", action="store_true", help=f"Write a {CONFIG_FILE} pinning a profile.")
    pcf.add_argument("--profile", help=f"Profile to pin with --init (default: {DEFAULT_PROFILE}).")
    pcf.add_argument("--list-profiles", action="store_true", help="List built-in profiles and exit.")
    pcf.add_argument("--show-json", action="store_true", help="Dump the fully-resolved config as JSON.")
    pcf.add_argument("--force", action="store_true", help=f"Overwrite an existing {CONFIG_FILE}.")
    pcf.set_defaults(func=cmd_config)

    po = sub.add_parser("outline", help="Print the trajectory as an ASCII tree (for embedding in dev docs).")
    po.add_argument("--out", help="Write outline to this file instead of stdout.")
    po.set_defaults(func=cmd_outline)

    pp = sub.add_parser("progress", help="Create or refresh PROGRESS.md (paired progress-tracker doc).")
    pp.set_defaults(func=cmd_progress)

    psv = sub.add_parser("serve", help="Run a local HTTP server so UI edits persist to disk via POST /api/amend.")
    psv.add_argument("--port", type=int, default=5050)
    psv.add_argument("--no-open", action="store_true", help="Don't auto-open browser.")
    psv.set_defaults(func=cmd_serve)

    pv = sub.add_parser("validate", help="Validate schema + cross-refs.")
    pv.add_argument("--allow-legacy-kinds", action="store_true",
                    help="Tolerate pre-migration trees: don't error on legacy artifact kinds "
                         "(eval_result/chart/log/report/notebook/other) or non-root states that own "
                         "no valid-kind artifact. New writes still refuse them.")
    pv.set_defaults(func=cmd_validate)

    pck = sub.add_parser("check", help="Branch points, structure, .research/project.json and roadmap.json: will it load and read right elsewhere.")
    pck.add_argument("--all", action="store_true", help="Also list steps that use nothing their state made.")
    pck.set_defaults(func=cmd_check)

    pnt = sub.add_parser("notes", help="Make the missing .research files (project.json, decisions, reflection, ideas). Overwrites nothing.")
    pnt.set_defaults(func=cmd_notes)

    psh = sub.add_parser("show", help="Print a single node by id.")
    psh.add_argument("id")
    psh.set_defaults(func=cmd_show)

    pps = sub.add_parser("propose-sync", help="Stage an S→A→O proposal in .ai_trajectory.pending.json.")
    pps.add_argument("--from-json", help="Path to proposal JSON, or '-' for stdin.")
    pps.add_argument("--template", action="store_true", help="Print a fillable proposal template and exit.")
    pps.add_argument("--force", action="store_true", help="Overwrite an existing pending proposal.")
    pps.add_argument("--keep-logs", action="store_true",
                     help="Keep `kind: log` artifacts in the proposal (by default they're stripped — process logs belong in outputs/logs/, not the artifact registry).")
    pps.add_argument("--keep-scripts", action="store_true",
                     help="Keep `kind: code` artifacts under the active profile's transient prefixes (by default they're stripped — only permanent source code earns a registry entry). See `trajectory config`.")
    pps.set_defaults(func=cmd_propose_sync)

    ppd = sub.add_parser("pending", help="Print the pending proposal.")
    ppd.set_defaults(func=cmd_pending)

    pdd = sub.add_parser("discard", help="Delete the pending proposal.")
    pdd.set_defaults(func=cmd_discard)

    pc = sub.add_parser("commit", help="Apply the pending proposal to the tree.")
    pc.add_argument("--allow-drift", action="store_true",
                    help="Commit even if proposal.from_state != current_state.")
    pc.set_defaults(func=cmd_commit)

    pj = sub.add_parser("jump", help="Move current_state pointer to a prior state.")
    pj.add_argument("state_id", nargs="?", default=None, help="Target state id (e.g. S2), or omit with --list.")
    pj.add_argument("--list", action="store_true", help="List all states instead of jumping.")
    pj.set_defaults(func=cmd_jump)

    pa = sub.add_parser("amend", help="Edit a committed node (snapshot preserved in amend_history).")
    pa.add_argument("id")
    pa.add_argument("--reason", required=True, help="Why this amendment is needed.")
    pa.add_argument("--set", action="append", metavar="KEY=VALUE",
                    help="Field assignment (value parsed as JSON if possible). Repeatable.")
    pa.add_argument("--from-json", help="Path to a JSON patch object, or '-' for stdin.")
    pa.set_defaults(func=cmd_amend)

    pra = sub.add_parser("register-artifact", help="Link a file path to the current state.")
    pra.add_argument("path")
    # No argparse `choices=` here: the valid kinds depend on the repo's resolved
    # profile, which isn't known until after parsing. Validated in the handler.
    pra.add_argument("--kind", help="Artifact kind (must be one of the active profile's kinds; "
                                    "see `trajectory config --show`).")
    pra.add_argument("--description")
    pra.add_argument("--tag", action="append", default=None, help="Tag (repeatable).")
    pra.add_argument("--allow-missing", action="store_true", help="Register even if file doesn't exist.")
    pra.add_argument("--allow-log", action="store_true",
                     help="Permit kind='log' artifacts. Refused by default — process logs belong in outputs/logs/, not the registry. Use this only when a log file IS the deliverable.")
    pra.add_argument("--allow-script-code", action="store_true",
                     help="Permit kind='code' artifacts under the active profile's transient prefixes. Refused by default — those dirs hold throwaway/utility code. Use only when such a file IS the permanent deliverable.")
    pra.set_defaults(func=cmd_register_artifact)

    prm = sub.add_parser("roadmap", help=f"The road to the north star ({ROADMAP_REL}): validate + render, `init` one, or `set` an item.")
    prm.add_argument("op", nargs="?", choices=["init", "set"], help="init: start one · set ID: update or add an item. Omit to validate and render.")
    prm.add_argument("item", nargs="?", help="Item id for `set` (e.g. D3).")
    prm.add_argument("--out", help="Output path (default: .ai_trajectory/roadmap.html).")
    prm.add_argument("--check", action="store_true", help="Validate only (ids, statuses, deps, cycles) and print advice.")
    prm.add_argument("--title", help="init: the north star · set: the item's title.")
    prm.add_argument("--metric", help="init: how the north star is measured.")
    prm.add_argument("--target", help="init: what counts as reaching it.")
    prm.add_argument("--lanes", help="init: comma-separated lanes of work.")
    prm.add_argument("--lane", help="set: the item's lane.")
    prm.add_argument("--status", choices=ROADMAP_STATUSES, help="set: the item's status.")
    prm.add_argument("--kind", help="set: 'milestone' for a milestone.")
    prm.add_argument("--resolving", help="set: what it settles.")
    prm.add_argument("--why", help="set: its link to the north star.")
    prm.add_argument("--evidence", help="set: what has been shown so far.")
    prm.add_argument("--next", help="set: the next concrete step.")
    prm.add_argument("--depends", help="set: comma-separated ids it needs (replaces the list).")
    prm.add_argument("--ref", help="set: comma-separated trajectory ids to add to its refs (e.g. S12).")
    prm.add_argument("--star", action="store_true", help="set: the north star depends on this item (usually a milestone).")
    prm.set_defaults(func=cmd_roadmap)

    pr = sub.add_parser("render", help="Render .ai_trajectory/trajectory_map.html (vis-network + Tailwind).")
    pr.add_argument("--out", help=f"Output path (default: {DEFAULT_HTML_REL}).")
    pr.set_defaults(func=cmd_render)

    pmg = sub.add_parser("merge", help="Merge >=2 states into one primary (folds artifacts/issues/tags; drops merged states' parent action+observation).")
    pmg.add_argument("ids", nargs="+", help="State ids to merge (>=2).")
    pmg.add_argument("--primary", help="Which id to keep (default: lowest-numbered).")
    pmg.add_argument("--reason", required=True, help="Why this merge is needed.")
    pmg.set_defaults(func=cmd_merge)

    pdl = sub.add_parser("delete", help="Delete a state plus its incoming action+observation (leaf only unless --cascade).")
    pdl.add_argument("id", help="State id to delete.")
    pdl.add_argument("--reason", required=True, help="Why this delete is needed.")
    pdl.add_argument("--cascade", action="store_true", help="Also delete descendants (subtree). Dangerous.")
    pdl.set_defaults(func=cmd_delete)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    # Resolve the ontology (artifact kinds / transient prefixes / categories /
    # Dev-mode formulas) for THIS repo before any handler runs.
    apply_config(resolve_config(Path(getattr(args, "repo", ".")).resolve()))
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
