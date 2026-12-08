"""IMO anchored generation orchestration; no episode-specific assumptions."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os

from gan.framework import challenge_ledger as ledger, paths
from gan.framework.ledger import guard_writer
from gan.framework.imo_author_contract import AUDIT_PROTOCOL, AUTHOR_PROTOCOL


def enabled(loop):
    return bool(getattr(loop, "challenge_enabled", False)
                and getattr(loop, "challenge_domain", "") == "imo_proof"
                and getattr(loop, "challenge_mode", "qid_replay") == "anchored_generation")


def _write(path, value, writer):
    guard_writer(writer, "IMO generated challenge evidence")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as stream:
            existing = json.load(stream)
        if existing != value:
            raise ledger.ChallengeError("generated evidence is immutable")
        return
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
    os.replace(temporary, path)


def partition_report(report, sample_info):
    """Retain every qid's evidence while keeping the selection score static."""
    result = copy.deepcopy(report)
    points = result.get("question_points") or {}
    static = list(sample_info.get("static_ids") or [])
    generated = list(sample_info.get("generated_ids") or [])
    def section(qids):
        scored = {q: points[q] for q in qids if q in points}
        return {"question_ids": qids, "requested_total": len(qids), "total": len(scored),
                "points_percentage": sum(scored.values()) / (7 * len(qids)) if scored else None,
                "coverage": len(scored) / len(qids) if qids else None}
    result["benchmark_static"] = section(static)
    result["generated_train"] = section(generated)
    if sample_info.get("fallback_ids"):
        result["static_fallback"] = section(sample_info["fallback_ids"])
    result["total_coverage"] = result.get("coverage")
    result["total_requested"] = result.get("requested_total")
    result["total_scored"] = result.get("total")
    for key in ("points_percentage", "coverage", "requested_total", "total"):
        result[key] = result["benchmark_static"][key]
    result["static_ids"], result["generated_ids"] = static, generated
    return result


def parent_probe_ready(row):
    """A pair is dispatchable only when both frozen-parent baselines exist."""
    pair, baseline = row.get("instances") or {}, row.get("parent_probe_run") or {}
    for slot in ("train", "eval"):
        value = baseline.get(slot) or {}
        points = value.get("points")
        if (not pair.get(slot + "_qid") or not isinstance(value.get("proof"), str)
                or not value["proof"].strip() or isinstance(points, bool)
                or not isinstance(points, (int, float)) or not math.isfinite(points)
                or not 0 <= points <= 7):
            return False
    return True


def ready_parent_challenges(data, *, parent_node, child_node=None):
    """The same readiness predicate feeds dispatch and consumption."""
    return [row for row in data.get("challenges", {}).values()
            if str(row.get("producer_node")) == str(parent_node)
            and row.get("mode") == "anchored_generation"
            and parent_probe_ready(row)
            and (row.get("status") in (ledger.STATUS_MATERIALIZED, ledger.STATUS_RESERVED)
                 or (child_node is not None and row.get("status") == ledger.STATUS_CONSUMED
                     and str(row.get("consumed_child_node")) == str(child_node)))]


def consume_anchored_challenge(data, *, parent_node, child_node, actual_sample_info,
                               planner_version=None):
    """One reservation and consumption for an actually executed ready pair."""
    rows = ready_parent_challenges(data, parent_node=parent_node, child_node=child_node)
    sampled = [str(q) for q in actual_sample_info.get("sampled_ids", [])]
    challenges = [str(q) for q in actual_sample_info.get("challenge_ids", [])]
    wanted = []
    for row in rows:
        pair = row.get("instances") or {}
        qids = [str(row["qid"]), str(pair.get("train_qid") or "")]
        if len(set(qids)) != 2 or any(not q for q in qids):
            raise ledger.ChallengeError("anchored challenge has no distinct source/train pair")
        if any(sampled.count(q) != 1 or challenges.count(q) != 1 for q in qids):
            raise ledger.ChallengeError("source/train must each be executed exactly once")
        wanted.append(row["challenge_id"])
    consumed = ledger.consume_for_child(data, parent_node=parent_node, child_node=child_node,
        planner_version=planner_version, challenge_ids=wanted)
    return [row["challenge_id"] for row in consumed]


def _completion(loop, *, outer, genid):
    def complete(*, stage, prompt, response_format):
        from gan.framework.imo_probe_runner import fixed_complete
        # Stable bounded address avoids resume-order dependent call numbers.
        call_index = int(hashlib.sha256((stage + prompt + json.dumps(response_format,
            sort_keys=True)).encode()).hexdigest()[:9], 16)
        return fixed_complete(loop.task_runner, stage=stage, prompt=prompt,
            response_format=response_format, outer=outer, genid=genid,
            call_index=call_index, writer=loop.ledger_writer)
    return complete


def _author(loop, outer):
    if getattr(loop, "_generation_author", None) is None:
        if loop.evaluator_factory is not None:
            loop._generation_author = loop.evaluator_factory(
                outer, loop._attempt, initial_seat="author")
        else:
            loop._generation_author = loop.evaluator
    return loop._generation_author


def close_author(loop):
    author = getattr(loop, "_generation_author", None)
    if author is not None and author is not getattr(loop, "evaluator", None):
        author.close()
    loop._generation_author = None


def _reserved_fingerprints(loop):
    from gan.framework import task_execution
    from domains.imo.question_source import problem_fingerprint
    cached = getattr(loop, "_generation_reserved_fingerprints", None)
    if cached is None:
        cached = set()
        subsets = {loop.task_runner.subset}
        if getattr(loop, "eval_subset", None):
            subsets.add(loop.eval_subset)
        for subset in subsets:
            frame, _, _ = task_execution.load_dataset_frame(loop.task_runner.repo_root, "imo_proof", subset)
            cached.update(problem_fingerprint(value) for value in frame["Problem"])
        loop._generation_reserved_fingerprints = cached
    return cached


def materialize_node(loop, node, challenge_ids, outer):
    """Author and freeze before the next planner sees any generated problem."""
    from gan.framework.imo_trial_support import enabled as trial_enabled
    if trial_enabled(getattr(loop, "cfg", None) or {}):
        from gan.framework.imo_sol_generation import materialize_node as trial_materialize
        return trial_materialize(loop, node, challenge_ids, outer)
    from domains.imo.challenge_space import materialize_pair
    from domains.imo.question_source import (register_generated_pair, register_generation_attempt,
                                             problem_fingerprint, QuestionSourceError)
    from gan.framework.imo_probe_runner import run_probes
    data = ledger.load(loop.output_dir)
    rows = [data["challenges"][cid] for cid in challenge_ids]
    cases = {c["diagnostic"]["challenge_id"]: c
             for c in loop.task_runner.author_challenge_cases(node, rows)}
    for row in rows:
        if not row.get("anchor"):
            raise ledger.ChallengeError("anchored generation requires an anchor")
        if row.get("generation_result"):
            continue
        case = cases.get(row["challenge_id"])
        if case is None:
            raise ledger.ChallengeError("source case has no archived proof")
        author = _author(loop, outer)
        revision = 0
        def author_call(*, anchor, source_case, request_id, feedback=None):
            nonlocal revision
            cache = os.path.join(paths.challenge_generations_dir(loop.output_dir),
                                 request_id + f"-{AUDIT_PROTOCOL}-{AUTHOR_PROTOCOL}-author-{revision}.json")
            revision += 1
            from gan.framework import models
            request_hash = hashlib.sha256(json.dumps({
                "anchor": anchor, "source_case": source_case, "request_id": request_id,
                "feedback": feedback, "author_protocol": AUTHOR_PROTOCOL,
                "producer_version": row["producer_evaluator_version"],
                "model": models.resolve_entry("gan.evaluator")}, ensure_ascii=False,
                sort_keys=True).encode()).hexdigest()
            if os.path.isfile(cache):
                with open(cache, encoding="utf-8") as stream:
                    saved = json.load(stream)
                if saved.get("protocol") != AUDIT_PROTOCOL or saved.get("request_sha256") != request_hash:
                    raise ledger.ChallengeError("author cache input or protocol changed")
                return saved["response"]
            if str(loop._frozen_role_version("evaluator")) != str(row["producer_evaluator_version"]):
                raise ledger.ChallengeError("pending author requires its frozen producer evaluator version")
            author_request_id = request_id + f"-{AUDIT_PROTOCOL}-{AUTHOR_PROTOCOL}-r{revision - 1}"
            session_id = hashlib.sha256(author_request_id.encode()).hexdigest()[:20]
            keys, clamps = loop._effective_cost_keys("evaluator", {"author_token_budget": 32768})
            author.session_token_budget = keys.get("author_token_budget")
            author.session_cm_mode = keys.get("cm_mode")
            loop._seat_cm_install(author, "evaluator", keys, seat="author", outer=outer,
                                  genid=session_id, traj_genids=[])
            loop._emit_cost_keys_applied("evaluator", "author", session_id, keys, clamps)
            try:
                response = author.author_challenge(anchor, source_case, broker=loop.broker,
                    request_id=author_request_id, feedback=feedback)
            finally:
                summary = loop._seat_cm_summary(author, role="evaluator", seat="author", keys=keys, outer=outer)
                loop._record_session_cost("evaluator", "author", outer, session_id, cm_summary=summary)
                loop._seat_cm_clear(author)
            _write(cache, {"protocol": AUDIT_PROTOCOL, "request_sha256": request_hash,
                           "response": response}, loop.ledger_writer)
            return response
        result = materialize_pair(row["anchor"], case, author=author_call,
            complete=_completion(loop, outer=outer, genid=node.genid), request_id=row["challenge_id"])
        for attempt in result["attempts"]:
            register_generation_attempt(row["challenge_id"], attempt,
                output_dir=loop.output_dir, writer=loop.ledger_writer)
        row["generation_result"] = result
        if result["status"] == "materialized":
            try:
                reserved = _reserved_fingerprints(loop)
                if any(problem_fingerprint(result["pair_draft"][slot]["problem"]) in reserved
                       for slot in ("train", "eval")):
                    raise QuestionSourceError("reserved_benchmark_statement")
                from gan.framework import models
                manifest = {"evaluator_version": row["producer_evaluator_version"],
                    "producer_node": str(node.genid),
                    "author_model": models.resolve_entry("gan.evaluator"),
                    "verifier_model": models.resolve_entry("domains.imo_problem_verification"),
                    "probe_judge_model": models.resolve_entry("domains.imo_probe_adjudication"),
                    "verification_protocol": AUDIT_PROTOCOL,
                    "author_protocol": AUTHOR_PROTOCOL,
                    "probe_protocol": "imo_generated_probe_v1",
                    "source_input_sha256": hashlib.sha256(json.dumps(
                        {"anchor": row["anchor"], "case": case}, ensure_ascii=False,
                        sort_keys=True).encode()).hexdigest()}
                pair = register_generated_pair(result["pair_draft"], output_dir=loop.output_dir,
                    manifest=manifest, writer=loop.ledger_writer)
                ledger.attach_instances(data, challenge_id=row["challenge_id"], instances=pair)
            except QuestionSourceError as exc:
                if str(exc) not in {"duplicate_registered_statement", "reserved_benchmark_statement"}:
                    raise
                result.update(status="rejected", candidates={}, pair_draft=None, reason=str(exc))
        if result["status"] != "materialized":
            row["status"] = "generation_rejected"
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        loop.log_event({"type": "imo_generation_materialized" if result["status"] == "materialized"
                        else "imo_generation_rejected", "genid": str(node.genid),
                        "challenge_id": row["challenge_id"], "attempts": len(result["attempts"])})
    active = [r for r in rows if r.get("instances")]
    qids = [r["instances"][slot] for r in active for slot in ("train_qid", "eval_qid")]
    if qids and any(not r.get("parent_probe_run") for r in active):
        evidence = run_probes(loop.task_runner, node, qids, outer=outer,
                             consumer_genid=node.genid, slot="parent", writer=loop.ledger_writer)
        for row in active:
            row["parent_probe_run"] = {slot: evidence.get(row["instances"][slot + "_qid"], {})
                                       for slot in ("train", "eval")}
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        loop.log_event({"type": "imo_generation_parent_probes", "genid": str(node.genid),
                        "requested": len(qids), "completed": len(evidence)})


def recover_pending(loop, outer, node_ids):
    """Retry bounded pending work in the active outer; preserve producer identity."""
    data = ledger.load(loop.output_dir)
    wanted = {str(value) for value in node_ids}
    producers = {}
    consumers = set()
    for row in data["challenges"].values():
        if row.get("mode") != "anchored_generation":
            continue
        producer = str(row.get("producer_node"))
        if (producer in wanted and row.get("status") != "generation_rejected"
                and (not row.get("generation_result") or not parent_probe_ready(row))):
            producers.setdefault(producer, []).append(row["challenge_id"])
        child = str(row.get("consumed_child_node"))
        if child in wanted and (not row.get("adjudication") or not row.get("probe_adjudications")):
            consumers.add(child)
    for producer, ids in producers.items():
        node = loop.task_tree.get(producer)
        if node is None:
            continue
        try:
            materialize_node(loop, node, ids, outer)
        except Exception as exc:
            from gan.framework.imo_probe_runner import ProbeInfrastructureError
            if isinstance(exc, ProbeInfrastructureError):
                raise
            loop.log_event({"type": "imo_generation_pending", "genid": producer,
                            "reason": type(exc).__name__ + ":" + str(exc)[:300]})
    for child_id in consumers:
        child = loop.task_tree.get(child_id)
        parent = loop.task_tree.get(child.parent_genid) if child is not None else None
        if parent is not None:
            loop._settle_parent_challenges(parent, child, settlement_outer=outer)


def public_parent_challenges(loop, parent):
    data = ledger.load(loop.output_dir)
    fields = ("challenge_id", "qid", "defect_type", "claim", "evidence_ref", "repair_criterion")
    return [{**{key: row.get(key) for key in fields}, "anchor": row["anchor"],
             "train_qid": row["instances"]["train_qid"]}
            for row in ready_parent_challenges(data, parent_node=parent.genid)]


def public_cases(loop, cases):
    from domains.imo.question_source import resolve_questions
    data = ledger.load(loop.output_dir)
    for case in cases:
        row = data["challenges"][case["diagnostic"]["challenge_id"]]
        pair = row.get("instances") or {}
        if not pair:
            continue
        record = resolve_questions([pair["train_qid"]], dataset_root=loop.task_runner.repo_root,
            subset=loop.task_runner.subset, output_dir=loop.output_dir)[0]
        case["anchor"] = row["anchor"]
        case["train_probe"] = {"qid": record["Problem ID"], "problem": record["Problem"],
            "proof": ((row.get("parent_probe_run") or {}).get("train") or {}).get("proof", "")}
    return cases


def settle_probes(loop, parent, child, outer):
    from domains.imo.probe_adjudication import adjudicate_probe
    from gan.framework import models
    from domains.imo.question_source import resolve_questions
    from gan.framework.imo_probe_runner import run_probes
    data = ledger.load(loop.output_dir)
    rows = [r for r in data["challenges"].values() if r.get("mode") == "anchored_generation"
            and str(r.get("consumed_child_node")) == str(child.genid)]
    pending = [r for r in rows if not r.get("probe_adjudications")]
    if not pending:
        return
    hidden = run_probes(loop.task_runner, child, [r["instances"]["eval_qid"] for r in pending],
        outer=outer, consumer_genid=child.genid, slot="hidden", writer=loop.ledger_writer)
    proofs = _proofs(loop.output_dir, child.genid)
    points = loop._read_per_question(child.genid)
    for row in pending:
        verdicts = {}
        for slot in ("train", "eval"):
            qid = row["instances"][slot + "_qid"]
            record = resolve_questions([qid], dataset_root=loop.task_runner.repo_root,
                subset=loop.task_runner.subset, output_dir=loop.output_dir)[0]
            question = {"qid": qid, "problem": record["Problem"],
                "reference_solution": record["Solution"], "grading_guidelines": record["Grading guidelines"]}
            baseline = (row.get("parent_probe_run") or {}).get(slot) or {}
            answer = ({"proof": proofs.get(qid, ""), "points": points.get(qid)}
                      if slot == "train" else hidden.get(qid, {}))
            verdicts[slot] = adjudicate_probe(row["anchor"], question, baseline.get("proof", ""),
                answer.get("proof", ""), child.meta.get("task_change") or {},
                parent_grade=baseline.get("points"), child_grade=answer.get("points"),
                complete=_completion(loop, outer=outer, genid=child.genid),
                model=models.resolve("domains.imo_probe_adjudication"))
        row["probe_adjudications"] = verdicts
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        loop.log_event({"type": "imo_generation_probe_settled", "genid": str(child.genid),
            "challenge_id": row["challenge_id"],
            "train_state": verdicts["train"]["state"], "eval_state": verdicts["eval"]["state"]})
    child.meta["generated_challenge_results"] = [{"challenge_id": r["challenge_id"],
        "train_state": r["probe_adjudications"]["train"]["state"],
        "eval_state": r["probe_adjudications"]["eval"]["state"]} for r in rows]


def _proofs(output_dir, genid):
    import csv
    with open(os.path.join(paths.runs_dir(output_dir, genid), "predictions.csv"),
              encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    result = {str(r["Problem ID"]): str(r.get("prediction") or "") for r in rows}
    if len(result) != len(rows):
        raise ledger.ChallengeError("duplicate archived generated proof id")
    return result


def metrics(loop, *, evaluator_version=None, child_ids=None, fixed_val_not_worse=False):
    from domains.imo.probe_adjudication import generation_metrics, transfer_metrics
    rows = list(ledger.load(loop.output_dir)["challenges"].values())
    selected = [r for r in rows if r.get("mode") == "anchored_generation"
                and (evaluator_version is None or str(r.get("producer_evaluator_version")) == str(evaluator_version))]
    generation_rows = []
    for row in selected:
        source = row.get("adjudication") or {}
        result = copy.deepcopy(row.get("generation_result") or {})
        if not result:
            continue
        result["source_supported"] = source.get("parent_present")
        result["parent_probes"] = {slot: {"parent_present": verdict.get("parent_present")}
            for slot, verdict in (row.get("probe_adjudications") or {}).items()}
        generation_rows.append(result)
    transfer_rows = [r for r in rows if r.get("mode") == "anchored_generation"
                     and (child_ids is None or str(r.get("consumed_child_node")) in {str(v) for v in child_ids})]
    generation = generation_metrics(generation_rows)
    generation["producer_challenges"] = len(selected)
    generation["materialization_pending"] = sum(not row.get("generation_result") for row in selected)
    generation["unconsumed_materialized"] = sum(bool(row.get("instances"))
        and row.get("status") != ledger.STATUS_CONSUMED for row in selected)
    return {"generation": generation,
            "transfer": transfer_metrics(transfer_rows, fixed_val_not_worse=fixed_val_not_worse)}
