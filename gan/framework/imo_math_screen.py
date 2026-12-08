"""Local fatal-only screening contract and Luna request; no production changes."""
from __future__ import annotations

import hashlib
import json

from domains.imo.challenge_contract import resolve_refs
from domains.imo.challenge_space import audit_request, object_schema, response_format
from gan.framework.imo_author_contract import PROOF_CHECKS

PROTOCOL = "imo_fatal_math_screen_v1"
REVIEWER = "gpt-6-luna"
REVIEW_POLICY = "fatal_only_screen_not_proof_certification"
RUBRIC_KINDS = ("legacy_bands", "itemized_points")
SEVERITIES = ("fatal_error", "concern", "advisory")
ISSUE_TYPES = ("false_statement", "invalid_implication", "missing_case", "unproved_key_obligation",
               "incorrect_scoring", "presentation")

PROMPT = """Perform a permissive FATAL-ERROR SCREEN of this immutable mathematical
candidate, not a detailed proof audit or a certification of correctness. P is the
statement, R the proposed reference proof, C the scoring guidelines. Do not solve
the problem again, reconstruct every lemma, or demand every detail of R. Neither
R nor C is guaranteed correct, but your inability to verify a step is not evidence
that it is false. When unsure, allow it and record a nonblocking concern.

Report fatal_error ONLY for a concrete decisive error in the central mathematical
argument that defeats the claimed conclusion/construction and cannot be resolved
by ordinary competition-proof reading or routine local completion. Cite the
actual claim and explain the contradiction, counterexample or unavoidable invalid
implication and its fatal effect. A potentially unproved step or a case you did
not understand is concern, not fatal_error. Never reject because a derivation is
compressed, a standard lemma is invoked briefly, or an intermediate comparison,
boundedness-to-constancy step or elementary consequence is not fully expanded.

Accept ordinary substitutions, renamings, elementary algebra, counting conventions,
and conventional ellipses truncated at their stated endpoint (including small
indices). Check definitions and safe/free movement regions before alleging a
formula mismatch or an invalid symmetry. Do not turn notation or presentation
into a fatal logical error. Novelty, simplicity, challenge alignment and stylistic
quality are outside this screen. Do not invent a fatal objection to fill a form.

Rubric types are caller-owned:
- legacy_bands: Partial/Almost are CONDITIONAL classes of contestant work, not
  assertions about omissions in R. The reference need not follow every scoring
  route; absence of point values/full-credit tier is not an error.
- itemized_points: the caller checks integer allocation and total seven. Do not
  re-audit scoring detail here. Any rubric or scoring concern is nonblocking.

Return findings only, one per distinct issue, not six check-by-check verdicts.
Severity fatal_error means the decisive central error defined above; concern means
any uncertainty or nonfatal mathematical/scoring concern; advisory means a minor
presentation suggestion. check is only an issue category, not a checklist to fill.
No findings is a normal result. Use actual supplied P/R/C line IDs, which may be
combined to explain a single issue. Give concise objection and impact; no repeated
issues or replacement proof search. Overall evidence is a short screening summary,
not a second step-by-step audit. Say 'no fatal error identified', not 'proved
correct', when no fatal issue is found. Do not supply proof_checks, valid or
math_passed; the caller derives the screening result. Echo rubric_kind and
candidate_sha256. Return exactly one complete JSON object matching the schema.
INPUT:
"""


def build_request(candidate, anchor, source, rubric_kind="itemized_points"):
    if rubric_kind not in RUBRIC_KINDS:
        raise ValueError("unsupported_rubric_kind")
    original_prompt, original_fmt = audit_request(candidate, anchor, source)
    payload = json.loads(original_prompt.split("INPUT:\n", 1)[1])
    payload["rubric_kind"] = rubric_kind
    original_props = original_fmt["json_schema"]["schema"]["properties"]
    refs = sorted({ref for value in original_props["proof_checks"]["properties"].values()
                   for ref in value["properties"]["refs"]["items"]["enum"]})
    finding = object_schema({
        "check": {"type": "string", "enum": list(PROOF_CHECKS)},
        "severity": {"type": "string", "enum": list(SEVERITIES)},
        "issue_type": {"type": "string", "enum": list(ISSUE_TYPES)},
        "refs": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": refs}},
        "objection": {"type": "string", "minLength": 8},
        "impact": {"type": "string", "minLength": 8},
    })
    fmt = response_format(PROTOCOL, object_schema({
        "candidate_sha256": original_props["candidate_sha256"],
        "rubric_kind": {"type": "string", "enum": [rubric_kind]},
        "findings": {"type": "array", "items": finding},
        "evidence": {"type": "string", "minLength": 8},
    }))
    return PROMPT + json.dumps(payload, ensure_ascii=False, sort_keys=True), fmt


def reviewer_request(prompt, fmt):
    return {"model": REVIEWER, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 32768, "response_format": fmt}


def substantive(value):
    return isinstance(value, str) and len(value.strip()) >= 8 and any(c.isalnum() for c in value)


def parse_review(raw, fmt, candidate):
    value = json.loads(raw)
    props = fmt["json_schema"]["schema"]["properties"]
    actual_hash = hashlib.sha256(json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    if (not isinstance(value, dict) or set(value) != set(props)
            or actual_hash != props["candidate_sha256"]["enum"][0]
            or value["candidate_sha256"] != props["candidate_sha256"]["enum"][0]
            or value["rubric_kind"] != props["rubric_kind"]["enum"][0]
            or not substantive(value["evidence"])
            or not isinstance(value["findings"], list)):
        raise ValueError("invalid_core_audit_envelope")
    sources = {"P": candidate["problem"], "R": candidate["reference_solution"],
               "C": candidate["grading_guidelines"]}

    def evidence_refs(refs):
        allowed = props["findings"]["items"]["properties"]["refs"]["items"]["enum"]
        if (not isinstance(refs, list) or not refs
                or any(not isinstance(ref, str) or ref not in allowed for ref in refs)):
            raise ValueError("invalid_core_audit_refs")
        return [resolve_refs([r], sources[r[0]], r[0], "screen")[0] for r in refs]

    for finding in value["findings"]:
        if (not isinstance(finding, dict)
                or set(finding) != {"check", "severity", "issue_type", "refs", "objection", "impact"}
                or finding["check"] not in PROOF_CHECKS or finding["severity"] not in SEVERITIES
                or finding["issue_type"] not in ISSUE_TYPES
                or not substantive(finding["objection"]) or not substantive(finding["impact"])):
            raise ValueError("invalid_core_audit_finding")
        finding["quotes"] = evidence_refs(finding["refs"])
        severity = finding["severity"]
        if finding["issue_type"] == "presentation":
            finding["severity"] = "advisory"
        elif severity == "fatal_error" and (finding["check"] == "grading"
                or finding["issue_type"] in {"incorrect_scoring", "unproved_key_obligation"}):
            finding["severity"] = "concern"
        if finding["severity"] != severity:
            finding["reported_severity"] = severity
    blocking = [f for f in value["findings"] if f["severity"] == "fatal_error"]
    # Compatibility for the local repair caller; these are issue categories,
    # not six mathematical certifications manufactured from an empty finding list.
    checks = {}
    for key in PROOF_CHECKS:
        related = [f for f in value["findings"] if f["check"] == key]
        checks[key] = {"status": "refuted" if any(f in blocking for f in related)
                      else "uncertain" if related else "not_examined",
                      "refs": list(dict.fromkeys(r for f in related for r in f["refs"])),
                      "quotes": [q for f in related for q in f["quotes"]],
                      "evidence": " ".join(f["objection"] for f in related) or "Not individually audited."}
    value.update(valid=not blocking, math_passed=not blocking, blocking_findings=blocking,
                 proof_checks=checks, proof_passed=None, grading_passed=None, proof_certified=False,
                 concern_findings=[f for f in value["findings"] if f["severity"] == "concern"],
                 advisory_findings=[f for f in value["findings"] if f["severity"] == "advisory"],
                 review_policy=REVIEW_POLICY, protocol=PROTOCOL)
    return value
