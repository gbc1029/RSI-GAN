"""Opt-in main-loop bridge for the tested GLM/SOL/Luna v6 experiment."""
from __future__ import annotations

import copy
import csv
import json
import os
from pathlib import Path
import time

from gan.framework import challenge_ledger as ledger, paths
from gan.framework.imo_sol_trial import (PROTOCOL, SOLVER, TOKEN_BUDGET, ReplayRequestError,
                                          digest, run_trial)
from gan.framework.imo_trial_support import (STAGE_LABELS, candidate_hash, model_entries)
from gan.framework.imo_math_screen import REVIEW_POLICY
from gan.framework import imo_probe_runner as probes


def _read(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def _usage(output):
    calls = {}
    if output and os.path.isdir(output):
        for path in Path(output).rglob("*.llm_calls.jsonl"):
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue  # A killed worker can leave one unfinished telemetry line.
                calls[row.get("call_id") or str(path) + line] = row
    totals = [row.get("usage", {}).get("total_tokens") for row in calls.values()]
    return {"total_tokens": sum(totals)} if totals and all(type(n) is int and n > 0 for n in totals) else None


def _once(runner, *, stage, body, scope, outer, writer):
    """One broker launch, one upstream call; SlotCalls owns the sole retry."""
    probes._guard(runner, writer)
    output, rc, log = None, None, ""
    reclaimable = False
    start = time.monotonic()
    try:
        run_dir = probes._runtime(runner, scope, domain="imo_generation")
        question_path = os.path.join(run_dir, "input", "questions.csv")
        probes._write_csv(question_path, [{"Request ID": scope, "Prompt": body["messages"][0]["content"],
            "Response Format": json.dumps(body["response_format"], ensure_ascii=False)}],
            ["Request ID", "Prompt", "Response Format"])
        probes._atomic_json(os.path.join(run_dir, ".gan_runtime", "design.json"),
                            {"cost": {"per_question_token_budget": 65536}})
        run_id = "gan_" + scope
        output = os.path.join(run_dir, "outputs", run_id)
        os.makedirs(output, exist_ok=True)
        entry = model_entries()[STAGE_LABELS[stage]]
        rc, log = probes.tx.run_harness_and_report(runner.python, run_dir, "imo_generation", run_id,
            "", 1, entry["model"], probes._broker_env(outer), runner.timeout,
            questions_path=question_path, scope_id=scope, log_path=runner.log_path,
            reasoning_effort=entry.get("reasoning_effort"))
        if rc != 0:
            raise RuntimeError("trial helper harness failed")
        with open(os.path.join(output, "predictions.csv"), encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        if len(rows) != 1 or rows[0].get("Request ID") != scope or not rows[0].get("prediction", "").strip():
            raise RuntimeError("trial helper returned no unique prediction")
        response = {"ok": True, "text": rows[0]["prediction"], "usage": _usage(output),
                "elapsed_s": round(time.monotonic() - start, 3), "scope": scope}
        reclaimable = True
        return response
    except Exception as exc:
        detail = probes._archive_attempt(runner, scope, output_path=output, rc=rc, output=log,
                                          failure_code="trial_helper_failure", exc=exc)
        reclaimable = True
        raise ReplayRequestError({"ok": False, "phase": "trial_broker", "exception_class": type(exc).__name__,
            "elapsed_s": round(time.monotonic() - start, 3), "usage": _usage(output), "diagnostic": detail}) from exc
    finally:
        if reclaimable:
            probes._cleanup_attempt(runner, scope)


class BrokerInvoker:
    def __init__(self, loop, destination, *, challenge_id, outer, genid):
        self.loop, self.destination = loop, Path(destination)
        self.challenge_id, self.outer, self.genid = challenge_id, outer, genid
        self.used = {"train": 0, "eval": 0}

    def __call__(self, label, body):
        stage, slot, _ = label.split("-")
        expected = model_entries()[STAGE_LABELS[stage]]["model"].removeprefix("openai/")
        if body["model"] != expected or body["max_tokens"] != 32768:
            raise ValueError("trial_request_model_or_output_changed")
        reserve = len(json.dumps(body, ensure_ascii=False).encode()) + 2048 + 32768
        if self.used[slot] + reserve > TOKEN_BUDGET:
            raise ReplayRequestError({"ok": False, "phase": "budget", "reason": "slot_token_budget_exhausted"})
        request_hash = digest({"protocol": PROTOCOL, "challenge_id": self.challenge_id, "body": body})
        request = self.destination / (label + "-request.json")
        result = self.destination / (label + "-response.json")
        failure = self.destination / (label + "-failure.json")
        call_id = int(digest({"request": request_hash, "label": label})[:9], 16)
        scope = f"igen{stage}_outer{self.outer}_gen{self.genid}_call{call_id}"
        if result.exists() or failure.exists():
            saved = _read(result if result.exists() else failure)
            if saved["request_sha256"] != request_hash:
                raise ValueError("trial_cache_input_changed")
            response = saved["response"]
        elif request.exists():
            if _read(request)["request_sha256"] != request_hash:
                raise ValueError("trial_interrupted_input_changed")
            response = {"ok": False, "phase": "interrupted_attempt", "scope": scope}
            probes._atomic_json(str(failure), {"request_sha256": request_hash, "response": response})
        else:
            probes._atomic_json(str(request), {"request_sha256": request_hash, "scope": scope, "body": body})
            try:
                response = _once(self.loop.task_runner, stage=stage, body=body, scope=scope,
                                 outer=self.outer, writer=self.loop.ledger_writer)
            except ReplayRequestError as exc:
                response = exc.diagnostic
            probes._atomic_json(str(result if response["ok"] else failure),
                                {"request_sha256": request_hash, "response": response})
        tokens = (response.get("usage") or {}).get("total_tokens")
        self.used[slot] += tokens if type(tokens) is int and tokens > 0 else reserve
        if not response["ok"]:
            raise ReplayRequestError(response)
        return response["text"]


def _fallback(loop, row, source, data):
    from domains.imo import question_source as qs
    subset = str(loop.eval_subset or "").strip()
    train_subset = str(loop.task_runner.subset or "").strip()
    if not subset or not train_subset or subset == train_subset:
        raise ValueError("static_val_fallback_requires_explicit_heldout_subset")
    records = qs._static_records(loop.task_runner.repo_root, subset)
    train = qs._static_records(loop.task_runner.repo_root, train_subset)
    train_fingerprints = {qs.problem_fingerprint(record["Problem"]) for record in train}
    if not records or any(qs.problem_fingerprint(record["Problem"]) in train_fingerprints for record in records):
        raise ValueError("static_val_fallback_pool_empty_or_overlaps_train")
    seed = _read(os.path.join(loop.output_dir, "ckpt", "sample_seed.json"))
    fixed_ids = set(seed.get("eval_anchor_ids") or [])
    if (seed.get("eval_subset") != subset or not fixed_ids
            or not fixed_ids <= {record["Problem ID"] for record in records}):
        raise ValueError("static_val_fallback_fixed_split_mismatch")
    forbidden = {qs.problem_fingerprint(source["problem"])}
    used = set()
    for existing in data["challenges"].values():
        for slot in (existing.get("generation_result") or {}).get("trial", {}).get("slots", []):
            if slot.get("fallback_used") and slot.get("slot") == "eval":
                used.add(slot["fallback"]["qid"])
    records = [r for r in records if qs.problem_fingerprint(r["Problem"]) not in forbidden]
    # A fallback is explicitly nonindependent evidence. It may overlap fixed val
    # and reuse a prior fallback after the held-out pool has been used up.
    records.sort(key=lambda r: (r["Problem ID"] in used,
        digest({"challenge": row["challenge_id"], "qid": r["Problem ID"]}), r["Problem ID"]))
    if not records:
        raise ValueError("no_distinct_static_val_fallback")
    chosen = records[0]
    return {"qid": chosen["Problem ID"], "origin": "existing_static_val", "problem": chosen["Problem"],
            "reference_solution": chosen["Solution"], "grading_guidelines": chosen["Grading guidelines"],
            "subset": subset, "fixed_val_overlap": chosen["Problem ID"] in fixed_ids,
            "reused_fallback": chosen["Problem ID"] in used,
            "independent_transfer_evidence": False, "generation_credit_eligible": False}


def _result(trial, anchor, request_id):
    from domains.imo.question_source import problem_fingerprint
    candidates, attempts = {}, []
    allocated = 0
    for slot in trial["slots"]:
        allocated += len(slot["quality_failures"]) + 1
        for revision, rejected in enumerate(slot["quality_failures"]):
            attempts.append({"attempt_id": f"{request_id}/{PROTOCOL}/{slot['slot']}/{revision}",
                "slot": slot["slot"], "candidate": rejected["candidate"], "status": "rejected",
                "verification": {"protocol": PROTOCOL, "status": "question_rejected"},
                "reason": rejected["review"]["reasons"]})
        if slot["status"] not in {"admitted", "fallback_ready"}:
            continue
        candidate = copy.deepcopy(slot["candidate"])
        fallback = slot["fallback_used"]
        verification = {"protocol": PROTOCOL, "status": slot["status"],
            "candidate_sha256": candidate_hash(candidate), "math_review": slot["math_review"],
            "effect_review": slot["effect_review"], "fallback": slot.get("fallback"),
            "generation_credit_eligible": not fallback, "independent_transfer_evidence": not fallback,
            "review_policy": REVIEW_POLICY, "proof_certified": False}
        candidate["verification"] = verification
        candidates[slot["slot"]] = candidate
        attempts.append({"attempt_id": f"{request_id}/{PROTOCOL}/{slot['slot']}/final",
            "slot": slot["slot"], "candidate": candidate, "verification": verification,
            "status": slot["status"]})
    if len(candidates) == 2 and problem_fingerprint(candidates["train"]["problem"]) == problem_fingerprint(candidates["eval"]["problem"]):
        candidates["eval"]["verification"].update(independent_transfer_evidence=False,
            transfer_exclusion="identical_train_eval_statement")
    pair = {"source_qid": anchor["source_qid"], "anchor_id": anchor["anchor_id"], **candidates} if len(candidates) == 2 else None
    return {"status": "materialized" if pair else "rejected", "anchor": anchor, "candidates": candidates,
            "pair_draft": pair, "attempts": attempts, "allocated_slots": max(allocated, len(attempts), 2),
            "request_id": request_id, "verification_protocol": PROTOCOL, "trial": trial,
            "reason": "" if pair else "trial_support_incomplete", "proof_certified": False,
            "generation_reward_eligible": all(slot["status"] == "admitted" or
                (slot["fallback_used"] and len(slot["quality_failures"]) == 2) for slot in trial["slots"])}


def materialize_node(loop, node, challenge_ids, outer):
    from gan.design.store import DesignStore
    from gan.framework import models
    from domains.imo import question_source as qs
    data = ledger.load(loop.output_dir)
    rows = [data["challenges"][cid] for cid in challenge_ids]
    cases = {case["diagnostic"]["challenge_id"]: case
             for case in loop.task_runner.author_challenge_cases(node, rows)}
    for row in rows:
        if row.get("generation_result"):
            continue
        if str(loop._frozen_role_version("evaluator")) != str(row["producer_evaluator_version"]):
            raise ledger.ChallengeError("trial author requires the frozen producer evaluator version")
        source = cases[row["challenge_id"]]
        folder = os.path.join(paths.challenge_generations_dir(loop.output_dir), "sol_v6", digest(row["challenge_id"]))
        probes._private_directory(folder)
        record = lambda label, value: probes._atomic_json(os.path.join(folder, label + ".json"), value)
        frozen = {"protocol": PROTOCOL, "source": source, "anchor": row["anchor"],
                  "producer_version": row["producer_evaluator_version"],
                  "author_prefix": DesignStore(paths.design_root(loop.output_dir)).load("evaluator").get("prompt", ""),
                  "val_fallback": _fallback(loop, row, source, data)}
        source_path = os.path.join(folder, "input.json")
        if os.path.isfile(source_path):
            saved = _read(source_path)
            if any(saved[key] != frozen[key] for key in ("protocol", "source", "anchor", "producer_version", "author_prefix")):
                raise ValueError("trial_frozen_source_changed")
            frozen = saved
        else:
            record("input", frozen)
        invoke = BrokerInvoker(loop, folder, challenge_id=row["challenge_id"], outer=outer, genid=node.genid)
        trial = run_trial(row["anchor"], source, [], invoke, record,
                          val_fallback=frozen["val_fallback"], prefix=frozen["author_prefix"])
        record("trial", trial)
        result = _result(trial, row["anchor"], row["challenge_id"])
        for attempt in result["attempts"]:
            qs.register_generation_attempt(row["challenge_id"], attempt, output_dir=loop.output_dir, writer=loop.ledger_writer)
        row["generation_result"] = result
        if result["pair_draft"]:
            manifest = {"generation_protocol": PROTOCOL, "review_policy": REVIEW_POLICY,
                "author_model": models.resolve_entry("gan.evaluator"), "solver_model": SOLVER,
                "reviewer_model": "gpt-6-luna", "evaluator_version": row["producer_evaluator_version"],
                "producer_node": str(node.genid), "proof_certified": False,
                "input_sha256": digest(frozen), "slot_token_usage_or_reserve": invoke.used}
            pair = qs.register_generated_pair(result["pair_draft"], output_dir=loop.output_dir,
                                              manifest=manifest, writer=loop.ledger_writer)
            ledger.attach_instances(data, challenge_id=row["challenge_id"], instances=pair)
        else:
            row["status"] = "generation_rejected"
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        loop.log_event({"type": "imo_generation_materialized" if result["pair_draft"] else "imo_generation_rejected",
                       "genid": str(node.genid), "challenge_id": row["challenge_id"],
                       "protocol": PROTOCOL, "review_policy": REVIEW_POLICY, "attempts": len(result["attempts"])})
    active = [row for row in rows if row.get("instances")]
    qids = [row["instances"][slot] for row in active for slot in ("train_qid", "eval_qid")]
    if qids and any(not row.get("parent_probe_run") for row in active):
        evidence = probes.run_probes(loop.task_runner, node, qids, outer=outer,
                                     consumer_genid=node.genid, slot="parent", writer=loop.ledger_writer)
        for row in active:
            row["parent_probe_run"] = {slot: evidence.get(row["instances"][slot + "_qid"], {}) for slot in ("train", "eval")}
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        loop.log_event({"type": "imo_generation_parent_probes", "genid": str(node.genid),
                        "requested": len(qids), "completed": len(evidence), "protocol": PROTOCOL})
