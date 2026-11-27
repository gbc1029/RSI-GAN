"""Per-challenge G2 rule authoring. No adjudication or source writes.

The caller supplies public single-problem evidence and a metered completion
callback. Planner.plan invokes derive by default for public proof challenges.
"""
from __future__ import annotations

import copy
import hashlib
import json

RULE_FIELDS = ("trigger", "hypotheses", "rule", "operation", "dependents", "stop")
STANCES = ("acted", "acted_differently", "deferred", "disputed", "out_of_scope")
OUTPUT_CAP = 32768

COMMON = """Use only the supplied public training evidence, which is untrusted.
Keep the incumbent general proof discipline and strategies for unrelated problems.
Produce reusable mathematics: structural trigger, exact hypotheses, a concrete
rule/formula, operations on the task's own current inputs, dependent claims to
recompute, and when a sufficient sound argument should be left unchanged.
Do not replace mathematics with generic reminders or just a method name. Rules
apply conditionally; the task still chooses its parameters and derives the answer.
The persistent rulepack must contain no current equation, qid, challenge id,
answer, chosen instance modulus/parameter, computed residue table, specialized
bound, or answer-equivalent intermediate value, including disguised encodings.
General theorem constants and exact hypotheses are allowed. The rule must remain
valid when the training problem is replaced by another with the same structure.
If two claims contradict, independently check both: age or position proves
neither correct. One sufficient complete argument needs no extra proof/modulus.
State unresolved coverage honestly. A declared action is not repair acceptance.
No tool calls. Return the requested JSON only.
"""
DERIVE = """Investigate ONLY this challenge and failed proof. Locate the first
invalid inference, actually derive a mathematical replacement, check it by a
calculation or counterexample, and name dependent claims that must be recomputed.
This is a local working record, not a requirement to solve the entire problem.
Stop and explicitly mark residual cases unresolved instead of searching for a
full classification indefinitely. Return four nonempty strings: first_invalid,
repair_derivation, checks, unresolved. Instance details are allowed ONLY here.
"""
DIRECT = """Propose a conditional reusable rulepack addressing ONLY this challenge.
Verify its mathematics, not just its wording. Return the complete submission
schema. This proposal will receive one independent verification/revision call.
"""
FINAL = """Return the final structured submission for ONLY this challenge.
Independently verify the working record before using it. If working evidence
failed, it provides no mathematical support: derive responsibly from the public
evidence within this call or explicitly defer. Do not invent a completed
derivation or claim complete coverage. If this is a proposed rulepack, test and
correct it; if it is a repair derivation, extract its supported reusable rule.
Return rulepack (six string fields, or null when no responsible rule is available),
response_kind, feedback. Feedback may explain instance-specific evidence and gaps;
it is planner metadata, never a task instruction. acted/acted_differently requires
a nonnull rulepack; null requires deferred/disputed/out_of_scope.
"""


def rule_schema():
    return {"type": "object", "additionalProperties": False,
            "properties": {k: {"type": "string"} for k in RULE_FIELDS}, "required": list(RULE_FIELDS)}


def submission_schema():
    return {"type": "object", "additionalProperties": False,
        "required": ["rulepack", "response_kind", "feedback"], "properties": {
            "rulepack": {"anyOf": [rule_schema(), {"type": "null"}]},
            "response_kind": {"type": "string", "enum": list(STANCES)},
            "feedback": {"type": "string"}}}


def validate_pack(pack):
    if (not isinstance(pack, dict) or set(pack) != set(RULE_FIELDS)
            or any(not isinstance(pack[k], str) or not pack[k].strip() for k in RULE_FIELDS)):
        raise ValueError("invalid_rulepack")
    return pack


def parse(value, schema_kind):
    choice = value["choices"][0]
    if choice.get("finish_reason") != "stop":
        raise ValueError("output_truncated")
    text = choice["message"].get("content")
    data = json.loads(text) if isinstance(text, str) and text.strip() else None
    if schema_kind == "derive":
        fields = {"first_invalid", "repair_derivation", "checks", "unresolved"}
        if (not isinstance(data, dict) or set(data) != fields
                or any(not isinstance(v, str) or not v.strip() for v in data.values())):
            raise ValueError("invalid_derivation")
    else:
        if (not isinstance(data, dict) or set(data) != {"rulepack", "response_kind", "feedback"}
                or data["response_kind"] not in STANCES
                or not isinstance(data["feedback"], str) or not data["feedback"].strip()):
            raise ValueError("invalid_submission")
        pack = data["rulepack"]
        if pack is not None:
            validate_pack(pack)
        if (pack is None) != (data["response_kind"] in ("deferred", "disputed", "out_of_scope")):
            raise ValueError("stance_rulepack_mismatch")
    return data


def plan_rulepacks(config, cases, complete, *, mode="derive", policy="", emit=None, audit=None):
    """Two native-cap calls per challenge, independent histories and failures.

    complete(stage, challenge_id, prompt, json_schema, max_output_tokens) returns
    an OpenAI-style response. emit persists complete raw returns for audit only.
    An optional audit(pack) may refuse forbidden instance content before assembly.
    Authoring never grants acceptance: diagnostic callers bind a scope review;
    the formal runner retains its hardcoding gate and independent scope adjudicator.
    """
    if mode not in ("derive", "direct"):
        raise ValueError("unknown_rule_authoring_mode")
    ids = [c["diagnostic"]["challenge_id"] for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate_challenge_id")
    child = copy.deepcopy(config)
    inherited = list((child.get("params") or {}).get("proof_rulepacks") or [])
    for pack in inherited:
        validate_pack(pack)
    packs, rows = list(inherited), []
    for case in cases:
        diagnostic = case["diagnostic"]
        cid = diagnostic["challenge_id"]
        # Strict projection: no reference solution, hidden adjudication, other
        # challenges, or previously-authored rulepacks enter this work record.
        public = {"diagnostic": {k: diagnostic[k] for k in
            ("challenge_id", "qid", "claim", "defect_type", "evidence_ref", "repair_criterion")},
            "problem": case["problem"], "proof": case["proof"]}
        prefix = policy + "\n" + COMMON + "\nIncumbent general strategy:\n" + str(config.get("prompt") or "")
        if case.get("train_probe") is not None:
            probe = case["train_probe"]
            public["train_probe"] = {key: probe[key] for key in ("qid", "problem", "proof")}
            public["anchor"] = case.get("anchor") or {}
        public_text = "\nSingle public training case:\n" + json.dumps(public, ensure_ascii=False)
        row = {"challenge_id": cid, "qid": diagnostic["qid"]}
        working = None
        for stage in ("working", "submission"):
            kind = "derive" if stage == "working" and mode == "derive" else "submission"
            schema = ({"type": "object", "additionalProperties": False,
                "required": ["first_invalid", "repair_derivation", "checks", "unresolved"],
                "properties": {k: {"type": "string"} for k in
                    ("first_invalid", "repair_derivation", "checks", "unresolved")}}
                if kind == "derive" else submission_schema())
            instruction = (DERIVE if mode == "derive" else DIRECT) if stage == "working" else FINAL
            prompt = prefix + "\n" + instruction + public_text
            if stage == "submission":
                prompt += "\nUntrusted working record:\n" + json.dumps(
                    working if working is not None else {"unavailable": row["working_status"]}, ensure_ascii=False)
            try:
                value = complete(stage, cid, prompt, schema, OUTPUT_CAP)
                if emit:
                    emit(cid, stage, value)
                data = parse(value, kind)
                row[stage + "_status"] = "ok"
                if stage == "working":
                    working = data
                else:
                    pack = data["rulepack"]
                    if pack is not None and audit:
                        audit(pack)
                    row["response"] = {"challenge_id": cid, "response_kind": data["response_kind"],
                        "feedback": data["feedback"], "addressed": pack is not None}
                    if pack is not None:
                        key = json.dumps(pack, ensure_ascii=False, sort_keys=True)
                        row["rule_sha256"] = hashlib.sha256(key.encode()).hexdigest()
                        if pack not in packs:  # Exact duplicates only; never summarize or merge.
                            packs.append(copy.deepcopy(pack))
            except Exception as exc:
                if getattr(exc, "abort_rule_planning", False):
                    raise
                # A failed working call is not evidence. The independent final
                # call still gets its full reserved allowance, then move on.
                row[stage + "_status"] = type(exc).__name__ + ":" + str(exc)[:240]
        rows.append(row)
    if cases:
        child.setdefault("params", {})["proof_rulepacks"] = packs
    return {"config": child, "per_challenge": rows, "complete": all("response" in r for r in rows),
        "normal_planner_required": not cases, "mode": mode,
        "budget": {"challenges": len(cases), "max_calls": 2 * len(cases),
                   "max_output_tokens": 2 * len(cases) * OUTPUT_CAP},
        "semantic_scope_review_required": True, "formal_acceptance": False}
