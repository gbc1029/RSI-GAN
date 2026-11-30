"""Offline incumbent selection and fresh final-test episode planning."""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from gan.framework import paths
from utils.episode_seed import (
    FINAL_EPISODE_RULE,
    FINAL_KIND,
    derive_episode_seed,
    episode_id,
    split_episode_id,
)

def _read_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _numeric(value: Any) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _complete_reasons(supernode: Dict[str, Any], *,
                      require_fixed_eval: bool = False) -> List[str]:
    reasons: List[str] = []
    commits = supernode.get("code_commits")
    if not isinstance(commits, dict):
        commits = {}
    for role in ("task", "planner", "evaluator"):
        if not str(commits.get(role) or "").strip():
            reasons.append(f"missing_{role}_commit")
    designs = supernode.get("designs")
    if not isinstance(designs, dict):
        designs = {}
    for role in ("task", "planner", "evaluator"):
        if not isinstance(designs.get(role), dict):
            reasons.append(f"missing_{role}_design")
    if not str(supernode.get("task_genid") or "").strip():
        reasons.append("missing_task_genid")
    task_design = designs.get("task") if isinstance(designs, dict) else None
    if isinstance(task_design, dict):
        encoded = json.dumps(task_design, sort_keys=True, ensure_ascii=False,
                             default=str).encode("utf-8")
        expected_hash = hashlib.sha256(encoded).hexdigest()
        if str(supernode.get("task_design_hash") or "") != expected_hash:
            reasons.append("task_design_hash_mismatch")
    rule_violation = ((supernode.get("evaluator_stats") or {}).get(
        "rule_violation") or {})
    if rule_violation.get("triggered") and rule_violation.get("evidence_ref"):
        reasons.append("rule_violation_hard_gate")
    if require_fixed_eval:
        benchmark = supernode.get("benchmark")
        if not isinstance(benchmark, dict) or not _numeric(benchmark.get("val_mean")):
            reasons.append("missing_fixed_eval_val_mean")
        elif int(benchmark.get("val_n_valid") or 0) < 1:
            reasons.append("fixed_eval_has_no_valid_episode")
    return reasons


def _load_archived_entries(evolution_run: str) -> List[Dict[str, Any]]:
    from gan.framework.archive import MomeArchive

    try:
        archive = MomeArchive(evolution_run)
    except (OSError, ValueError, TypeError):
        return []
    return archive.elite_entries()


def select_supernode(evolution_run: str, outer: Optional[int] = None
                     ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Choose one complete supernode; default is deterministic over MOME elites.

    Manual ``outer`` selection is intended for post-run scientific review. The
    automatic order matches the existing tournament's objective priority:
    fitness_p, then fitness_e, then the earliest outer as a stable tie-break.
    """
    run = os.path.abspath(evolution_run)
    if not os.path.isdir(paths.supernodes_dir(run)):
        raise FileNotFoundError(f"supernodes directory not found: {run}")
    entries = _load_archived_entries(run)
    by_outer: Dict[int, Dict[str, Any]] = {}
    for entry in entries:
        try:
            by_outer[int(entry["outer"])] = entry
        except (KeyError, TypeError, ValueError):
            continue

    if outer is not None:
        chosen_outer = int(outer)
        entry = by_outer.get(chosen_outer, {})
        source = "explicit_outer"
    else:
        candidates = []
        for entry in entries:
            try:
                candidate_outer = int(entry["outer"])
            except (KeyError, TypeError, ValueError):
                continue
            path = paths.supernode_path(run, candidate_outer)
            if not os.path.isfile(path):
                continue
            supernode = _read_json(path)
            if _complete_reasons(supernode, require_fixed_eval=True):
                continue
            fp, fe = entry.get("fitness_p"), entry.get("fitness_e")
            if not (_numeric(fp) and _numeric(fe)):
                continue
            candidates.append((float(fp), float(fe), -candidate_outer,
                               candidate_outer, entry, supernode))
        if not candidates:
            raise ValueError(
                "no complete, fixed-eval MOME elite is available; select a "
                "complete --outer explicitly or finish the evolution run with "
                "fixed evaluation enabled")
        _fp, _fe, _tie, chosen_outer, entry, selected = max(
            candidates, key=lambda item: item[:3])
        return selected, {
            "policy": "mome_elite_fitness_p_then_fitness_e_then_earliest_outer",
            "selected_outer": chosen_outer,
            "fitness_p": float(entry["fitness_p"]),
            "fitness_e": float(entry["fitness_e"]),
            "archive_cell": entry.get("cell"),
            "candidate_outer_count": len(candidates),
        }

    path = paths.supernode_path(run, chosen_outer)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"supernode for outer {chosen_outer} not found")
    selected = _read_json(path)
    reasons = _complete_reasons(selected)
    if reasons:
        raise ValueError(
            f"outer {chosen_outer} is not a complete final-test incumbent: "
            + ", ".join(reasons))
    return selected, {
        "policy": source,
        "selected_outer": chosen_outer,
        "fitness_p": entry.get("fitness_p"),
        "fitness_e": entry.get("fitness_e"),
        "archive_cell": entry.get("cell"),
        "candidate_outer_count": len(entries),
    }


def episode_ids(tasks: Sequence[str], per_task: int, base_seed: int,
                reserved_ids: Iterable[str] = ()) -> List[str]:
    """Derive a new fixed test list and refuse any overlap with prior episodes."""
    count = int(per_task)
    if count < 1:
        raise ValueError("final-test episodes per task must be positive")
    task_list = [str(task) for task in tasks]
    if not task_list or len(set(task_list)) != len(task_list):
        raise ValueError("final-test tasks must be a non-empty unique list")
    reserved = {str(value) for value in reserved_ids}
    ids = [episode_id(task, derive_episode_seed(base_seed, FINAL_KIND, task, i))
           for task in task_list for i in range(count)]
    if len(set(ids)) != len(ids):
        raise ValueError("derived final-test episode ids are not unique")
    overlap = sorted(set(ids) & reserved)
    if overlap:
        raise ValueError(
            "final-test episode ids overlap prior evolution episodes; choose a "
            f"different --seed (overlap: {overlap[:3]})")
    for value in ids:
        split_episode_id(value)
    return ids


def make_episode_plan(tasks: Sequence[str], per_task: int,
                      base_seed: Optional[int] = None,
                      reserved_ids: Iterable[str] = ()) -> Dict[str, Any]:
    """Create a recorded plan; random plans retry on the rare seed collision."""
    reserved = list(reserved_ids)
    if base_seed is not None:
        selected_seed = int(base_seed)
        ids = episode_ids(tasks, per_task, selected_seed, reserved)
    else:
        for _ in range(100):
            selected_seed = secrets.randbits(64)
            try:
                ids = episode_ids(tasks, per_task, selected_seed, reserved)
                break
            except ValueError as exc:
                if "overlap prior evolution episodes" not in str(exc):
                    raise
        else:
            raise RuntimeError("could not derive a collision-free final-test seed")
    return {
        "base_seed": selected_seed,
        "kind": FINAL_KIND,
        "rule": FINAL_EPISODE_RULE,
        "tasks": [str(task) for task in tasks],
        "episodes_per_task": int(per_task),
        "episode_ids": ids,
        "prior_episode_ids_checked": len(set(reserved)),
        "disjoint_from_evolution": True,
    }


def collect_evolution_episode_ids(evolution_run: str) -> List[str]:
    """Read all episode IDs from the seed book and archived Balrog reports."""
    run = os.path.abspath(evolution_run)
    found = set()
    seed_path = os.path.join(run, "ckpt", "sample_seed.json")
    if os.path.isfile(seed_path):
        seed = _read_json(seed_path)
        for key in ("anchor_ids", "eval_episode_ids", "final_episode_ids"):
            found.update(str(value) for value in (seed.get(key) or []))
        for table_key in ("challenge_episodes", "challenge_val_episodes"):
            table = seed.get(table_key) or {}
            if isinstance(table, dict):
                for row in table.values():
                    if isinstance(row, dict):
                        found.update(str(value) for value in (row.get("episode_ids") or []))
                    elif isinstance(row, list):
                        found.update(str(value) for value in row)
    runs_root = os.path.join(run, "runs")
    if os.path.isdir(runs_root):
        for current, _dirs, files in os.walk(runs_root):
            if "report.json" not in files:
                continue
            try:
                report = _read_json(os.path.join(current, "report.json"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            points = report.get("question_points")
            if isinstance(points, dict):
                found.update(str(value) for value in points)
            for row in report.get("episodes") or []:
                if isinstance(row, dict) and row.get("id"):
                    found.add(str(row["id"]))
    return sorted(found)


def write_json_atomic(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")
    os.replace(tmp, path)
