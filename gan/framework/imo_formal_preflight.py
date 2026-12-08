"""Explicit real-broker acceptance run, isolated from the formal evolution run."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from gan.framework import challenge_ledger as ledger, code_repo, imo_generation, paths
from gan.framework import imo_probe_runner as probes
from gan.framework.imo_sol_generation import BrokerInvoker, _fallback, _result
from gan.framework.imo_sol_trial import PROTOCOL, SlotCalls, author_request, parse_statement, run_trial
from gan.framework.imo_trial_support import enabled

PREFLIGHT_PROTOCOL = "imo_sol_linux_acceptance_v1"


def require(condition, message):
    if not condition:
        raise RuntimeError("formal_preflight: " + message)


def run(loop, only_outer):
    """Use actual worker identities, permissions, model routes and grader.

    Two elementary fixed statements deliberately guarantee that the successful
    registration/probe path is attempted. They are transport fixtures, never
    counted as evaluator generation yield or as mathematical accuracy samples.
    """
    require(os.name == "posix" and os.geteuid() != 0, "must run as the ordinary outer-worker user")
    require(only_outer == 1 and enabled(loop.cfg), "explicit trial preflight required")
    root = Path(loop.output_dir)
    result_path = root / "linux_acceptance.json"
    probes._atomic_json(str(result_path), {"protocol": PREFLIGHT_PROTOCOL, "status": "running",
                                          "proof_accuracy_certified": False})
    try:
        _exercise(loop)
    except Exception as exc:
        probes._atomic_json(str(result_path), {"protocol": PREFLIGHT_PROTOCOL, "status": "failed",
            "exception_class": type(exc).__name__, "reason": str(exc)[:600], "proof_accuracy_certified": False})
        raise
    probes._atomic_json(str(result_path), {"protocol": PREFLIGHT_PROTOCOL, "status": "passed",
        "trial_protocol": PROTOCOL, "checks": ["nonroot_readonly_runtime", "glm_author_broker_call", "sol_luna_broker_calls",
            "registered_pair", "parent_probes", "child_source_train_sample", "actual_consumption",
            "source_adjudication", "hidden_probe_adjudication", "fixed_val_frozen", "no_hidden_training"],
        "proof_accuracy_certified": False, "scope": "infrastructure_acceptance_not_generation_quality"})
    loop.log_event({"type": "imo_linux_acceptance_passed", "protocol": PREFLIGHT_PROTOCOL})
    return loop.task_tree


def _exercise(loop):
    from domains.imo import question_source as qs
    from gan.design import initial_config
    from gan.design.store import DesignStore

    seed = json.loads((Path(loop.output_dir) / "ckpt/sample_seed.json").read_text(encoding="utf-8"))
    require(seed.get("eval_subset") == "_filtered_100_val", "wrong held-out subset")
    require(len(seed.get("eval_anchor_ids", [])) == 20, "fixed val must contain twenty questions")
    require(loop.eval_runner is not loop.task_runner and
            set(loop.eval_runner.fixed_question_ids) == set(seed["eval_anchor_ids"]), "fixed eval runner missing")
    loop._capture_outer_versions(1)
    runner = loop.task_runner
    saved = runner.num_samples, runner.anchor_ids, runner.fixed_question_ids
    commit = code_repo.current_commit(runner.task_repo or runner.code_root)
    config = initial_config("task")
    train_records = qs._static_records(runner.repo_root, runner.subset)
    source_record = next(row for row in train_records if row["Problem ID"] == "PB-Basic-001")
    source_qid = source_record["Problem ID"]
    try:
        # A real ordinary task run provides the source proof/report used by the
        # unchanged source adjudicator, rather than fabricating a parent answer.
        runner.num_samples, runner.anchor_ids, runner.fixed_question_ids = 1, [], [source_qid]
        parent = runner(plan={"config": copy.deepcopy(config)}, genid=0, base=commit)
        require(parent.meta.get("harness_rc") == 0 and parent.value.score is not None, "source Task/grader did not finish")
        parent.meta.update(config_dict=copy.deepcopy(config), outer_id=1)
        loop.task_tree.add_node(parent)
        data = ledger.load(loop.output_dir)
        anchor = {"concepts": ["integer functional equations"],
            "failure_mechanism": "a necessity argument omits verification that all claimed functions satisfy the equation",
            "trigger_structure": "an integer functional equation requiring a find-all classification",
            "proof_obligation": "justify the classification over all integers and verify every resulting function"}
        ids = ledger.lock(data, outer=1, parent_node=parent.genid,
            evaluator_version=loop._frozen_role_version("evaluator"), allowed_qids=[source_qid], max_k=1,
            challenges=[{"qid": source_qid, "defect_type": "missing_case",
                "claim": "The classification may omit the sufficiency check; this is a fallible acceptance-test diagnostic.",
                "evidence_ref": "proof:1", "repair_criterion": anchor["proof_obligation"], "anchor": anchor}])
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        row = data["challenges"][ids[0]]
        source = runner.author_challenge_cases(parent, [row])[0]
        # Exercise the actual GLM author capability as well. Its output is
        # archived but does not choose the fixed transport fixtures below.
        author_folder = Path(paths.challenge_generations_dir(loop.output_dir)) / "acceptance_author"
        probes._private_directory(str(author_folder))
        author_record = lambda label, value: probes._atomic_json(str(author_folder / (label + ".json")), value)
        author_invoke = BrokerInvoker(loop, author_folder, challenge_id=ids[0] + "-route", outer=1, genid=parent.genid)
        author_calls = SlotCalls("train", author_invoke, author_record)
        prefix = DesignStore(paths.design_root(loop.output_dir)).load("evaluator").get("prompt", "")
        prefix += "\nFor this infrastructure acceptance request, keep the problem elementary and about integer additivity."
        author_calls.call("author", author_request("train", row["anchor"], source, prefix), parse_statement)
        originals = []
        for slot, constant in (("train", 2), ("eval", -3)):
            originals.append({"slot": slot, "problem":
                "Determine all functions f: Z -> Z such that f(x+y)=f(x)+f(y) for every integer x,y, "
                f"and f(1)={constant}.", "reference_solution": "Not used: SOL must solve the statement independently.",
                "grading_guidelines": "Not used: SOL supplies the scoring key independently.",
                "anchor_witness": "Necessity for positive/negative integers and sufficiency of the resulting function.",
                "p_target_failure": 0.5})
        folder = Path(paths.challenge_generations_dir(loop.output_dir)) / "acceptance_support"
        probes._private_directory(str(folder))
        record = lambda label, value: probes._atomic_json(str(folder / (label + ".json")), value)
        record("source", {"anchor": row["anchor"], "source": source, "fixtures": originals})
        invoke = BrokerInvoker(loop, folder, challenge_id=ids[0], outer=1, genid=parent.genid)
        trial = run_trial(row["anchor"], source, originals, invoke, record,
                          val_fallback=_fallback(loop, row, source, data))
        require(trial["status"] == "ready" and all(slot["status"] == "admitted" for slot in trial["slots"]),
                "simple pair did not complete support/screen/effect stages")
        result = _result(trial, row["anchor"], ids[0])
        pair = qs.register_generated_pair(result["pair_draft"], output_dir=loop.output_dir,
            manifest={"generation_protocol": PROTOCOL, "kind": "linux_acceptance_fixture"}, writer=loop.ledger_writer)
        row["generation_result"] = result
        ledger.attach_instances(data, challenge_id=ids[0], instances=pair)
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        qids = [pair["train_qid"], pair["eval_qid"]]
        evidence = probes.run_probes(runner, parent, qids, outer=1, consumer_genid=0,
                                     slot="parent", writer=loop.ledger_writer)
        row["parent_probe_run"] = {slot: evidence[pair[slot + "_qid"]] for slot in ("train", "eval")}
        ledger.save(loop.output_dir, data, loop.ledger_writer)
        require(len(imo_generation.public_parent_challenges(loop, parent)) == 1, "ready pair not offered to planner")
        # Exercise the actual main-task sampling and grading path. No self-
        # improvement or synthetic benchmark scores enter the formal run.
        runner.num_samples, runner.anchor_ids, runner.fixed_question_ids = 2, [], []
        child = runner(plan={"config": copy.deepcopy(config)}, parent=parent, genid=1, base=commit,
                       challenge_ids=[source_qid, pair["train_qid"]])
        require(child.meta.get("harness_rc") == 0 and child.value.score is not None, "child Task/grader did not finish")
        child.meta.update(config_dict=copy.deepcopy(config), outer_id=1)
        loop.task_tree.add_node(child)
        require(set(child.meta.get("sampled_ids", [])) == {source_qid, pair["train_qid"]}, "child did not execute source/train")
        require(pair["eval_qid"] not in child.meta["sampled_ids"], "hidden question entered training")
        consumed = loop._consume_parent_challenges(parent, child)
        require(consumed == ids, "ready pair not consumed")
        loop._settle_parent_challenges(parent, child, settlement_outer=1)
        settled = ledger.load(loop.output_dir)["challenges"][ids[0]]
        require(settled.get("status") == ledger.STATUS_CONSUMED, "consumption was not persisted")
        require((settled.get("adjudication") or {}).get("state") not in (None, "UNDECIDABLE"), "source adjudicator incomplete")
        for slot in ("train", "eval"):
            verdict = (settled.get("probe_adjudications") or {}).get(slot) or {}
            require(verdict.get("protocol") == "imo_generated_probe_v1" and
                    verdict.get("state") not in (None, "UNDECIDABLE"), slot + " probe adjudicator incomplete")
    finally:
        runner.num_samples, runner.anchor_ids, runner.fixed_question_ids = saved
