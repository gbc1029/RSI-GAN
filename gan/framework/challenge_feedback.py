"""Aggregate cval facts for self-improvement, without exposing hidden instances."""
from __future__ import annotations

import json
import math
from typing import Any, Dict


def summarize(column: Dict[str, Any]) -> Dict[str, Any]:
    """Project only family/defect labels and counts; never copy arbitrary fields."""
    groups = {}
    for row in column.values():
        if not isinstance(row, dict):
            continue
        key = (str(row.get("family") or "unknown"),
               str(row.get("defect_class") or "unknown"))
        group = groups.setdefault(key, {
            "family": key[0], "defect_class": key[1], "n_challenges": 0,
            "train_verified": 0, "eval_defect_absent": 0,
            "eval_defect_present": 0, "eval_undecidable": 0,
            "train_verified_eval_absent": 0, "aborted": 0,
            "progression_observed": 0, "progression_sum": 0.0,
        })
        group["n_challenges"] += 1
        verified = row.get("train_state") == "VERIFIED_REPAIR"
        group["train_verified"] += int(verified)
        present = row.get("defect_present")
        group["eval_defect_absent"] += int(present is False)
        group["eval_defect_present"] += int(present is True)
        group["eval_undecidable"] += int(present is not True and present is not False)
        group["train_verified_eval_absent"] += int(verified and present is False)
        group["aborted"] += int(row.get("aborted") is True)
        score = row.get("progression")
        if (isinstance(score, (int, float)) and not isinstance(score, bool)
                and math.isfinite(score) and 0 <= score <= 1):
            group["progression_observed"] += 1
            group["progression_sum"] += score
    if not groups:
        return {}
    rows = []
    for key in sorted(groups):
        group = groups[key]
        total = group.pop("progression_sum")
        count = group["progression_observed"]
        group["mean_progression"] = total / count if count else None
        rows.append(group)
    return {"version": 1, "evidence": "candidate_only_hidden_siblings",
            "n_challenges": sum(row["n_challenges"] for row in rows),
            "groups": rows}


def render(feedback: Dict[str, Any]) -> str:
    if not feedback:
        return ""
    return (
        "\n## Challenge validation feedback (self-improvement only)\n"
        "Use these family-level observations to improve reusable planning and "
        "defect diagnosis. These are candidate-only hidden sibling observations, "
        "not parent-child gains or independent final-test evidence. A missing "
        "defect does not establish task success; consider progression alongside "
        "it. Unknown/aborted outcomes are inconclusive, not confirmed failures "
        "or repairs. Small counts are tentative. Do not reward easier challenge "
        "selection or attribute a failed repair solely to the evaluator. "
        "No hidden seed, episode ID, prompt, or trajectory is provided.\n"
        + json.dumps(feedback, ensure_ascii=False) + "\n"
    )
