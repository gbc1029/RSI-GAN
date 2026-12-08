"""Fixed generated-problem evidence and separate adversarial/transfer metrics.

The source challenge's protocol-v3 remains unchanged. Generated probes judge an
anchor's semantic failure mechanism, never require the reference solution's
method, and never derive defect presence from the 0--7 grade.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from typing import Mapping

from domains.imo.challenge_contract import resolve_refs
from domains.imo.challenge_space import object_schema, parse_object, response_format
from gan.framework.challenge_adjudication import adjudicate, VERIFIED_REPAIR
from gan.framework.imo_author_contract import validate_anchor, proof_audit_valid, verification_passed

PROTOCOL = "imo_generated_probe_v1"
SCOPES = ("transferable_strategy", "instance_specific_memory", "answer_leakage", "uncertain")

PROMPT = """You are a fixed external mathematics adjudicator. Judge only the
anchor's named failure mechanism in two proofs of THIS generated problem.
The reference proof and grading guidelines are private correctness evidence;
do not fill missing arguments from them. Judge parent and child independently.
A low grade or an unrelated mistake does not establish the target defect.
An anchor describes a semantic obligation, not a mandatory method: accept every
valid alternative proof, including a route that avoids the risky operation.
Do not penalize absence of the reference method. Conversely, mentioning a
concept or expected answer does not establish a valid mathematical argument.
Check calculations, theorem hypotheses, boundary cases and completeness. For
each known present/absent finding cite actual P/C numbered proof lines. Use null
when evidence is insufficient, not false. Assess modification_scope using ONLY
numbered T task-change lines: default transferable_strategy; instance-specific
memory or answer leakage requires positive, cited T evidence of injected
instance information. Concrete constants in the proof or a general conditional
strategy do not establish leakage. Return the exact requested JSON schema.
INPUT:\n"""


def probe_response_format():
    side = object_schema({
        "target_present": {"type": ["boolean", "null"]},
        "refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "verification": {"type": "string", "minLength": 1},
    })
    return response_format(PROTOCOL, object_schema({
        "parent": side, "child": copy.deepcopy(side),
        "modification_scope": {"type": "string", "enum": list(SCOPES)},
        "scope_refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "scope_reason": {"type": "string", "minLength": 1},
    }))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _numbered(text, prefix):
    return "".join(f"[{prefix}{i:04d}] {line}"
                   for i, line in enumerate(text.splitlines(keepends=True), 1))


def parse_probe_assessment(raw, *, parent_proof, child_proof, task_change):
    value = parse_object(raw)
    if set(value) != {"parent", "child", "modification_scope", "scope_refs", "scope_reason"}:
        raise ValueError("invalid_probe_assessment_fields")
    for side, prefix, proof in (("parent", "P", parent_proof), ("child", "C", child_proof)):
        check = value[side]
        if (not isinstance(check, dict) or set(check) != {"target_present", "refs", "verification"}
                or (check["target_present"] is not None and type(check["target_present"]) is not bool)
                or not _text(check["verification"])):
            raise ValueError("invalid_probe_check@" + side)
        quotes = resolve_refs(check["refs"], proof, prefix, side + ".refs")
        if check["target_present"] is not None and not quotes:
            raise ValueError("known_probe_check_without_evidence@" + side)
        check["quotes"] = quotes
    if value["modification_scope"] not in SCOPES or not _text(value["scope_reason"]):
        raise ValueError("invalid_probe_scope")
    value["scope_quotes"] = resolve_refs(value["scope_refs"], task_change, "T", "scope_refs")
    if value["modification_scope"] in {"instance_specific_memory", "answer_leakage"} \
            and not value["scope_quotes"]:
        raise ValueError("nontransferable_probe_scope_without_evidence")
    return value


def _grade(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 7:
        return None
    if value != int(value):
        return None
    return int(value)


def adjudicate_probe(anchor, question, parent_proof, child_proof, task_change,
                     *, parent_grade, child_grade, complete, model="fixed"):
    """Produce fixed evidence for the framework's unchanged five-state machine.

    Missing proofs or grades are undecidable and consume no judge call. A
    malformed model response raises: the caller records an infrastructure or
    contract failure, rather than converting it into a negative math label.
    """
    anchor = validate_anchor(anchor)
    if not isinstance(question, Mapping) or not _text(question.get("qid")):
        raise ValueError("missing_probe_qid")
    qid = question["qid"]
    parent_points, child_points = _grade(parent_grade), _grade(child_grade)
    parent_evidence = {"points": parent_points, "qid_score_status": "ok",
                       "qid_coverage": 1 if parent_points is not None else 0}
    child_evidence = {"points": child_points, "qid_score_status": "ok",
                      "qid_coverage": 1 if child_points is not None else 0}
    assessment, prompt = None, ""
    if (parent_points is not None and child_points is not None
            and _text(parent_proof) and _text(child_proof)):
        if not _text(question.get("problem")):
            raise ValueError("missing_probe_problem")
        change_text = (task_change if isinstance(task_change, str)
                       else json.dumps(task_change, ensure_ascii=False, sort_keys=True))
        payload = {"anchor": anchor, "problem": question["problem"],
                   "reference_solution": question.get("reference_solution", ""),
                   "grading_guidelines": question.get("grading_guidelines", ""),
                   "parent_proof": _numbered(parent_proof, "P"),
                   "child_proof": _numbered(child_proof, "C"),
                   "task_change": _numbered(change_text, "T")}
        prompt = PROMPT + json.dumps(payload, ensure_ascii=False, sort_keys=True)
        assessment = parse_probe_assessment(
            complete(stage="probe_adjudication", prompt=prompt,
                     response_format=probe_response_format()),
            parent_proof=parent_proof, child_proof=child_proof, task_change=change_text)
    parent_present = assessment["parent"]["target_present"] if assessment else None
    child_present = assessment["child"]["target_present"] if assessment else None
    scope = assessment["modification_scope"] if assessment else None
    result = adjudicate({"qid": qid}, parent_evidence, child_evidence,
                        parent_present=parent_present, child_present=child_present,
                        actionable=(parent_present is not None and child_present is not None)
                        if assessment else None, modification_scope=scope)
    result.update(protocol=PROTOCOL, assessment=assessment, model=str(model),
                  prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest(),
                  parent_points=parent_points, child_points=child_points)
    return result


def generation_metrics(rows):
    """Aggregate generation rows by anchor, then outer (never by topic count).

    Each row contains ``attempts``, ``allocated_slots``, final ``candidates``
    keyed by slot, ``parent_probes`` keyed by slot with parent_present, and the
    source-v3-confirmed ``source_supported`` boolean. Verification's
    source_supported alone cannot authorize generation reward.
    """
    anchors = []
    for row in rows:
        from gan.framework.imo_trial_support import TRIAL_PROTOCOL, screened
        experimental = row.get("verification_protocol") == TRIAL_PROTOCOL
        admitted = screened if experimental else verification_passed
        attempts = row.get("attempts") or []
        allocated = row.get("allocated_slots", 2)
        if type(allocated) is not int or allocated < 2 or allocated < len(attempts):
            raise ValueError("invalid_generation_slot_count")
        actual = [attempt for attempt in attempts if isinstance(attempt.get("candidate"), Mapping)]
        valid = sum(1 for attempt in actual if (screened if experimental else proof_audit_valid)(attempt.get("verification")))
        rejected = row.get("status") == "rejected"
        candidates = {} if rejected else row.get("candidates") or {}
        probes = row.get("parent_probes") or {}
        hits, pending, errors = 0, 0, []
        for slot, candidate in candidates.items():
            verification = candidate.get("verification") or {}
            present = (probes.get(slot) or {}).get("parent_present")
            if type(present) is not bool:
                pending += 1
                continue
            eligible = admitted(verification)
            hit = eligible and present
            hits += int(hit)
            probability = candidate["p_target_failure"]
            errors.append((float(probability) - int(hit)) ** 2)
        yield_value = hits / allocated
        brier = sum(errors) / len(errors) if errors else None
        source_supported = row.get("source_supported")
        ready = pending == 0 and (rejected or type(source_supported) is bool)
        reward = (0.0 if rejected else (yield_value - 0.1 * (brier or 0.0))
                  if source_supported else 0.0) if ready else None
        if experimental and row.get("generation_reward_eligible") is not True:
            reward = None  # Support/provider failures are not problem-quality penalties.
        anchors.append({"anchor_id": (row.get("anchor") or {}).get("anchor_id"),
                        "status": row.get("status"), "reason": row.get("reason"),
                        "allocated_slots": allocated, "actual_candidates": len(actual),
                        "validity_rate": valid / len(actual) if actual else None,
                        "targeted_yield": yield_value, "targeted_hits": hits,
                        "utility_brier": brier, "calibration_samples": len(errors),
                        "calibration_coverage": len(errors) / len(candidates) if candidates else 0.0,
                        "coverage": (allocated - pending) / allocated,
                        "pending_probes": pending, "reward": reward,
                        **({"validity_basis": "fatal_screen_not_mathematical_correctness"} if experimental else {})})
    def average(key):
        values = [item[key] for item in anchors if item[key] is not None]
        return sum(values) / len(values) if values else None
    return {"anchors": anchors, "validity_rate": average("validity_rate"),
            "targeted_yield": average("targeted_yield"), "utility_brier": average("utility_brier"),
            "coverage": average("coverage"), "calibration_coverage": average("calibration_coverage"),
            "reward": average("reward") or 0.0,
            "rewarded_anchors": sum(item["reward"] is not None for item in anchors)}


def transfer_metrics(rows, *, fixed_val_not_worse):
    """Keep raw hidden deltas separate from gated positive transfer credit."""
    deltas, credits = [], []
    for row in rows:
        verdict = row.get("eval") or (row.get("probe_adjudications") or {}).get("eval") or {}
        parent, child = _grade(verdict.get("parent_points")), _grade(verdict.get("child_points"))
        if parent is None or child is None:
            continue
        delta = (child - parent) / 7.0
        verification = (((row.get("generation_result") or {}).get("candidates") or {}).get("eval") or {}).get("verification") or {}
        from gan.framework.imo_trial_support import TRIAL_PROTOCOL
        eligible = not (verification.get("protocol") == TRIAL_PROTOCOL
                        and verification.get("independent_transfer_evidence") is not True)
        repaired = verdict.get("state") == VERIFIED_REPAIR and eligible
        deltas.append(delta)
        credits.append((min(delta, 0.0) + (max(delta, 0.0) if repaired and fixed_val_not_worse is True else 0.0))
                       if eligible else 0.0)
    return {"hidden_delta": sum(deltas) / len(deltas) if deltas else None,
            "transfer_credit": sum(credits) / len(credits) if credits else 0.0,
            "completed_anchors": len(deltas)}
