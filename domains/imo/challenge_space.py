"""Proof-guided mathematics generation and independent reference-proof audit.

No model routing or persistence lives here. Trusted callers provide an author
and a fixed ``complete(stage=..., prompt=..., response_format=...)`` callback.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Mapping
from domains.imo.challenge_contract import resolve_refs

from gan.framework.imo_author_contract import (
    AUDIT_PROTOCOL, PROOF_CHECKS, VERIFICATION_FIELDS, source_reference,
    validate_anchor, validate_candidate, verification_passed,
)

CHECK_FIELDS = VERIFICATION_FIELDS


class ChallengeSpaceError(ValueError):
    """An author or fixed-verifier response violates its contract."""


def object_schema(properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


def response_format(name, schema):
    return {"type": "json_schema", "json_schema": {
        "name": name, "strict": True, "schema": schema}}


def parse_object(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise ChallengeSpaceError("expected_json_object")
    return copy.deepcopy(dict(value))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_source(source_case):
    if (not isinstance(source_case, Mapping)
            or not {"diagnostic", "problem", "proof"} <= set(source_case)
            or not isinstance(source_case["diagnostic"], Mapping)
            or not _text(source_case["problem"]) or not _text(source_case["proof"])):
        raise ChallengeSpaceError("invalid_source_case")


def _fingerprint(problem):
    normalized = re.sub(r"\s+", " ", problem).strip().casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


AUDIT_PROMPT = """You are a fixed mathematics proof reviewer. The ONLY object
under review is candidate below, not any other problem. No source problem or
source solution is supplied. Do not solve the problem independently. Check the
submitted proof's actual deductions, not what its rubric asks a solver to prove.
For every non-uncertain check cite numbered candidate lines: P=problem,
R=reference_solution, C=grading_guidelines. Derivation and completeness must cite
R lines, grading must cite C lines, statement must cite P lines. Explain the
actual calculation or implication checked. Test small substitutions and parity
when relevant. The statement is immutable: changing it inside the proof is a
rejection. Contradictory draft calculations or an incorrect formula rewarded by
the rubric are invalid. If justification is missing, mark uncertain; do not
invent a replacement proof. Set valid=true only if all proof checks are verified.
findings lists defects only, never praise. Echo the supplied candidate_sha256.
Return only the requested JSON.
INPUT:\n"""

ALIGNMENT_PROMPT = """Review anchor alignment and structural distinction only.
Candidate mathematics has already undergone a separate, source-free proof audit.
The SOURCE is context, not the candidate being reviewed. Check that the source
parent proof actually has the anchor defect and that the candidate instantiates
that same semantic failure mechanism. Accept valid alternative methods. Changing
constants or renaming variables alone is not structural novelty. Check nontriviality
and distinction from source and peer. Do not re-solve either problem. findings
lists failed checks only. Echo candidate_sha256. Return the requested JSON.
INPUT:\n"""


def _candidate_hash(item):
    return hashlib.sha256(json.dumps(item, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _numbered(text, prefix):
    return "".join(f"[{prefix}{i:04d}] {line}" for i, line in
                   enumerate(text.splitlines(keepends=True), 1))


def audit_request(candidate, anchor, source_case, *, peer=None):
    """Mathematics review sees only the immutable candidate, never the source."""
    item = validate_candidate(candidate)
    validate_anchor(anchor)
    _validate_source(source_case)
    source_reference(source_case)
    check = object_schema({
        "status": {"type": "string", "enum": ["verified", "refuted", "uncertain"]},
        "refs": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "evidence": {"type": "string", "minLength": 1},
    })
    fmt = response_format(AUDIT_PROTOCOL, object_schema({
        "candidate_sha256": {"type": "string"}, "valid": {"type": "boolean"},
        "proof_checks": object_schema({key: copy.deepcopy(check) for key in PROOF_CHECKS}),
        "findings": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "evidence": {"type": "string", "minLength": 1},
    }))
    payload = {"candidate_sha256": _candidate_hash(item), "candidate": {
        "problem": _numbered(item["problem"], "P"),
        "reference_solution": _numbered(item["reference_solution"], "R"),
        "grading_guidelines": _numbered(item["grading_guidelines"], "C")}}
    return AUDIT_PROMPT + json.dumps(payload, ensure_ascii=False, sort_keys=True), fmt


def verify_problem(candidate, anchor, source_case, *, complete, peer=None):
    """Bind candidate-only proof evidence before consulting source alignment."""
    item = validate_candidate(candidate)
    candidate_hash = _candidate_hash(item)
    prompt, fmt = audit_request(item, anchor, source_case, peer=peer)
    audited = parse_object(complete(stage="audit", prompt=prompt, response_format=fmt))
    if (set(audited) != {"candidate_sha256", "valid", "proof_checks", "findings", "evidence"}
            or audited["candidate_sha256"] != candidate_hash or type(audited["valid"]) is not bool
            or not isinstance(audited["findings"], list)
            or not all(_text(x) for x in audited["findings"]) or not _text(audited["evidence"])):
        raise ChallengeSpaceError("invalid_candidate_proof_audit")
    checks = audited["proof_checks"]
    if not isinstance(checks, Mapping) or set(checks) != set(PROOF_CHECKS):
        raise ChallengeSpaceError("invalid_proof_checks")
    sources = {"P": item["problem"], "R": item["reference_solution"], "C": item["grading_guidelines"]}
    for key, check in checks.items():
        if (not isinstance(check, Mapping) or set(check) != {"status", "refs", "evidence"}
                or check["status"] not in {"verified", "refuted", "uncertain"} or not _text(check["evidence"])
                or not isinstance(check["refs"], list)):
            raise ChallengeSpaceError("invalid_proof_check@" + key)
        quotes, prefixes = [], set()
        for ref in check["refs"]:
            prefix = ref[0] if isinstance(ref, str) and ref else ""
            if prefix not in sources:
                raise ChallengeSpaceError("wrong_candidate_evidence_source@" + key)
            quotes.extend(resolve_refs([ref], sources[prefix], prefix, key + ".refs"))
            prefixes.add(prefix)
        required = {"statement": "P", "derivation": "R", "completeness": "R", "grading": "C"}.get(key)
        if check["status"] != "uncertain" and (not quotes or (required and required not in prefixes)):
            raise ChallengeSpaceError("candidate_check_without_required_evidence@" + key)
        check["quotes"] = quotes
    if any(check["status"] != "verified" for check in checks.values()):
        audited["valid"] = False
    proof_ok = audited["valid"] and not audited["findings"]
    gates = dict.fromkeys(CHECK_FIELDS[1:], False)
    alignment_hash = None
    if proof_ok:
        properties = {key: {"type": "boolean"} for key in CHECK_FIELDS[1:]}
        align_format = response_format("imo_anchor_alignment_v3", object_schema({
            **properties, "candidate_sha256": {"type": "string"},
            "findings": {"type": "array", "items": {"type": "string", "minLength": 1}},
            "evidence": {"type": "string", "minLength": 1}}))
        align_prompt = ALIGNMENT_PROMPT + json.dumps({"candidate_sha256": candidate_hash,
            "candidate": item, "anchor": anchor, "source_case": source_case,
            "peer_problem": (peer or {}).get("problem", "")}, ensure_ascii=False, sort_keys=True)
        aligned = parse_object(complete(stage="alignment", prompt=align_prompt, response_format=align_format))
        if (set(aligned) != set(properties) | {"candidate_sha256", "findings", "evidence"}
                or aligned["candidate_sha256"] != candidate_hash
                or any(type(aligned[key]) is not bool for key in properties)
                or not isinstance(aligned["findings"], list)
                or not all(_text(x) for x in aligned["findings"]) or not _text(aligned["evidence"])):
            raise ChallengeSpaceError("invalid_anchor_alignment")
        gates.update({key: aligned[key] for key in properties})
        audited["findings"].extend(aligned["findings"])
        audited["alignment_evidence"] = aligned["evidence"]
        alignment_hash = hashlib.sha256(align_prompt.encode()).hexdigest()
    duplicates = [_fingerprint(source_case["problem"])]
    if peer:
        duplicates.append(_fingerprint(peer["problem"]))
    if _fingerprint(item["problem"]) in duplicates:
        gates["distinct"] = False
        audited["findings"].append("identical_problem")
    admitted = proof_ok and all(gates.values()) and not audited["findings"]
    if not admitted and not audited["findings"]:
        audited["findings"] = ["proof_check_failed_or_uncertain" if not proof_ok else "alignment_check_failed"]
    result = {"admitted": admitted, **audited, **gates,
        "provenance": {"protocol": AUDIT_PROTOCOL, "candidate_sha256": candidate_hash,
                       "audit_prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                       "alignment_prompt_sha256": alignment_hash}}
    assert not admitted or verification_passed(result)
    return result


def materialize_pair(anchor, source_case, *, author, complete, request_id):
    """Generate two slots and revise failed slots at most once before probing.

    Provider/runtime failures propagate, so callers can persist pending work.
    Mathematical rejection remains attempt evidence. A successful peer freezes.
    """
    anchor = validate_anchor(anchor)
    _validate_source(source_case)
    if not _text(request_id):
        raise ChallengeSpaceError("invalid_request_id")
    admitted, attempts, feedback = {}, [], None
    allocated = 2
    for revision in range(2):
        pending = [slot for slot in ("train", "eval") if slot not in admitted]
        if revision:
            allocated += len(pending)
        reply = parse_object(author(anchor=copy.deepcopy(anchor), source_case=copy.deepcopy(source_case),
                                    request_id=request_id, feedback=feedback))
        if set(reply) - {"candidates", "truncated", "token_budget_exhausted"}:
            raise ChallengeSpaceError("invalid_author_result")
        candidates = [] if reply.get("truncated") or reply.get("token_budget_exhausted") else reply.get("candidates")
        if not isinstance(candidates, list):
            candidates = []
        by_slot = {}
        for raw in candidates:
            slot = raw.get("slot") if isinstance(raw, Mapping) else None
            if slot not in pending or slot in by_slot:
                raise ChallengeSpaceError("unexpected_or_duplicate_author_slot")
            by_slot[slot] = raw
        feedback = []
        for slot in pending:
            raw = by_slot.get(slot)
            attempt = {"attempt_id": f"{request_id}/{AUDIT_PROTOCOL}/{revision}/{slot}",
                       "slot": slot, "revision": revision, "candidate": copy.deepcopy(raw),
                       "verification": None, "status": "rejected"}
            try:
                item = validate_candidate(raw)
            except ValueError as exc:
                attempt["reason"] = str(exc)
                feedback.append({"slot": slot, "findings": [str(exc)]})
            else:
                peer_slot = "eval" if slot == "train" else "train"
                peer = admitted.get(peer_slot) or by_slot.get(peer_slot)
                if not isinstance(peer, Mapping) or not _text(peer.get("problem")):
                    peer = None
                verification = verify_problem(item, anchor, source_case,
                                              complete=complete, peer=peer)
                attempt["verification"] = verification
                if verification["admitted"]:
                    admitted[slot] = {**item, "verification": verification}
                    attempt["status"] = "admitted"
                else:
                    feedback.append({"slot": slot, "candidate": item, "findings": verification["findings"],
                                     "proof_checks": verification["proof_checks"]})
            attempts.append(attempt)
        if len(admitted) == 2:
            break
    pair_draft = None
    if len(admitted) == 2:
        pair_draft = {"source_qid": anchor.get("source_qid", source_case["diagnostic"].get("qid")),
                      "anchor_id": anchor.get("anchor_id"), **admitted}
    return {"status": "materialized" if pair_draft else "rejected",
            "anchor": anchor, "candidates": admitted, "pair_draft": pair_draft,
            "attempts": attempts, "allocated_slots": allocated, "request_id": request_id,
            "verification_protocol": AUDIT_PROTOCOL,
            "reason": "" if pair_draft else "no_verified_pair"}
