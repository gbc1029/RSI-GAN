"""Read-only frozen-node probe runs and cached fixed-model completions.

These helpers never call the generation runner's patch/commit path. A probe
restores only TASK_SOURCE blobs into its throwaway runtime with Git read calls.
"""
from __future__ import annotations

import copy
import csv
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import traceback

from gan.framework import models, paths, task_execution as tx
from gan.framework.frozen import TASK_SOURCE
from gan.framework.ledger import guard_writer, LedgerAccessError


class ProbeInfrastructureError(RuntimeError):
    """Exhausted local probe preparation; stop before spending another task run."""


def _guard(runner, writer):
    guard_writer(writer, "generated IMO probe artifacts")
    if os.path.normcase(os.path.realpath(writer.run_dir)) != \
            os.path.normcase(os.path.realpath(runner.output_dir)):
        raise LedgerAccessError("probe WriterToken belongs to another run")


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _private_directory(path):
    # Python 3.13 gives Windows mkdir(0700) a restrictive DACL that can exclude
    # the sandbox's effective identity; POSIX keeps the intended private mode.
    os.makedirs(path, mode=0o700 if os.name == "posix" else 0o777, exist_ok=True)


def _atomic_json(path, payload):
    _private_directory(os.path.dirname(path))
    descriptor, temporary = tempfile.mkstemp(prefix=".probe-", dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2,
                      allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _load_cache(path, request_hash, model):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as stream:
        saved = json.load(stream)
    if (saved.get("request_sha256") != request_hash or saved.get("model") != model
            or saved.get("payload_sha256") != _digest(saved.get("payload"))):
        raise ValueError("frozen probe request or cache content changed")
    return saved["payload"]


def _save_cache(path, request_hash, model, payload):
    _atomic_json(path, {"version": 1, "request_sha256": request_hash,
                        "model": model, "payload_sha256": _digest(payload), "payload": payload})


def _write_csv(path, rows, fields):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _runtime(runner, scope, *, domain):
    source_root = runner.code_root or runner.repo_root
    run_dir, _ = tx.prepare_run_dir(source_root, paths.work_dir(runner.output_dir, scope),
                                    "", domain=domain)
    audit = tx.materialize_audit_chain(run_dir)
    if not audit["audit_files"]:
        raise RuntimeError("generated IMO runtime lacks the fixed audit chain")
    runtime_dir = os.path.join(run_dir, ".gan_runtime")
    os.makedirs(os.path.join(runtime_dir, "tools"), exist_ok=True)
    return run_dir


def _cleanup_attempt(runner, scope):
    if not getattr(runner, "prune_generated_workdirs", False):
        return
    from utils.prune import safe_rmtree
    root = os.path.realpath(os.path.join(runner.output_dir, "work"))
    target = os.path.realpath(paths.work_dir(runner.output_dir, scope))
    if os.path.commonpath([root, target]) != root or target == root:
        raise ValueError("generated work cleanup escapes its run")
    safe_rmtree(target, label="generated IMO work cleanup", event_path=paths.events_path(runner.output_dir))


def _archive_attempt(runner, scope, *, output_path, rc, output, failure_code, exc=None):
    """Keep private evidence before pruning; return only content-free facts."""
    root = os.path.join(paths.challenge_generations_dir(runner.output_dir), "diagnostics")
    _private_directory(root)
    # Pending recovery can re-use a scope. Never overwrite earlier evidence.
    archive = tempfile.mkdtemp(prefix=scope + "-", dir=root)
    counts, phases = {}, {}
    failed = 0
    if output_path and os.path.isdir(output_path):
        for directory, directories, filenames in os.walk(output_path, followlinks=False):
            directories[:] = [name for name in directories
                              if not os.path.islink(os.path.join(directory, name))]
            for filename in filenames:
                source = os.path.join(directory, filename)
                if os.path.islink(source) or not os.path.isfile(source):
                    continue
                relative = os.path.relpath(source, output_path)
                target = os.path.join(archive, "outputs", relative)
                _private_directory(os.path.dirname(target))
                shutil.copy2(source, target)
        failures = os.path.join(archive, "outputs", "agent_evals", "eval_failures.jsonl")
        if os.path.isfile(failures):
            with open(failures, encoding="utf-8") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict) or row.get("kind") == "question_failures_summary":
                        continue
                    failed += 1
                    # Never project raw task/provider error strings into events.
                    kind = str(row.get("error_type") or "unknown")
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]{0,79}", kind) is None:
                        kind = "unknown"
                    phase = row.get("phase")
                    if phase not in {"question_timeout", "sandboxed_agent", "result_channel"}:
                        phase = "unknown"
                    counts[kind] = counts.get(kind, 0) + 1
                    phases[phase] = phases.get(phase, 0) + 1
    if output:
        with open(os.path.join(archive, "harness.log"), "w", encoding="utf-8") as stream:
            stream.write(output)
    if exc is not None:
        with open(os.path.join(archive, "exception.txt"), "w", encoding="utf-8") as stream:
            stream.writelines(traceback.format_exception(type(exc), exc, exc.__traceback__))
    summary = {"scope_id": scope, "failure_code": failure_code, "harness_rc": rc,
               "exception_class": type(exc).__name__ if exc is not None else None,
               "question_failures": failed, "error_types": counts, "phases": phases}
    _atomic_json(os.path.join(archive, "failure.json"), summary)
    relative = os.path.relpath(archive, runner.output_dir).replace(os.sep, "/")
    return (f"{failure_code}; question_failures={failed}; error_types={counts}; "
            f"diagnostics={relative}")


def _broker_env(outer):
    env = {key: value for key, value in os.environ.items()
           if key.startswith("GAN_TASK_BROKER_")}
    env["GAN_TASK_BROKER_OUTER"] = str(outer)
    return env


def fixed_complete(runner, *, stage, prompt, response_format, outer, genid,
                   call_index, writer):
    """Run one fixed completion through the privileged harness, once per scope."""
    _guard(runner, writer)
    if stage not in {"audit", "alignment", "probe_adjudication"}:
        raise ValueError("unknown fixed generated-problem stage")
    for value in (outer, genid, call_index):
        if not str(value).isdigit():
            raise ValueError("generated completion scope requires numeric ids")
    judge = stage == "probe_adjudication"
    prefix = "igenjudge" if judge else "igenverify"
    scope = f"{prefix}_outer{outer}_gen{genid}_call{call_index}"
    entry = models.resolve_entry("domains.imo_probe_adjudication" if judge
                                 else "domains.imo_problem_verification")
    request = {"stage": stage, "prompt": prompt, "response_format": response_format,
               "model": entry["model"], "reasoning_effort": entry.get("reasoning_effort"),
               "per_question_token_budget": 65536}
    request_hash = _digest(request)
    cache_path = os.path.join(paths.challenge_generations_dir(runner.output_dir),
                              "completions", scope + ".json")
    cached = _load_cache(cache_path, request_hash, entry["model"])
    if cached is not None:
        return cached
    failure = None
    for attempt in range(2):
        attempt_scope = f"{scope}_r{attempt}"
        output_path, rc, output = None, None, ""
        failure_code = "runtime_setup"
        prune = True
        try:
            run_dir = _runtime(runner, attempt_scope, domain="imo_generation")
            questions_path = os.path.join(run_dir, "input", "questions.csv")
            _write_csv(questions_path, [{"Request ID": attempt_scope, "Prompt": prompt,
                                        "Response Format": json.dumps(response_format, ensure_ascii=False)}],
                       ["Request ID", "Prompt", "Response Format"])
            design_path = os.path.join(run_dir, ".gan_runtime", "design.json")
            _atomic_json(design_path, {"cost": {"per_question_token_budget": 65536}})
            run_id = "gan_" + attempt_scope
            output_path = os.path.join(run_dir, "outputs", run_id)
            os.makedirs(output_path, exist_ok=True)
            failure_code = "harness_execution"
            rc, output = tx.run_harness_and_report(
                runner.python, run_dir, "imo_generation", run_id, "", 1, entry["model"],
                _broker_env(outer), runner.timeout, questions_path=questions_path,
                scope_id=attempt_scope, log_path=runner.log_path,
                reasoning_effort=entry.get("reasoning_effort"))
            failure_code = "harness_exit" if rc != 0 else "invalid_prediction"
            if rc != 0:
                raise RuntimeError("fixed generated-problem completion failed")
            with open(os.path.join(output_path, "predictions.csv"), encoding="utf-8", newline="") as stream:
                predictions = list(csv.DictReader(stream))
            if (len(predictions) != 1 or predictions[0].get("Request ID") != attempt_scope
                    or not str(predictions[0].get("prediction", "")).strip()):
                raise RuntimeError("fixed completion did not return its unique requested row")
            completion = str(predictions[0]["prediction"])
            _save_cache(cache_path, request_hash, entry["model"], completion)
            return completion
        except Exception as exc:
            failure = exc
            # If archival itself fails, retain the workdir for inspection.
            prune = False
            diagnostic = _archive_attempt(runner, attempt_scope, output_path=output_path,
                rc=rc, output=output, failure_code=failure_code, exc=exc)
            prune = True
        finally:
            if prune:
                _cleanup_attempt(runner, attempt_scope)
    raise RuntimeError("fixed generated-problem completion failed after two attempts: "
                       + diagnostic) from failure


def _restore_task_source(repository, commit, run_dir):
    """Restore frozen TASK_SOURCE without checkout, index, or repository writes."""
    if not isinstance(commit, str) or re.fullmatch(r"[0-9a-fA-F]{40,64}", commit) is None:
        raise ValueError("probe requires the node's frozen code_commit hash")
    listing = subprocess.run(["git", "-C", repository, "ls-tree", "-r", "-z", "--full-tree", commit],
                             check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
    blobs = []
    for item in listing.split(b"\0"):
        if not item:
            continue
        metadata, raw_name = item.split(b"\t", 1)
        name = raw_name.decode("utf-8")
        if not any(fnmatch.fnmatch(name, pattern) for pattern in TASK_SOURCE):
            continue
        mode, kind, _ = metadata.split()
        if kind != b"blob" or mode not in {b"100644", b"100755"}:
            raise ValueError("frozen task source must contain regular files")
        if name.startswith("/") or ".." in name.split("/") or "\\" in name:
            raise ValueError("invalid frozen task source path")
        blobs.append((name, mode))
    if not any(name == "task_agent.py" for name, _ in blobs):
        raise ValueError("frozen task source has no task_agent.py")
    # A deleted component must not survive from the current runtime copy.
    for directory, _, filenames in os.walk(run_dir):
        for filename in filenames:
            target = os.path.join(directory, filename)
            rel = os.path.relpath(target, run_dir).replace(os.sep, "/")
            if any(fnmatch.fnmatch(rel, pattern) for pattern in TASK_SOURCE):
                os.unlink(target)
    for name, mode in blobs:
        contents = subprocess.run(["git", "-C", repository, "show", f"{commit}:{name}"],
                                  check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout
        target = os.path.join(run_dir, *name.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as stream:
            stream.write(contents)
        os.chmod(target, 0o755 if mode == b"100755" else 0o644)


def _probe_config(runner, config):
    """Compare strategies with the same framework-owned inference budget."""
    from gan.framework import cost_keys
    normalized = copy.deepcopy(config)
    cost = normalized.get("cost")
    if not isinstance(cost, dict):
        cost = {}
        normalized["cost"] = cost
    defaults, _ = cost_keys.effective_all("task", {})
    token_caps = [value for value in (runner.domain_cfg.get("token_budget_per_question"),
                                      getattr(runner, "token_budget_per_gen", None))
                  if type(value) is int and value > 0]
    shared = {"per_question_token_budget": min(token_caps) if token_caps else defaults["per_question_token_budget"],
              "per_question_max_tool_calls": defaults["per_question_max_tool_calls"],
              "reasoning_effort": runner.reasoning_effort}
    for key, value in shared.items():
        if value is None:
            cost.pop(key, None)
        else:
            cost[key] = value
    return normalized


def run_probes(runner, node, qids, *, outer, consumer_genid, slot, writer):
    """Run all parent or hidden qids in one frozen-node batch and archive it.

    Return qid -> {proof, points, report_path}. Missing per-qid results remain
    empty/None. They are never converted into a zero-point or false-defect label.
    """
    _guard(runner, writer)
    if slot not in {"parent", "hidden"}:
        raise ValueError("probe slot must be parent or hidden")
    requested = [str(qid) for qid in qids]
    if not requested:
        return {}
    if len(set(requested)) != len(requested):
        raise ValueError("probe qids must be unique")
    if not str(outer).isdigit() or not str(consumer_genid).isdigit():
        raise ValueError("generated probe scope requires numeric ids")
    scope = f"igen{slot}_outer{outer}_gen{consumer_genid}"
    meta = node.meta or {}
    config = meta.get("config_dict")
    if not isinstance(config, dict):
        design_path = meta.get("design_path")
        if not design_path or not os.path.isfile(design_path):
            raise ValueError("frozen node has no persisted task design")
        with open(design_path, encoding="utf-8") as stream:
            config = json.load(stream)
    if not isinstance(config, dict):
        raise ValueError("frozen task design must be an object")
    config = _probe_config(runner, config)
    commit = meta.get("code_commit")
    from domains.imo.question_source import public_projection, resolve_questions
    records = resolve_questions(requested, dataset_root=runner.repo_root, subset=runner.subset,
                                output_dir=runner.output_dir)
    request = {"qids": requested, "questions": [{"qid": row["Problem ID"], "problem": row["Problem"]}
                                                for row in records],
               "node_genid": str(node.genid), "code_commit": commit, "config": config,
               "model": runner.default_model, "reasoning_effort": runner.reasoning_effort}
    request_hash = _digest(request)
    archive = paths.runs_dir(runner.output_dir, scope)
    cache_path = os.path.join(archive, "probe_cache.json")
    cached = _load_cache(cache_path, request_hash, runner.default_model)
    if cached is not None:
        return cached
    # Scope includes outer for broker isolation, but a recovery in a later outer
    # must not reset the same frozen request's one-retry allowance.
    request_key = _digest({"request_sha256": request_hash, "slot": slot,
                           "consumer_genid": str(consumer_genid)})
    request_dir = os.path.join(paths.challenge_generations_dir(runner.output_dir), "probe_requests")
    journal_path = os.path.join(request_dir, request_key + "-attempts.json")
    shared_cache = os.path.join(request_dir, request_key + "-result.json")
    cached = _load_cache(shared_cache, request_hash, runner.default_model)
    if cached is not None:
        return cached
    journal = {"request_sha256": request_hash, "model": runner.default_model, "attempts": []}
    if os.path.isfile(journal_path):
        with open(journal_path, encoding="utf-8") as stream:
            journal = json.load(stream)
        if (journal.get("request_sha256") != request_hash or journal.get("model") != runner.default_model
                or not isinstance(journal.get("attempts"), list) or len(journal["attempts"]) > 2):
            raise ValueError("frozen probe attempt journal changed")
    repository = runner.task_repo or runner.code_root or runner.repo_root
    failure = None
    diagnostic = "interrupted probe attempt; inspect the preserved request journal"
    for attempt in range(len(journal["attempts"]), 2):
        attempt_scope = f"{scope}_r{attempt}"
        output_path, rc, output = None, None, ""
        failure_code = "runtime_setup"
        record = {"scope_id": attempt_scope, "status": "started", "failure_code": failure_code}
        journal["attempts"].append(record)
        _atomic_json(journal_path, journal)
        prune = True
        try:
            run_dir = _runtime(runner, attempt_scope, domain="imo_proof")
            _restore_task_source(repository, commit, run_dir)
            design_path = os.path.join(paths.work_dir(runner.output_dir, attempt_scope), "frozen_design.json")
            _atomic_json(design_path, config)
            env = tx.assemble_task_env(
                {**os.environ.copy(), **_broker_env(outer)}, design_path=design_path,
                run_dir=run_dir, config=config, code_root=run_dir,
                task_brief=runner.task_brief, response_contract=runner.response_contract)
            env["GAN_QUESTION_TIMEOUT_S"] = str(int(runner.domain_cfg.get("question_timeout_s") or 300))
            questions_path = os.path.join(run_dir, "input", "questions.csv")
            _write_csv(questions_path, public_projection(records, include_hidden=True),
                       ["Problem ID", "Problem", "origin"])
            run_id = "gan_" + attempt_scope
            output_path = os.path.join(run_dir, "outputs", run_id)
            os.makedirs(output_path, exist_ok=True)
            failure_code = "harness_execution"
            record["failure_code"] = failure_code
            _atomic_json(journal_path, journal)
            rc, output = tx.run_harness_and_report(
                runner.python, run_dir, "imo_proof", run_id, runner.subset, len(requested),
                runner.default_model, env, runner.timeout,
                questions_path=questions_path, scope_id=attempt_scope, log_path=runner.log_path,
                reasoning_effort=runner.reasoning_effort)
            failure_code = "harness_exit" if rc != 0 else "invalid_probe_result"
            if rc != 0:
                raise RuntimeError("frozen generated-problem probe failed")
            with open(os.path.join(output_path, "report.json"), encoding="utf-8") as stream:
                report = json.load(stream)
            with open(os.path.join(output_path, "predictions.csv"), encoding="utf-8", newline="") as stream:
                predictions = list(csv.DictReader(stream))
            proofs = {}
            for row in predictions:
                qid = str(row.get("Problem ID", ""))
                if qid not in requested or qid in proofs:
                    raise ValueError("probe predictions contain unexpected or duplicate qids")
                proofs[qid] = str(row.get("prediction", ""))
            _private_directory(archive)
            for filename in ("predictions.csv", "report.json"):
                shutil.copy2(os.path.join(output_path, filename), os.path.join(archive, filename))
            points = report.get("question_points") or {}
            archived_report = os.path.join(archive, "report.json")
            result = {qid: {"proof": proofs.get(qid, ""), "points": points.get(qid),
                            "report_path": archived_report} for qid in requested}
            if any(not value["proof"].strip() or value["points"] is None for value in result.values()):
                prune = False
                _archive_attempt(runner, attempt_scope, output_path=output_path,
                    rc=rc, output=output, failure_code="incomplete_probe_result")
                prune = True
            _save_cache(cache_path, request_hash, runner.default_model, result)
            _save_cache(shared_cache, request_hash, runner.default_model, result)
            record.update(status="returned", failure_code=None)
            _atomic_json(journal_path, journal)
            return result
        except Exception as exc:
            failure = exc
            prune = False
            diagnostic = _archive_attempt(runner, attempt_scope, output_path=output_path,
                rc=rc, output=output, failure_code=failure_code, exc=exc)
            record.update(status="failed", failure_code=failure_code, diagnostic=diagnostic)
            _atomic_json(journal_path, journal)
            prune = True
        finally:
            if prune:
                _cleanup_attempt(runner, attempt_scope)
    last = journal["attempts"][-1]
    diagnostic = last.get("diagnostic", diagnostic)
    error = ProbeInfrastructureError if last.get("failure_code") == "runtime_setup" else RuntimeError
    raise error("frozen generated-problem probe failed after two attempts: " + diagnostic) from failure
