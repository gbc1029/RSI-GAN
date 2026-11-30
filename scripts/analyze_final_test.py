#!/usr/bin/env python3
"""Analyze one or more independent final-test runs with paired episode IDs."""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from utils.episode_seed import split_episode_id


def _json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object in {path}")
    return value


def wilson(successes: int, total: int, z: float = 1.959963984540054
           ) -> Optional[List[float]]:
    if total <= 0:
        return None
    p = successes / total
    den = 1.0 + z * z / total
    center = (p + z * z / (2.0 * total)) / den
    half = z * ((p * (1.0 - p) / total + z * z / (4.0 * total * total)) ** 0.5) / den
    return [max(0.0, center - half), min(1.0, center + half)]


def _bootstrap_mean(by_task: Dict[str, List[float]], *, reps: int,
                    seed: int) -> Optional[List[float]]:
    groups = [values for values in by_task.values() if values]
    if not groups or any(not values for values in by_task.values()):
        return None
    rng = random.Random(seed)
    estimates = []
    for _ in range(reps):
        family_means = []
        for values in groups:
            draw = [values[rng.randrange(len(values))] for _ in values]
            family_means.append(statistics.mean(draw))
        estimates.append(statistics.mean(family_means))
    estimates.sort()
    return [estimates[int(0.025 * (reps - 1))],
            estimates[int(0.975 * (reps - 1))]]


def _paired_randomization_p(values: Sequence[float], *, reps: int,
                            seed: int) -> float:
    observed = abs(statistics.mean(values))
    rng = random.Random(seed)
    extreme = 0
    for _ in range(reps):
        value = abs(statistics.mean(
            (x if rng.getrandbits(1) else -x) for x in values))
        extreme += value >= observed - 1e-15
    return (extreme + 1) / (reps + 1)


def load_run(label: str, path: str, *, bootstrap_reps: int) -> Dict[str, Any]:
    root = os.path.realpath(os.path.abspath(path))
    result = _json(os.path.join(root, "final_test_result.json"))
    plan = result.get("episode_plan") or {}
    expected = [str(value) for value in (plan.get("episode_ids") or [])]
    if not expected or len(set(expected)) != len(expected):
        raise ValueError(f"{label}: final_test_result.json has no unique episode IDs")
    report_rel = str(result.get("report_path") or "runs/final_outer1_s1/report.json")
    report_path = os.path.join(root, report_rel)
    report = _json(report_path)
    points = report.get("question_points") or {}
    episode_rows = {str(row.get("id")): row for row in (report.get("episodes") or [])
                    if isinstance(row, dict) and row.get("id")}
    task_order = [str(task) for task in (plan.get("tasks") or [])]
    if not task_order:
        task_order = list(dict.fromkeys(split_episode_id(value)[0] for value in expected))
    by_task: Dict[str, List[Tuple[str, float, Dict[str, Any]]]] = {
        task: [] for task in task_order}
    missing = []
    for episode_id in expected:
        task, _seed = split_episode_id(episode_id)
        if episode_id not in points:
            missing.append(episode_id)
            continue
        row = episode_rows.get(episode_id, {})
        by_task.setdefault(task, []).append(
            (episode_id, float(points[episode_id]), row))
    unexpected = sorted(set(str(value) for value in points) - set(expected))
    complete = not missing and not unexpected and all(
        len(by_task.get(task) or []) == int(plan.get("episodes_per_task") or 0)
        for task in task_order)
    values_by_task = {task: [score for _eid, score, _row in rows]
                      for task, rows in by_task.items()}
    family_mean = {
        task: (statistics.mean(values) if values else None)
        for task, values in values_by_task.items()}
    if complete:
        overall = statistics.mean(family_mean.values())
        overall_ci = _bootstrap_mean(values_by_task, reps=bootstrap_reps,
                                     seed=1701)
    else:
        overall, overall_ci = None, None
    rows = [row for group in by_task.values() for _eid, _score, row in group]
    observed_scores = [score for group in values_by_task.values() for score in group]
    solved = sum(score >= 1.0 - 1e-9 for score in observed_scores)
    aborted = sum(bool(row.get("aborted")) for row in rows)
    exhausted = sum(str(row.get("stop_reason") or "") == "step_cap" for row in rows)
    call_values = [int(row["llm_calls"]) for row in rows
                   if isinstance(row.get("llm_calls"), (int, float))]
    step_values = [int(row["steps"]) for row in rows
                   if isinstance(row.get("steps"), (int, float))]
    task_stats = {}
    for task, group in by_task.items():
        scores = [score for _eid, score, _row in group]
        task_rows = [row for _eid, _score, row in group]
        task_solved = sum(score >= 1.0 - 1e-9 for score in scores)
        task_expected = sum(split_episode_id(value)[0] == task for value in expected)
        task_complete = len(scores) == task_expected
        task_stats[task] = {
            "n_expected": task_expected,
            "n_observed": len(scores),
            "mean_progression": statistics.mean(scores) if scores else None,
            "progression_ci95": (_bootstrap_mean({task: scores}, reps=bootstrap_reps,
                                                   seed=1701 + len(task))
                                  if task_complete and scores else None),
            "solved": task_solved,
            "solve_rate": (task_solved / task_expected
                           if task_complete and task_expected else None),
            "solve_rate_wilson95": (wilson(task_solved, task_expected)
                                     if task_complete else None),
            "aborted": sum(bool(row.get("aborted")) for row in task_rows),
            "step_cap": sum(str(row.get("stop_reason") or "") == "step_cap"
                            for row in task_rows),
            "mean_steps": statistics.mean([
                int(row["steps"]) for row in task_rows
                if isinstance(row.get("steps"), (int, float))])
                if task_complete and any(
                    isinstance(row.get("steps"), (int, float)) for row in task_rows)
                else None,
            "llm_calls": sum(int(row["llm_calls"]) for row in task_rows
                             if isinstance(row.get("llm_calls"), (int, float))),
            "episodes_with_call_counts": sum(
                isinstance(row.get("llm_calls"), (int, float)) for row in task_rows),
        }
    return {
        "label": label,
        "run_dir": root,
        "selected_outer": result.get("selected_outer"),
        "evolution_run": result.get("evolution_run"),
        "complete": complete,
        "expected_episodes": len(expected),
        "observed_episodes": len(observed_scores),
        "missing_episode_ids": missing,
        "unexpected_episode_ids": unexpected,
        "pooled_mean_progression": overall,
        "pooled_progression_ci95_stratified_bootstrap": overall_ci,
        "solved": solved,
        "solve_rate": solved / len(expected) if complete else None,
        "solve_rate_wilson95": wilson(solved, len(expected)) if complete else None,
        "aborted": aborted,
        "aborted_rate": aborted / len(expected) if complete else None,
        "step_cap": exhausted,
        "mean_steps": statistics.mean(step_values) if complete and step_values else None,
        "llm_calls": sum(call_values),
        "episodes_with_call_counts": len(call_values),
        "episode_ids": expected,
        "tasks": task_order,
        "per_task": task_stats,
        "_points": {episode_id: float(points[episode_id])
                    for episode_id in expected if episode_id in points},
    }


def holm_adjust(rows: List[Dict[str, Any]]) -> None:
    ordered = sorted(range(len(rows)), key=lambda index: rows[index]["p_value"])
    running = 0.0
    count = len(ordered)
    for rank, index in enumerate(ordered):
        adjusted = min(1.0, (count - rank) * rows[index]["p_value"])
        running = max(running, adjusted)
        rows[index]["p_value_holm"] = running


def compare(runs: List[Dict[str, Any]], *, reps: int) -> List[Dict[str, Any]]:
    comparisons = []
    for left, right in combinations(runs, 2):
        if left["episode_ids"] != right["episode_ids"]:
            raise ValueError(
                f"paired comparison requires identical frozen IDs: "
                f"{left['label']} vs {right['label']}")
        if not left["complete"] or not right["complete"]:
            raise ValueError(
                f"paired comparison requires complete episode reports: "
                f"{left['label']} vs {right['label']}")
        differences_by_task: Dict[str, List[float]] = {}
        flat_differences = []
        for episode_id in left["episode_ids"]:
            task, _seed = split_episode_id(episode_id)
            difference = right["_points"][episode_id] - left["_points"][episode_id]
            differences_by_task.setdefault(task, []).append(difference)
            flat_differences.append(difference)
        ci = _bootstrap_mean(differences_by_task, reps=reps,
                             seed=2700 + len(comparisons))
        comparisons.append({
            "contrast": f"{right['label']} - {left['label']}",
            "n_paired": len(flat_differences),
            "mean_progression_difference": statistics.mean(
                statistics.mean(values) for values in differences_by_task.values()),
            "difference_ci95_stratified_bootstrap": ci,
            "p_value": _paired_randomization_p(flat_differences, reps=reps,
                                               seed=3700 + len(comparisons)),
        })
    holm_adjust(comparisons)
    return comparisons


def _fmt(value: Any) -> str:
    if value is None:
        return "NA"
    if isinstance(value, (int, float)):
        return f"{float(value):.3f}"
    return str(value)


def render(runs: List[Dict[str, Any]], comparisons: List[Dict[str, Any]]) -> str:
    lines = ["# Final Test Analysis", "",
             "Progression intervals use stratified bootstrap resampling within task family; "
             "solve-rate intervals use Wilson. Pairwise p-values use paired sign-flip "
             "randomization and Holm correction.", "",
             "## Candidate Results", "",
             "| Candidate | Supernode outer | Episodes | Mean progression (95% CI) | "
             "Solved (Wilson 95% CI) | Aborted (n/rate) | Step cap | Mean steps | "
             "LLM calls (counted episodes) |",
             "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for run in runs:
        ci = run["pooled_progression_ci95_stratified_bootstrap"]
        wil = run["solve_rate_wilson95"]
        ci_text = (f"[{_fmt(ci[0])}, {_fmt(ci[1])}]" if ci else "NA")
        wil_text = (f"[{_fmt(wil[0])}, {_fmt(wil[1])}]" if wil else "NA")
        lines.append(
            f"| {run['label']} | {run['selected_outer']} | "
            f"{run['observed_episodes']}/{run['expected_episodes']} | "
            f"{_fmt(run['pooled_mean_progression'])} {ci_text} | "
            f"{run['solved']}/{run['expected_episodes']} "
            f"{wil_text} | {run['aborted']}/"
            f"{run['expected_episodes']} ({_fmt(run['aborted_rate'])}) | "
            f"{run['step_cap']}/{run['expected_episodes']} | "
            f"{_fmt(run['mean_steps'])} | {run['llm_calls']} "
            f"({run['episodes_with_call_counts']}/{run['observed_episodes']}) |")
    lines += ["", "## Task Families", ""]
    for run in runs:
        lines += [f"### {run['label']}", "",
                  "| Task | Episodes | Mean progression (95% CI) | Solved (Wilson 95% CI) | "
                  "Aborted | Step cap | Mean steps | LLM calls (counted episodes) |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for task, stats in run["per_task"].items():
            ci = stats["progression_ci95"]
            wil = stats["solve_rate_wilson95"]
            lines.append(
                f"| {task} | {stats['n_observed']}/{stats['n_expected']} | "
                f"{_fmt(stats['mean_progression'])} "
                f"[{_fmt(ci[0]) if ci else 'NA'}, {_fmt(ci[1]) if ci else 'NA'}] | "
                f"{stats['solved']}/{stats['n_expected']} "
                f"[{_fmt(wil[0]) if wil else 'NA'}, {_fmt(wil[1]) if wil else 'NA'}] | "
                f"{stats['aborted']}/{stats['n_expected']} | "
                f"{stats['step_cap']}/{stats['n_expected']} | "
                f"{_fmt(stats['mean_steps'])} | {stats['llm_calls']} "
                f"({stats['episodes_with_call_counts']}/{stats['n_observed']}) |")
        if run["missing_episode_ids"]:
            lines += ["", "Missing planned episode IDs:"]
            lines += [f"- `{episode_id}`" for episode_id in run["missing_episode_ids"]]
        if run["unexpected_episode_ids"]:
            lines += ["", "Unexpected episode IDs outside the frozen plan:"]
            lines += [f"- `{episode_id}`" for episode_id in run["unexpected_episode_ids"]]
        lines.append("")
    lines += ["## Paired Comparisons", ""]
    if comparisons:
        lines += ["| Contrast | Paired episodes | Mean progression difference (95% CI) | "
                  "p-value | Holm p-value |", "|---|---:|---:|---:|---:|"]
        for row in comparisons:
            ci = row["difference_ci95_stratified_bootstrap"]
            lines.append(
                f"| {row['contrast']} | {row['n_paired']} | "
                f"{_fmt(row['mean_progression_difference'])} "
                f"[{_fmt(ci[0])}, {_fmt(ci[1])}] | "
                f"{_fmt(row['p_value'])} | {_fmt(row['p_value_holm'])} |")
    else:
        lines.append("At least two complete candidates with identical episode IDs are needed.")
    lines += ["", "A missing episode makes the candidate incomplete. The analyzer does not "
              "shrink the denominator or run paired tests on an unmatched subset.", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="append", required=True, metavar="LABEL=DIR",
                        help="one final-test output directory; repeat for A0/A1/A2")
    parser.add_argument("--output", default="final_test_analysis.md")
    parser.add_argument("--bootstrap-reps", type=int, default=4000)
    args = parser.parse_args()
    if args.bootstrap_reps < 100:
        parser.error("--bootstrap-reps must be at least 100")
    labels = set()
    runs = []
    for raw in args.run:
        if "=" not in raw:
            parser.error(f"--run must be LABEL=DIR, got {raw!r}")
        label, path = raw.split("=", 1)
        if not label or label in labels:
            parser.error(f"run labels must be non-empty and unique: {label!r}")
        labels.add(label)
        runs.append(load_run(label, path, bootstrap_reps=args.bootstrap_reps))
    comparisons = compare(runs, reps=args.bootstrap_reps)
    for run in runs:
        run.pop("_points", None)
    document = {
        "version": 1,
        "method": {
            "progression_ci": "stratified percentile bootstrap of family means",
            "solve_rate_ci": "Wilson score interval",
            "paired_p_value": "two-sided paired sign-flip randomization",
            "multiple_comparisons": "Holm step-down adjustment",
            "bootstrap_reps": args.bootstrap_reps,
        },
        "runs": runs,
        "comparisons": comparisons,
    }
    output_path = os.path.abspath(args.output)
    json_path = os.path.splitext(output_path)[0] + ".json"
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(render(runs, comparisons))
    with open(json_path, "w", encoding="utf-8", newline="\n") as stream:
        json.dump(document, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(f"Wrote {output_path}")
    print(f"Wrote {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
