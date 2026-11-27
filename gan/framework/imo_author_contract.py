"""Shared, stdlib-only contract for challenge-anchored IMO problem authoring."""
from __future__ import annotations

import math
import json
from collections.abc import Mapping


ANCHOR_FIELDS = ("concepts", "failure_mechanism", "trigger_structure", "proof_obligation")
ANCHOR_IDENTITY_FIELDS = ("anchor_id", "source_challenge_id", "source_qid")
CANDIDATE_FIELDS = ("slot", "problem", "reference_solution", "grading_guidelines",
                    "anchor_witness", "p_target_failure")


AUDIT_PROTOCOL = "imo_problem_proof_audit_v3"
PROOF_CHECKS = ("statement", "derivation", "hypotheses", "boundary_cases", "completeness", "grading")
VERIFICATION_FIELDS = ("valid", "anchor_aligned", "source_supported", "nontrivial", "distinct")


def proof_audit_valid(verification):
    if not isinstance(verification, Mapping):
        return False
    checks = verification.get("proof_checks")
    return (verification.get("valid") is True and not verification.get("contract_errors")
            and isinstance(verification.get("provenance"), Mapping)
            and verification["provenance"].get("protocol") == AUDIT_PROTOCOL
            and isinstance(checks, Mapping) and set(checks) == set(PROOF_CHECKS)
            and isinstance(verification["provenance"].get("candidate_sha256"), str)
            and len(verification["provenance"]["candidate_sha256"]) == 64
            and all(isinstance(check, Mapping) and check.get("status") == "verified"
                    and isinstance(check.get("evidence"), str) and bool(check["evidence"].strip())
                    and bool(check.get("refs")) and bool(check.get("quotes"))
                    for check in checks.values()))


def verification_passed(verification):
    return (proof_audit_valid(verification) and verification.get("admitted") is True
            and all(verification.get(key) is True for key in VERIFICATION_FIELDS)
            and verification.get("findings") == [])


def source_reference(source_case):
    reference = source_case.get("source_reference")
    if not isinstance(reference, Mapping):
        raise ValueError("author requires private source_reference")
    return {key: _text(reference.get(key), "source_reference " + key)
            for key in ("solution", "grading_guidelines")}


def author_instruction(anchor, source_case, *, request_id, feedback=None):
    locked_anchor = validate_anchor(anchor)
    request_id = _text(request_id, "author request_id")
    if not isinstance(source_case, Mapping):
        raise ValueError("author source case must be an object")
    diagnostic = source_case.get("diagnostic") or {}
    if not isinstance(diagnostic, Mapping):
        raise ValueError("source diagnostic must be an object")
    source = {"diagnostic": {key: diagnostic[key] for key in (
        "challenge_id", "qid", "defect_type", "claim", "evidence_ref", "repair_criterion")
        if key in diagnostic},
        "problem": _text(source_case.get("problem"), "source problem"),
        "proof": _text(source_case.get("proof"), "parent proof"),
        "source_reference": source_reference(source_case)}
    revisions = list(feedback or [])
    if any(not isinstance(row, Mapping) or row.get("slot") not in ("train", "eval") for row in revisions):
        raise ValueError("author revision feedback must identify train/eval slots")
    slots = tuple(slot for slot in ("train", "eval")
                  if not revisions or any(row["slot"] == slot for row in revisions))
    instruction = (
        "Author new rigorous mathematical proof problems using the locked anchor and the "
        "private source reference as construction evidence. This is proof-guided construction, "
        "not solving an unrelated new problem from scratch. First choose a sound proof structure "
        "that realizes the target failure mechanism, adapt and justify each changed step, then "
        "state exactly the problem that this proof establishes. Return one candidate per requested slot. "
        "Each candidate needs a finalized complete reference_solution, IMO 0..7 grading_guidelines, "
        "an anchor_witness and p_target_failure (probability the frozen parent reproduces the target defect). "
        "Do not use revealed scores. The parent proof is diagnostic evidence, NOT the trusted solution. "
        "Check arithmetic, theorem hypotheses, boundary cases, necessity and sufficiency. "
        "If the construction fails, replace it before responding; never put abandoned calculations, "
        "self-corrections, revised problem statements or missing proof obligations into the final reference. "
        "Keep the problem, proof and grading mutually consistent. The problems must be solvable, "
        "nontrivial and structurally distinct from source and peer: variable renaming or changing "
        "numbers alone is insufficient. Preserve the semantic failure mechanism, not a mandatory "
        "solution method; accept correct alternative proofs. Only revise requested slots; accepted "
        "slots are frozen. Private references must not enter task/planner feedback.\n"
        + json.dumps({"request_id": request_id, "anchor": locked_anchor, "source_case": source,
                      "requested_slots": list(slots), "verification_feedback": revisions}, ensure_ascii=False))
    return instruction, slots


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _slots(slots):
    values = tuple(slots)
    if not values or len(set(values)) != len(values) or any(
            slot not in ("train", "eval") for slot in values):
        raise ValueError("slots must be a non-empty subset of train/eval")
    return values


def validate_anchor(anchor, require_identity=False):
    if not isinstance(anchor, Mapping):
        raise ValueError("anchor must be an object")
    extra = set(anchor) - set(ANCHOR_FIELDS) - set(ANCHOR_IDENTITY_FIELDS)
    if extra:
        raise ValueError("anchor contains undeclared fields: " + ", ".join(sorted(extra)))
    concepts = anchor.get("concepts")
    if not isinstance(concepts, list) or not concepts:
        raise ValueError("anchor concepts must be a non-empty list")
    out = {"concepts": [_text(value, "anchor concept") for value in concepts]}
    for field in ANCHOR_FIELDS[1:]:
        out[field] = _text(anchor.get(field), "anchor " + field)
    for field in ANCHOR_IDENTITY_FIELDS:
        if field in anchor or require_identity:
            out[field] = _text(anchor.get(field), "anchor " + field)
    return out


def validate_candidate(candidate, slots=("train", "eval")):
    slots = _slots(slots)
    if not isinstance(candidate, Mapping) or set(candidate) != set(CANDIDATE_FIELDS):
        raise ValueError("candidate must contain exactly " + ", ".join(CANDIDATE_FIELDS))
    out = {field: _text(candidate.get(field), "candidate " + field)
           for field in CANDIDATE_FIELDS[:-1]}
    if out["slot"] not in slots:
        raise ValueError("candidate slot must be one of: " + ", ".join(slots))
    probability = candidate.get("p_target_failure")
    if (isinstance(probability, bool) or not isinstance(probability, (int, float))
            or not math.isfinite(probability) or not 0 <= probability <= 1):
        raise ValueError("candidate p_target_failure must be a finite number in [0, 1]")
    out["p_target_failure"] = float(probability)
    return out


def validate_candidates(candidates, slots=("train", "eval")):
    slots = _slots(slots)
    if not isinstance(candidates, list) or len(candidates) != len(slots):
        raise ValueError("author must return exactly one candidate for each requested slot")
    rows = [validate_candidate(candidate, slots) for candidate in candidates]
    if {row["slot"] for row in rows} != set(slots):
        raise ValueError("author candidate slots must be unique and complete")
    return rows


def author_response_format(slots=("train", "eval")):
    slots = _slots(slots)
    fields = {field: {"type": "string", "minLength": 1}
              for field in CANDIDATE_FIELDS[:-1]}
    fields["slot"] = {"type": "string", "enum": list(slots)}
    fields["p_target_failure"] = {"type": "number", "minimum": 0, "maximum": 1}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "imo_anchored_author_v1", "strict": True,
            "schema": {
                "type": "object", "additionalProperties": False,
                "properties": {"candidates": {
                    "type": "array", "minItems": len(slots), "maxItems": len(slots),
                    "items": {"type": "object", "additionalProperties": False,
                              "properties": fields, "required": list(CANDIDATE_FIELDS)},
                }},
                "required": ["candidates"],
            },
        },
    }
