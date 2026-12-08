"""Shared bounded GLM/SOL/Luna generation policy; registration is caller-owned."""
from __future__ import annotations

import copy
import json
import hashlib

from domains.imo.challenge_space import object_schema, response_format
from gan.framework.imo_author_contract import validate_candidate, validate_candidates
from gan.framework.imo_math_screen import build_request, parse_review, reviewer_request
from gan.framework import models


class ReplayRequestError(RuntimeError):
    def __init__(self, diagnostic):
        self.diagnostic = diagnostic
        super().__init__(json.dumps(diagnostic))


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def request_body(model_key, prompt, response_format, remaining):
    entry = models.resolve_entry(model_key)
    body = {"model": entry["model"].removeprefix("openai/"),
            "messages": [{"role": "user", "content": prompt}], "temperature": 0.0,
            "max_tokens": min(32768, remaining), "response_format": response_format}
    if entry.get("reasoning_effort") is not None:
        body["reasoning_effort"] = entry["reasoning_effort"]
    return body

SOLVER = "gpt-6.2-sol"
PROTOCOL = "imo_sol_trial_v6"
STAGES = ("author", "solve", "rubric", "audit", "effect")
TOKEN_BUDGET = 196608  # Input + output across every stage/retry of one slot.


class Exhausted(RuntimeError):
    pass


def audit_failure_kind(diagnostic=None, contract=False):
    diagnostic = diagnostic or {}
    if contract:
        return "audit_contract_failure"
    if diagnostic.get("finish_reason") == "repeat":
        return "audit_repeat"
    if diagnostic.get("exception_class") == "TimeoutError" or diagnostic.get("outcome") == "deadline":
        return "audit_timeout"
    if diagnostic.get("phase") == "budget":
        return "audit_budget_exhausted"
    if diagnostic.get("phase") == "interrupted_attempt":
        return "audit_interrupted"
    if diagnostic.get("failure_code") in {"invalid_response_json", "invalid_completion_json",
                                           "invalid_completion_envelope"}:
        return "audit_response_invalid"
    return "audit_request_failure"


def compact_audit_request(candidate, anchor, source, rubric_kind="itemized_points"):
    return build_request(candidate, anchor, source, rubric_kind)


def audit_retry_body(body, failure_kind):
    result = copy.deepcopy(body)
    result["messages"][0]["content"] = (
        "RETRY (the only retry of this audit): the previous request failed as " + failure_kind + ". "
        "Start a fresh audit of the SAME immutable candidate. Do not infer any mathematics "
        "from that service failure. Return one complete JSON object, with focused evidence "
        "under each check and only a short overall conclusion; no repeated text or search "
        "for replacement proofs. Preserve every check, allowed line source and candidate hash.\n\n"
        + body["messages"][0]["content"])
    return result


class SlotCalls:
    """At most two question candidates; each support stage retries once."""
    def __init__(self, slot, invoke, record):
        self.slot, self.invoke, self.record = slot, invoke, record
        self.counts = dict.fromkeys(STAGES, 0)
        self.history = []
        self.generation = 0
        self.by_generation = {0: dict.fromkeys(STAGES, 0)}

    def start_generation(self, index):
        if index not in (0, 1):
            raise Exhausted("question_retry_exhausted")
        self.generation = index
        self.by_generation.setdefault(index, dict.fromkeys(STAGES, 0))

    def call(self, stage, body, parse):
        current = self.by_generation[self.generation]
        retry_body = body
        # Transport/format retries belong to this candidate's stage; they must
        # not consume the distinct, single question-replacement opportunity.
        while current[stage] < 2:
            index = self.counts[stage]
            self.counts[stage] += 1
            current[stage] += 1
            label = f"{stage}-{self.slot}-r{index}"
            item = {"stage": stage, "attempt": index, "generation": self.generation,
                    "candidate_attempt": current[stage] - 1, "request_sha256": digest(retry_body)}
            self.history.append(item)
            try:
                raw = self.invoke(label, retry_body)
                value = parse(raw)
            except ReplayRequestError as exc:
                item.update(status="request_failure", diagnostic=exc.diagnostic)
                if stage == "audit":
                    item["failure_kind"] = audit_failure_kind(exc.diagnostic)
            except (ValueError, TypeError, KeyError) as exc:
                item.update(status="contract_failure", detail=str(exc))
                if stage == "audit":
                    item["failure_kind"] = audit_failure_kind(contract=True)
            else:
                item["status"] = "returned"
                self.record(label + "-parsed", value)
                self.record("attempts-" + self.slot, self.history)
                return value
            self.record("attempts-" + self.slot, self.history)
            if stage == "audit":
                retry_body = audit_retry_body(body, item["failure_kind"])
        raise Exhausted(stage + "_attempts_exhausted")


def sol_body(prompt, fmt):
    return {"model": SOLVER, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 32768, "response_format": fmt}


def solve_request(problem):
    fmt = response_format("imo_blind_sol_answer_v2", object_schema({
        "status": {"type": "string", "enum": ["proved", "counterexample", "unresolved"]},
        "proof": {"type": "string", "minLength": 8}}))
    return sol_body(
        "Solve this immutable problem independently. Give a rigorous complete proof, "
        "one logical step per physical line, including conditions, boundary cases, "
        "existence and global completeness. Finite search cannot exclude an infinite "
        "tail. For a false assertion return a verified counterexample; for an unfinished "
        "proof return unresolved and the missing obligation. An empty solution set to a "
        "find-all problem can be proved and is not a counterexample. Return only JSON.\n"
        + json.dumps({"problem": problem}, ensure_ascii=False), fmt)


def parse_answer(raw):
    value = json.loads(raw)
    if (not isinstance(value, dict) or set(value) != {"status", "proof"}
            or value["status"] not in {"proved", "counterexample", "unresolved"}
            or not isinstance(value["proof"], str) or len(value["proof"].strip()) < 8):
        raise ValueError("invalid_solver_answer")
    return value


def proved_answer(raw):
    value = parse_answer(raw)
    if value["status"] != "proved":
        raise ValueError("solver_" + value["status"])
    return value


def rubric_request(problem, proof):
    fmt = response_format("imo_sol_rubric_v2", object_schema({
        "items": {"type": "array", "minItems": 1, "items": object_schema({
            "label": {"type": "string", "minLength": 1},
            "points": {"type": "integer", "minimum": 1, "maximum": 7},
            "criterion": {"type": "string", "minLength": 8}})},
        "total_points": {"type": "integer", "enum": [7]}}))
    return sol_body(
        "Write an itemized IMO rubric for the immutable problem and frozen proposed "
        "proof. Return integer additive points summing exactly to 7, with unique labels "
        "and substantive criteria corresponding to proved steps. Do not edit or complete "
        "the proof, change the problem, or insert a replacement proof. Award only sound "
        "progress. Correct alternative methods are accepted by the framework. JSON only.\n"
        + json.dumps({"problem": problem, "reference_solution": proof}, ensure_ascii=False), fmt)


def parse_rubric(raw):
    value = json.loads(raw)
    if (not isinstance(value, dict) or set(value) != {"items", "total_points"}
            or type(value["total_points"]) is not int or value["total_points"] != 7
            or not isinstance(value["items"], list) or not value["items"]):
        raise ValueError("invalid_rubric_envelope")
    labels, total = set(), 0
    for item in value["items"]:
        if (not isinstance(item, dict) or set(item) != {"label", "points", "criterion"}
                or type(item["points"]) is not int or not 1 <= item["points"] <= 7
                or not isinstance(item["label"], str) or not item["label"].strip()
                or not isinstance(item["criterion"], str) or len(item["criterion"].strip()) < 8):
            raise ValueError("invalid_rubric_item")
        label = item["label"].strip()
        if label in labels:
            raise ValueError("duplicate_rubric_label")
        labels.add(label)
        total += item["points"]
    if total != 7:
        raise ValueError("rubric_points_must_sum_to_7")
    return value


def render_rubric(value):
    return "\n".join(["Total 7 points. Accept correct alternative methods; award only sound proved progress."]
        + [f"{i['label']}: {i['points']} points — {i['criterion']}" for i in value["items"]])


def parse_math(raw, fmt, candidate):
    return parse_review(raw, fmt, candidate)


def effect_request(candidate, anchor, source, peer):
    fmt = response_format("imo_problem_effect_v3", object_schema({
        "candidate_sha256": {"type": "string", "enum": [digest(candidate)]},
        "quality": {"type": "string", "enum": ["valid", "invalid", "uncertain"]},
        "reasons": {"type": "array", "items": {"type": "string", "enum": [
            "ambiguous_statement", "inconsistent_statement", "off_target_train"]}},
        "anchor_aligned": {"type": "boolean"}, "simple": {"type": "boolean"},
        "evidence": {"type": "string", "minLength": 8}}))
    prompt = (
        "Evaluate this mathematically reviewed question's effect. Never reject a question "
        "merely because it is simple, has no solutions, or has an elementary alternative "
        "proof. Novelty is NOT an admission requirement in this experiment: constants-only "
        "changes, renaming, close variants and copies are NOT rejection reasons. Do not relabel "
        "lack of novelty as off_target_train. Simplicity is diagnostic only. A train question must instantiate the anchor's "
        "semantic obligation, but must not require its possibly incorrect formulas or a "
        "particular method; a valid alternative method is acceptable. An eval question may "
        "test other capabilities and need not align with the anchor. Reject only an ambiguous "
        "or inconsistent statement, or off_target_train for train ONLY, supported by a genuinely "
        "different semantic obligation, never merely a difference/similarity of constants or method. "
        "Do not reject because a diagnostic claim/source anchor is wrong. Report uncertainty "
        "rather than invent a defect. quality=valid requires no reasons; invalid requires "
        "at least one allowed reason. Evidence must support each reason. JSON only.\nINPUT:\n"
        + json.dumps({"candidate_sha256": digest(candidate), "candidate": candidate,
                      "anchor": anchor, "source_case": source,
                      "peer_problem": peer or ""}, ensure_ascii=False))
    return request_body("domains.imo_problem_verification", prompt, fmt, 32768)


def parse_effect(raw, candidate):
    value = json.loads(raw)
    keys = {"candidate_sha256", "quality", "reasons", "anchor_aligned", "simple", "evidence"}
    allowed = {"ambiguous_statement", "inconsistent_statement", "off_target_train"}
    if (not isinstance(value, dict) or set(value) != keys or value["candidate_sha256"] != digest(candidate)
            or value["quality"] not in ("valid", "invalid", "uncertain")
            or type(value["simple"]) is not bool or type(value["anchor_aligned"]) is not bool
            or not isinstance(value["evidence"], str) or len(value["evidence"].strip()) < 8
            or not isinstance(value["reasons"], list)
            or any(not isinstance(r, str) or r not in allowed for r in value["reasons"])
            or (candidate["slot"] == "eval" and "off_target_train" in value["reasons"])
            or (value["quality"] == "valid" and value["reasons"])
            or (value["quality"] == "invalid" and not value["reasons"])
            or (candidate["slot"] == "train" and value["quality"] == "valid"
                and not value["anchor_aligned"])):
        raise ValueError("invalid_effect_audit")
    if value["quality"] == "uncertain":
        raise ValueError("effect_uncertain")
    return value


def author_request(slot, anchor, source, prefix, feedback=None):
    fmt = response_format("imo_statement_author_v3", object_schema({
        "problem": {"type": "string", "minLength": 8},
        "anchor_witness": {"type": "string", "minLength": 8},
        "p_target_failure": {"type": "number", "minimum": 0, "maximum": 1}}))
    prompt = (prefix + "\n\n# Task\nAuthor ONE fresh IMO-style problem, not its solution or rubric. "
        "Use the source and anchor as fallible construction context. Novelty is not required "
        "in this experiment; constants-only variants and simple questions are allowed. "
        "A train question should exercise the semantic "
        "obligation; an eval question can assess broader generalization. Simple questions "
        "are allowed. Do not quote private source solutions in the problem. JSON only.\n"
        + json.dumps({"slot": slot, "anchor": anchor, "source_case": source,
                      "rejection_feedback": feedback}, ensure_ascii=False))
    return request_body("gan.evaluator", prompt, fmt, 32768)


def parse_statement(raw):
    value = json.loads(raw)
    item = validate_candidate({"slot": "train", "reference_solution": "not supplied",
                              "grading_guidelines": "not supplied", **value})
    if set(value) != {"problem", "anchor_witness", "p_target_failure"}:
        raise ValueError("invalid_statement_fields")
    return {key: item[key] for key in value}


def static_fallback(row, fallback, record):
    """Use existing dataset evidence directly: zero solve/rubric/review calls."""
    keys = ("candidate", "answer", "rubric", "math_review", "effect_review")
    row["generated_support"] = {key: row.pop(key) for key in keys if key in row}
    row.update(status="fallback_ready", fallback_used=True,
               fallback={key: fallback[key] for key in ("qid", "origin", "problem", "subset",
                         "fixed_val_overlap", "reused_fallback") if key in fallback},
               generation_credit_eligible=False, independent_transfer_evidence=False,
               math_review={"status": "skipped_static_fallback", "math_passed": None,
                            "basis": "existing_dataset_reference"},
               effect_review={"status": "skipped_static_fallback"},
               candidate={"slot": row["slot"], "problem": fallback["problem"],
                          "reference_solution": fallback["reference_solution"],
                          "grading_guidelines": fallback["grading_guidelines"],
                          "anchor_witness": "static fallback; not a newly generated question",
                          "p_target_failure": 0.5})
    record("candidate-" + row["slot"], row["candidate"])


def run_slot(slot, anchor, source, original, fallback, peer, prefix, invoke, record):
    calls = SlotCalls(slot, invoke, record)
    row = {"slot": slot, "status": "incomplete", "human_review": "pending", "quality_failures": [],
           "fallback_used": False, "original": original, "selection_pressure": "unchanged_not_executed"}
    target = copy.deepcopy(original)
    feedback = None
    stage = "author"
    try:
        for generation in range(2):
            calls.start_generation(generation)
            if target is None or generation:
                stage = "author"
                try:
                    statement = calls.call("author", author_request(slot, anchor, source, prefix, feedback),
                                           parse_statement)
                    target = {"slot": slot, **statement}
                except Exhausted:
                    row["author_failed"] = True
                    static_fallback(row, fallback, record)
                    break
            # The new candidate owns its own one-retry support counters. Keep
            # previous rejected candidates in quality_failures, never as active proof.
            for key in ("answer", "rubric", "candidate", "math_review", "effect_review"):
                row.pop(key, None)
            problem = target["problem"]
            record(f"target-{slot}-g{generation}", target)
            while True:
                stage = "solve"
                answer = calls.call("solve", solve_request(problem), proved_answer)
                row["answer"] = answer
                record("answer-" + slot, answer)
                while True:
                    stage = "rubric"
                    rubric = calls.call("rubric", rubric_request(problem, answer["proof"]), parse_rubric)
                    candidate = validate_candidate({**target, "reference_solution": answer["proof"],
                                                    "grading_guidelines": render_rubric(rubric)})
                    row.update(candidate=candidate, rubric=rubric)
                    record("candidate-" + slot, candidate)
                    prompt, fmt = compact_audit_request(candidate, anchor, source)
                    stage = "audit"
                    report = calls.call("audit", reviewer_request(prompt, fmt),
                                        lambda raw: parse_math(raw, fmt, candidate))
                    row["math_review"] = report
                    if report["math_passed"]:
                        break
                    failed = {key for key, check in report["proof_checks"].items() if check["status"] != "verified"}
                    if failed == {"grading"}:
                        continue
                    break
                if report["math_passed"]:
                    break
            stage = "effect"
            effect = calls.call("effect", effect_request(candidate, anchor, source, peer),
                                lambda raw: parse_effect(raw, candidate))
            row["effect_review"] = effect
            if effect["quality"] == "valid":
                row.update(status="admitted")
                break
            feedback = {"previous_problem": candidate["problem"], "reasons": effect["reasons"],
                        "evidence": effect["evidence"]}
            row["quality_failures"].append({"kind": "question_quality", "generation": generation,
                "candidate": candidate, "math_review": report, "review": effect})
        else:
            static_fallback(row, fallback, record)
    except Exhausted as exc:
        last = calls.history[-1] if calls.history else {}
        if stage == "audit" and last.get("status") in {"request_failure", "contract_failure"}:
            row.update(failed_stage=stage, reason=last.get("failure_kind", "audit_request_failure"),
                       exhausted_reason=str(exc), audit_service_failures=[item for item in calls.history
                           if item["stage"] == "audit" and item.get("failure_kind")])
            static_fallback(row, fallback, record)
        else:
            row.update(status="incomplete", failed_stage=stage, reason=str(exc),
                       generation_credit_eligible=False)
    row.update(stage_calls=calls.counts, per_generation_stage_calls=calls.by_generation,
               attempts=calls.history)
    record("result-" + slot, row)
    return row


def run_trial(anchor, source, originals, invoke, record, *, val_fallback, prefix=""):
    if originals:
        originals = validate_candidates(originals)
    by_slot = {item["slot"]: item for item in (originals or [])}
    train_fallback = {"qid": anchor["source_qid"], "origin": "source_train", "problem": source["problem"],
                      "reference_solution": source["source_reference"]["solution"],
                      "grading_guidelines": source["source_reference"]["grading_guidelines"]}
    rows = []
    for slot in ("train", "eval"):
        other = "eval" if slot == "train" else "train"
        peer = (by_slot.get(other) or {}).get("problem", "")
        if slot == "eval" and rows and rows[0].get("candidate"):
            peer = rows[0]["candidate"]["problem"]
        row = run_slot(slot, anchor, source, by_slot.get(slot),
                       train_fallback if slot == "train" else val_fallback,
                       peer, prefix, invoke, record)
        rows.append(row)
    status = ("ready" if all(r["status"] in {"admitted", "fallback_ready"} for r in rows)
              else "incomplete" if any(r["status"] == "incomplete" for r in rows) else "rejected")
    return {"protocol": PROTOCOL, "status": status, "human_review": "pending", "slots": rows,
            "selection_pressure": "unchanged_not_executed", "task_or_gan_calls": 0}
