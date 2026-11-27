"""Shared, stdlib-only contract for challenge-anchored IMO problem authoring."""
from __future__ import annotations

import math
from collections.abc import Mapping


ANCHOR_FIELDS = ("concepts", "failure_mechanism", "trigger_structure", "proof_obligation")
ANCHOR_IDENTITY_FIELDS = ("anchor_id", "source_challenge_id", "source_qid")
CANDIDATE_FIELDS = ("slot", "problem", "reference_solution", "grading_guidelines",
                    "anchor_witness", "p_target_failure")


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
