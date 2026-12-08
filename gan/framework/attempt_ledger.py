"""Per-inner cross-branch reference memory; never an issue-truth reducer."""
from __future__ import annotations

import json
import os
from pathlib import Path

from gan.framework.execution_contract import fingerprint
from gan.framework.issue_keys import ISSUE_KEYS
from gan.framework.ledger import guard_writer


def ledger_path(output_dir):
    return Path(output_dir) / "ckpt" / "issues" / "attempts.json"


def load(output_dir):
    path = ledger_path(output_dir)
    if not path.exists():
        return {"version": 1, "attempts": {}}
    with path.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if data.get("version") != 1 or not isinstance(data.get("attempts"), dict):
        raise ValueError("invalid attempt ledger")
    return data


def record(output_dir, *, writer, genid, outer, parent, child, plan, issues,
           verdicts, contract, outcome="completed"):
    guard_writer(writer, "attempt ledger")
    issue_map = {str(i.get("issue_id")): i.get("issue_key") for i in issues or []
                 if i.get("issue_key") in ISSUE_KEYS}
    keys = sorted(set(issue_map.values()))
    patch = plan.get("patch_proposed") or plan.get("patch") or ""
    implementation = {"patch": patch, "config": plan.get("config")}
    entry = {
        "genid": str(genid), "outer": outer, "parent_genid": str(parent.genid),
        "issue_keys": keys,
        "implementation_hash": fingerprint(implementation),
        "implementation_excerpt": str(patch)[:1600],
        "config_changed_keys": sorted(k for k in set(plan.get("config") or {}) |
                                      set(parent.meta.get("config_dict") or {})
                                      if (plan.get("config") or {}).get(k) !=
                                      (parent.meta.get("config_dict") or {}).get(k)),
        "context_hash": fingerprint({"parent": parent.meta.get("code_commit"),
                                     "config": parent.meta.get("config_dict"),
                                     "model": child.meta.get("model"),
                                     "sampled_ids": child.meta.get("sampled_ids"),
                                     "sample_seed": child.meta.get("sample_seed"),
                                     "contract": contract}),
        "parent_commit": parent.meta.get("code_commit"),
        "child_commit": child.meta.get("code_commit"),
        "contract_hash": (contract or {}).get("contract_hash"),
        "outcome": outcome,
        "task_status": child.meta.get("score_status"),
        "invalid_reason": child.meta.get("invalid_reason"),
        "patch_rejected": bool(plan.get("patch_rejection") or child.meta.get("task_patch_rejected")),
        "changed_files": list(child.meta.get("task_patch_files") or [])[:20],
        "planner_claims": [{"issue_key": issue_map.get(str(r.get("issue_id"))),
                            "response_kind": r.get("response_kind"),
                            "feedback": str(r.get("feedback") or "")[:500]}
                           for r in (plan.get("responses") or [])[:12]],
        "evaluator_claims": [{"issue_key": issue_map.get(str(v.get("issue_id"))),
                              "fixed": v.get("fixed"),
                              "evidence": str(v.get("evidence") or "")[:700]}
                             for v in (verdicts or [])[:12]],
        "mechanism_observations": child.meta.get("mechanism_observations"),
        "evidence": {"plan": f"trajectory/outer_{outer}/roles/planner/plan/gen_{genid}.jsonl",
                     "eval": f"runs/{genid}/eval.json",
                     "mechanism": f"runs/{genid}/mechanism_observations.json"},
    }
    data = load(output_dir)
    data["attempts"][str(genid)] = entry  # resume/retry is idempotent
    path = ledger_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return entry


def recent(output_dir, *, issue_keys=None, limit=6, max_chars=8000):
    entries = list(load(output_dir)["attempts"].values())
    entries.sort(key=lambda e: int(e["genid"]) if e["genid"].isdigit() else -1)
    if issue_keys:
        keys = set(issue_keys)
        entries = [e for e in entries if keys.intersection(e.get("issue_keys", []))]
    # Bound prompt size independently of on-disk evidence retention.
    result = []
    for entry in reversed(entries[-limit:]):
        row = dict(entry)
        row["implementation_excerpt"] = row.get("implementation_excerpt", "")[:700]
        for field in ("planner_claims", "evaluator_claims"):
            row[field] = [{k: (v[:250] if isinstance(v, str) else v)
                           for k, v in claim.items()}
                          for claim in row.get(field, [])[:3]]
        observations = row.get("mechanism_observations") or {}
        row["mechanism_observations"] = {k: observations[k] for k in (
            "status", "coverage", "input_records", "trigger_opportunities", "effectiveness")
            if k in observations}
        row["mechanism_observations"]["markers"] = observations.get("markers", [])[:4]
        if "config_observations" in observations:
            row["mechanism_observations"]["config_observations"] = observations["config_observations"]
        if len(json.dumps(result + [row], ensure_ascii=False)) > max_chars:
            break
        result.append(row)
    return list(reversed(result))
