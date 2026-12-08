"""Bounded task-instruction marker observations. No effectiveness verdicts.

V1 supports distinctive uppercase string prefixes in task_agent.py only.
It does not claim branch execution, trigger opportunities, or final post-CM
model-message delivery. Source, tool results and role discussions never count.
"""
from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

from gan.framework.execution_contract import fingerprint

MARKER = re.compile(r"^\[?([A-Z][A-Z0-9_-]*(?: [A-Z][A-Z0-9_-]*)+)(?=[:\]\n]|$)")


def candidates(source):
    tree = ast.parse(source)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            match = MARKER.match(node.value.strip())
            if match and 8 <= len(match[1]) <= 80:
                found.add(match[1])
    return sorted(found)[:24], len(found)


def observe(source, trajectory_path, *, expected_inputs=None):
    markers, total = candidates(source)
    counts = {marker: 0 for marker in markers}
    examples = {marker: [] for marker in markers}
    inputs = malformed = 0
    missing = not Path(trajectory_path).is_file()
    if not missing:
        with open(trajectory_path, encoding="utf-8") as stream:
            for line_no, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    malformed += 1
                    continue
                if not isinstance(row, dict):
                    malformed += 1
                    continue
                if row.get("kind") != "input" or not isinstance(row.get("text"), str):
                    continue
                inputs += 1
                for marker in markers:
                    if marker in row["text"]:
                        counts[marker] += 1
                        if len(examples[marker]) < 3:
                            examples[marker].append(line_no)
    return {
        "version": 1, "source_hash": fingerprint(source),
        "scope": "task_agent.py uppercase markers in archived task input records",
        "input_records": inputs, "expected_inputs": expected_inputs,
        "coverage": ("missing" if missing else "partial" if malformed else
                     "count_matches" if expected_inputs == inputs else "unknown"),
        "malformed_records": malformed, "candidates_total": total,
        "candidates_omitted": total - len(markers),
        "trigger_opportunities": "unknown",
        "effectiveness": "not_assessed",
        "limitation": "Absence is not proof of failure. Input records precede "
                      "possible CM rendering; they do not certify final delivery. "
                      "Matching text does not establish which code branch produced it.",
        "trajectory_path": str(trajectory_path),
        "markers": [{"marker": m, "input_records_matched": counts[m],
                     "status": "observed" if counts[m] else "mechanism_unobserved",
                     "evidence_lines": examples[m]} for m in markers],
    }


def audit_node(code_root, meta, trajectory_path):
    commit = meta.get("code_commit") or meta.get("base_commit")
    if not commit or not code_root:
        return {"version": 1, "status": "unavailable", "reason": "no committed source"}
    source = subprocess.run(
        ["git", "-c", f"safe.directory={Path(code_root).resolve().as_posix()}",
         "-C", str(code_root), "show", f"{commit}:task_agent.py"],
        capture_output=True, check=True, encoding="utf-8", timeout=15).stdout
    expected = None
    report_path = meta.get("report_path")
    if report_path and Path(report_path).is_file():
        with open(report_path, encoding="utf-8") as stream:
            rows = json.load(stream).get("episodes", [])
        if rows and all(type(r.get("steps")) is int and not r.get("aborted") for r in rows):
            expected = sum(r["steps"] for r in rows)
    report = observe(source, trajectory_path, expected_inputs=expected)
    report["code_commit"] = commit
    return report
