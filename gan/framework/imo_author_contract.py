"""Shared, stdlib-only contract for challenge-anchored IMO problem authoring."""
from __future__ import annotations

import math
import json
from collections.abc import Mapping


ANCHOR_FIELDS = ("concepts", "failure_mechanism", "trigger_structure", "proof_obligation")
ANCHOR_IDENTITY_FIELDS = ("anchor_id", "source_challenge_id", "source_qid")
CANDIDATE_FIELDS = ("slot", "problem", "reference_solution", "grading_guidelines",
                    "anchor_witness", "p_target_failure")


AUTHOR_PROTOCOL = "imo_proof_construction_v1"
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
    # Keep diagnostic evidence, but avoid duplicating quotes/raw reviewer responses.
    revisions = [{"slot": row["slot"], "candidate": row.get("candidate"),
                  "findings": [{"finding_index": i, "defect": finding}
                               for i, finding in enumerate(row.get("findings", []))],
                  "proof_checks": {key: {field: check.get(field) for field in
                                         ("status", "evidence", "refs", "contract_errors")}
                                   for key, check in (row.get("proof_checks") or {}).items()
                                   if check.get("status") != "verified" or check.get("contract_errors")}}
                 for row in revisions]
    instruction = (
        "CONSTRUCTION stage. Use the source reference to construct a complete, sound proof FIRST, "
        "then the exact problem it establishes. Return a draft per requested slot, not a rubric. "
        "Explain source-proof steps retained, every structural change and its newly justified steps "
        "in adaptation. Constants-only changes and renaming are insufficient novelty. In sanity_checks "
        "show actual arithmetic/substitutions, parity/valuations, theorem hypotheses, boundary cases, "
        "and a global completeness argument, as applicable. The reference_solution must already be "
        "a complete proof. Use separate physical lines for proof steps. No abandoned calculations or "
        "self-correction transcript. If a construction fails, rebuild it before returning. "
        "The anchor and repair_criterion are fallible diagnostic claims: preserve the semantic defect, "
        "but independently check and correct their numerical formulas and proposed solutions. "
        "The parent proof is NOT a trusted solution; check the supplied source reference too. "
        "Do not treat a claimed formula as true merely because it appears in the anchor. "
        "For revisions, repair_responses must address EVERY indexed finding with its finding_index "
        "and a concrete correction; do not merely repeat the defect or say it is fixed. Rebuild an "
        "invalid construction if necessary. For an initial draft use an empty repair_responses array. "
        "Only revise requested slots; accepted slots stay frozen. No revealed scores. "
        "This is the no-tools author seat, not an evaluator tool session. Private references remain private.\n"
        + json.dumps({"protocol": AUTHOR_PROTOCOL, "request_id": request_id,
                      "anchor": locked_anchor, "source_case": source,
                      "requested_slots": list(slots), "verification_feedback": revisions}, ensure_ascii=False))
    return instruction, slots


DRAFT_FIELDS = ("slot", "adaptation", "reference_solution", "sanity_checks", "problem", "repair_responses")


def construction_response_format(slots):
    fields = {key: {"type": "string", "minLength": 1} for key in DRAFT_FIELDS[:-1]}
    fields["slot"] = {"type": "string", "enum": list(_slots(slots))}
    fields["repair_responses"] = {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "properties": {"finding_index": {"type": "integer", "minimum": 0},
                       "correction": {"type": "string", "minLength": 8}},
        "required": ["finding_index", "correction"]}}
    return {"type": "json_schema", "json_schema": {
        "name": AUTHOR_PROTOCOL, "strict": True,
        "schema": {"type": "object", "additionalProperties": False,
                   "properties": {"drafts": {"type": "array", "minItems": len(slots),
                       "maxItems": len(slots), "items": {"type": "object", "additionalProperties": False,
                           "properties": fields, "required": list(DRAFT_FIELDS)}}},
                   "required": ["drafts"]}}}


def validate_drafts(value, slots, feedback=None):
    if not isinstance(value, Mapping) or set(value) != {"drafts"}:
        raise ValueError("construction response must contain only drafts")
    drafts = value["drafts"]
    if not isinstance(drafts, list) or len(drafts) != len(slots):
        raise ValueError("construction requires one draft per requested slot")
    expected = {row["slot"]: len(row.get("findings", [])) for row in (feedback or [])}
    result = []
    for draft in drafts:
        if not isinstance(draft, Mapping) or set(draft) != set(DRAFT_FIELDS):
            raise ValueError("invalid construction draft fields")
        row = {key: _text(draft.get(key), "draft " + key) for key in DRAFT_FIELDS[:-1]}
        repairs = draft["repair_responses"]
        if not isinstance(repairs, list):
            raise ValueError("draft repair_responses must be an array")
        indexes = []
        for repair in repairs:
            if (not isinstance(repair, Mapping) or set(repair) != {"finding_index", "correction"}
                    or type(repair["finding_index"]) is not int):
                raise ValueError("invalid repair response")
            indexes.append(repair["finding_index"])
            if len(_text(repair["correction"], "repair correction")) < 8:
                raise ValueError("repair correction must be substantive")
        if sorted(indexes) != list(range(expected.get(row["slot"], 0))):
            raise ValueError("repair responses must cover every indexed finding exactly once")
        result.append({**row, "repair_responses": repairs})
    if {row["slot"] for row in result} != set(slots):
        raise ValueError("draft slots must be unique and complete")
    return result


class AuthorConstructionError(ValueError):
    """Model-authored construction/finalization violates the author contract."""


def run_author_pipeline(anchor, source_case, *, request_id, complete, feedback=None):
    """Two fresh author calls; only finalized candidates cross the existing IPC seam."""
    prompt, slots = author_instruction(anchor, source_case, request_id=request_id, feedback=feedback)
    raw = complete(stage="construct", prompt=prompt, response_format=construction_response_format(slots))
    try:
        drafts = validate_drafts(json.loads(raw) if isinstance(raw, str) else raw, slots, feedback)
    except ValueError as exc:
        raise AuthorConstructionError("construct:" + str(exc)) from exc
    prompt = (
        "FINALIZATION stage. The supplied draft problem statements are now IMMUTABLE. "
        "Check and finalize the supplied proofs, keeping every corrected step sound; do not solve a "
        "different problem or change a statement to rescue an invalid proof. Return only finalized "
        "candidates. reference_solution must be a complete, consistent proof with explicit final "
        "answer, existence and global completeness, with separate physical lines for logical steps. "
        "Remove abandoned reasoning and unresolved self-corrections. Derive grading_guidelines ONLY "
        "from the final proof, with itemized points totaling 7; do not reward incorrect formulas or "
        "unproved assertions. Accept correct alternative methods. Explain the semantic target in "
        "anchor_witness and estimate p_target_failure. The anchor's numerical claims are fallible. "
        "Do not insert private references into the problem. This is the no-tools author seat.\n"
        + json.dumps({"protocol": AUTHOR_PROTOCOL, "request_id": request_id,
                      "anchor": validate_anchor(anchor), "drafts": drafts}, ensure_ascii=False))
    raw = complete(stage="finalize", prompt=prompt, response_format=author_response_format(slots))
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(value, Mapping) or set(value) != {"candidates"}:
            raise ValueError("finalization response must contain only candidates")
        candidates = validate_candidates(value["candidates"], slots)
        problems = {row["slot"]: row["problem"] for row in drafts}
        if any(row["problem"] != problems[row["slot"]] for row in candidates):
            raise ValueError("finalization changed a locked draft problem")
    except ValueError as exc:
        raise AuthorConstructionError("finalize:" + str(exc)) from exc
    return candidates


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
