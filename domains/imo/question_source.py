"""Trusted run-local source and private audit store for generated IMO problems.

Only framework callers holding the run's WriterToken admit verified pairs. The
index is the transaction commit: unindexed files never become questions.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import tempfile
import threading
from typing import Any, Dict, Iterable, List, Mapping

from gan.framework import paths
from gan.framework.imo_author_contract import verification_passed
from gan.framework.ledger import LedgerAccessError, guard_writer


VERSION = 1
QUESTION_ID = "Problem ID"
_TEXT_FIELDS = ("problem", "reference_solution", "grading_guidelines", "anchor_witness")
_GENERATED_ID = re.compile(r"GEN-[0-9a-f]{64}\Z")
_STORE_LOCK = threading.RLock()


class QuestionSourceError(ValueError):
    """A question is missing, unverified, inconsistent, or changed after lock."""


def _json_copy(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))


def _digest(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise QuestionSourceError(f"{field} must be a non-empty string")
    return value.strip()


def _guard_run(writer: Any, output_dir: str) -> None:
    guard_writer(writer, "generated IMO questions")
    if os.path.normcase(os.path.realpath(writer.run_dir)) != \
            os.path.normcase(os.path.realpath(output_dir)):
        raise LedgerAccessError("generated question WriterToken belongs to another run")


def problem_fingerprint(problem: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", str(problem)).strip().casefold().encode()).hexdigest()


def _record_path(output_dir: str, qid: str) -> str:
    if not _GENERATED_ID.fullmatch(qid):
        raise QuestionSourceError(f"invalid generated question id: {qid}")
    return paths.generated_question_path(output_dir, qid)


def _attempt_path(output_dir: str, request_id: str) -> str:
    # Logical request ids are never interpreted as filesystem paths.
    return paths.challenge_generation_path(output_dir, _digest(request_id))


def _read_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError) as exc:
        raise QuestionSourceError(f"cannot read trusted question artifact: {path}") from exc


def _atomic_json(path: str, payload: Any) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700 if os.name == "posix" else 0o777,
                exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".question-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _load_index(output_dir: str) -> Dict[str, Any]:
    path = paths.generated_question_index_path(output_dir)
    if not os.path.exists(path):
        return {"version": VERSION, "questions": {}, "pairs": {}}
    index = _read_json(path)
    if not isinstance(index, dict) or index.get("version") != VERSION or \
            not isinstance(index.get("questions"), dict) or not isinstance(index.get("pairs"), dict):
        raise QuestionSourceError("invalid generated question index")
    return index


def _candidate_content(candidate: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(candidate, Mapping):
        raise QuestionSourceError("generated candidate must be an object")
    content = {field: _text(candidate.get(field), field) for field in _TEXT_FIELDS}
    probability = candidate.get("p_target_failure")
    if isinstance(probability, bool) or not isinstance(probability, (int, float)) or \
            not math.isfinite(probability) or not 0 <= probability <= 1:
        raise QuestionSourceError("p_target_failure must be a finite probability")
    content["p_target_failure"] = float(probability)
    return content


def _verified_record(candidate: Mapping[str, Any], *, scope: str,
                     source_qid: str, anchor_id: str, manifest: dict) -> Dict[str, Any]:
    content = _candidate_content(candidate)
    verification = candidate.get("verification")
    from gan.framework.imo_trial_support import admission_valid, content_id
    experimental = admission_valid(candidate, manifest)
    if not verification_passed(verification) and not experimental:
        raise QuestionSourceError("generated question requires independent passed verification")
    content_hash = _digest(content)
    qid = "GEN-" + _digest(content_id(content, scope=scope, anchor_id=anchor_id, manifest=manifest))
    if candidate.get("qid") not in (None, "", qid):
        raise QuestionSourceError("author cannot choose a generated question id")
    if candidate.get("origin", "generated") != "generated":
        raise QuestionSourceError("generated question origin cannot be changed")
    return {"version": VERSION, "qid": qid, "origin": "generated", "status": "trusted",
            "scope": scope, "source_qid": source_qid, "anchor_id": anchor_id,
            "content_hash": content_hash, **content,
            "verification": _json_copy(verification), "manifest": manifest}


def register_generated_pair(pair_draft: Mapping[str, Any], *, output_dir: str,
                            manifest: Mapping[str, Any], writer: Any) -> Dict[str, Any]:
    """Atomically admit verified ``{source_qid, anchor_id, train, eval}``.

    Registration is immutable and resume-idempotent. Author-provided trusted
    flags have no authority; both independent reports must pass all four gates.
    """
    _guard_run(writer, output_dir)
    if not isinstance(pair_draft, Mapping) or not isinstance(manifest, Mapping):
        raise QuestionSourceError("pair draft and manifest must be objects")
    source_qid = _text(pair_draft.get("source_qid"), "source_qid")
    anchor_id = _text(pair_draft.get("anchor_id"), "anchor_id")
    clean_manifest = _json_copy(manifest)
    records = [_verified_record(pair_draft.get(scope), scope=scope,
                                source_qid=source_qid, anchor_id=anchor_id,
                                manifest=clean_manifest) for scope in ("train", "eval")]
    from gan.framework.imo_trial_support import TRIAL_PROTOCOL
    experimental = clean_manifest.get("generation_protocol") == TRIAL_PROTOCOL
    if not experimental and problem_fingerprint(records[0]["problem"]) == problem_fingerprint(records[1]["problem"]):
        raise QuestionSourceError("train and eval must have different problem statements")
    pair = {"source_qid": source_qid, "anchor_id": anchor_id,
            "train_qid": records[0]["qid"], "eval_qid": records[1]["qid"], "manifest": clean_manifest}
    with _STORE_LOCK:
        index = _load_index(output_dir)
        existing = index["pairs"].get(anchor_id)
        if existing is not None and existing != pair:
            raise QuestionSourceError("generated pair is already locked for this anchor")
        # Check both files before mutation. An interrupted pre-index write is
        # recoverable only by registering exactly the same frozen artifact.
        for record in records:
            path = _record_path(output_dir, record["qid"])
            if os.path.exists(path) and _read_json(path) != record:
                raise QuestionSourceError("generated question is immutable")
        # A hidden statement can never re-enter training under a different
        # proof, forecast, anchor, or content id. Exclude exact normalized
        # statements across all prior scopes, not just qid collisions.
        for old_qid, entry in index["questions"].items():
            old = _load_generated(old_qid, index, output_dir)
            for record in records:
                if (not experimental and problem_fingerprint(old["Problem"]) == problem_fingerprint(record["problem"])
                        and (entry.get("anchor_id") != anchor_id or entry.get("scope") != record["scope"])):
                    raise QuestionSourceError("duplicate_registered_statement")
        for record in records:
            path = _record_path(output_dir, record["qid"])
            if not os.path.exists(path):
                _atomic_json(path, record)
            index["questions"][record["qid"]] = {
                "record_hash": _digest(record), "scope": record["scope"],
                "origin": "generated", "anchor_id": anchor_id}
        index["pairs"][anchor_id] = pair
        _atomic_json(paths.generated_question_index_path(output_dir), index)
    return _json_copy(pair)


def load_generated_pair(anchor_id: str, *, output_dir: str) -> Dict[str, Any] | None:
    """Read a frozen pair on resume, without asking the author again."""
    pair = _load_index(output_dir)["pairs"].get(str(anchor_id))
    return _json_copy(pair) if pair is not None else None


def _load_generated(qid: str, index: Mapping[str, Any], output_dir: str) -> Dict[str, Any]:
    entry = index["questions"].get(qid)
    if not isinstance(entry, dict):
        raise QuestionSourceError(f"unregistered generated question: {qid}")
    record = _read_json(_record_path(output_dir, qid))
    if not isinstance(record, dict) or _digest(record) != entry.get("record_hash") or \
            record.get("qid") != qid or record.get("origin") != "generated" or \
            record.get("status") != "trusted" or entry.get("origin") != "generated" or \
            entry.get("scope") != record.get("scope") or \
            entry.get("anchor_id") != record.get("anchor_id"):
        raise QuestionSourceError(f"generated question integrity check failed: {qid}")
    content = _candidate_content(record)
    from gan.framework.imo_trial_support import content_id
    identity = content_id(content, scope=record["scope"], anchor_id=record["anchor_id"], manifest=record["manifest"])
    if qid != "GEN-" + _digest(identity) or record.get("content_hash") != _digest(content):
        raise QuestionSourceError(f"generated question content hash mismatch: {qid}")
    result = {QUESTION_ID: qid, "Problem": content["problem"], "Solution": content["reference_solution"],
            "Grading guidelines": content["grading_guidelines"], **{key: record[key] for key in (
                "origin", "scope", "source_qid", "anchor_id", "content_hash", "anchor_witness",
                "p_target_failure", "verification", "manifest")}}
    if record["verification"].get("status") == "fallback_ready":
        result["origin"] = "static_fallback"
    return result


def generated_records(*, output_dir: str, include_hidden: bool = False) -> List[Dict[str, Any]]:
    """Trusted generated train pool; hidden requires an explicit parent-side read."""
    index = _load_index(output_dir)
    return [_load_generated(qid, index, output_dir) for qid, entry in index["questions"].items()
            if include_hidden or entry.get("scope") == "train"]


def _static_records(dataset_root: str, subset: str) -> List[Dict[str, Any]]:
    folder = os.path.realpath(os.path.join(dataset_root, "domains", "imo"))
    legacy = os.path.join(folder, f"proofbench{subset}.csv")
    direct = os.path.join(folder, f"{subset}.csv")
    path = legacy if os.path.isfile(legacy) or not os.path.isfile(direct) else direct
    if os.path.commonpath((folder, os.path.realpath(path))) != folder:
        raise QuestionSourceError("IMO subset must stay inside the dataset directory")
    with open(path, encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not {QUESTION_ID, "Problem", "Solution", "Grading guidelines"}.issubset(reader.fieldnames or ()):
            raise QuestionSourceError("IMO dataset is missing required columns")
        records, seen = [], set()
        for row in reader:
            qid = _text(row.get(QUESTION_ID), QUESTION_ID)
            if qid in seen or qid.startswith("GEN-"):
                raise QuestionSourceError("duplicate or reserved static problem id")
            seen.add(qid)
            records.append({**row, QUESTION_ID: qid, "origin": "static"})
    return records


def resolve_questions(qids: Iterable[str], *, dataset_root: str, subset: str,
                      output_dir: str) -> List[Dict[str, Any]]:
    """Parent-side static+verified resolver; requested order and CSV columns stay stable."""
    requested = [str(q) for q in qids]
    if len(requested) != len(set(requested)):
        raise QuestionSourceError("requested question ids must be unique")
    static = {row[QUESTION_ID]: row for row in _static_records(dataset_root, subset)} \
        if any(not q.startswith("GEN-") for q in requested) else {}
    index = _load_index(output_dir) if any(q.startswith("GEN-") for q in requested) else None
    records = []
    for qid in requested:
        if qid.startswith("GEN-"):
            records.append(_load_generated(qid, index, output_dir))
        elif qid in static:
            records.append(static[qid])
        else:
            raise QuestionSourceError(f"question missing from IMO subset: {qid}")
    return records


def public_projection(records: Iterable[Mapping[str, Any]], *,
                      include_hidden: bool = False) -> List[Dict[str, Any]]:
    """Only ids, statements, and permanent origins; hidden is denied by default."""
    return [{key: row[key] for key in (QUESTION_ID, "Problem", "origin")}
            for row in records if include_hidden or row.get("scope") != "eval"]


def grading_projection(records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Reference material for the fixed grader, excluding author predictions."""
    return [{key: row[key] for key in (
        QUESTION_ID, "Problem", "Solution", "Grading guidelines", "origin")} for row in records]


def register_generation_attempt(request_id: str, attempt: Mapping[str, Any], *,
                                output_dir: str, writer: Any) -> Dict[str, Any]:
    """Append an immutable audit attempt, including rejected or empty slots.

    ``attempt_id`` makes retries idempotent. Raw candidates and verification
    outcomes belong here, never in a public question projection.
    """
    _guard_run(writer, output_dir)
    request_id = _text(request_id, "request_id")
    if not isinstance(attempt, Mapping):
        raise QuestionSourceError("generation attempt must be an object")
    clean = _json_copy(attempt)
    with _STORE_LOCK:
        path = _attempt_path(output_dir, request_id)
        state = _read_json(path) if os.path.exists(path) else {
            "version": VERSION, "request_id": request_id, "attempts": []}
        if not isinstance(state, dict) or state.get("version") != VERSION or \
                state.get("request_id") != request_id or not isinstance(state.get("attempts"), list):
            raise QuestionSourceError("invalid generation attempt registry")
        clean["attempt_id"] = str(clean.get("attempt_id") or len(state["attempts"]))
        for old in state["attempts"]:
            if old["attempt_id"] == clean["attempt_id"]:
                if old != clean:
                    raise QuestionSourceError("generation attempt is immutable")
                return _json_copy(old)
        state["attempts"].append(clean)
        _atomic_json(path, state)
    return _json_copy(clean)


def load_generation_attempts(request_id: str, *, output_dir: str) -> List[Dict[str, Any]]:
    request_id = _text(request_id, "request_id")
    path = _attempt_path(output_dir, request_id)
    if not os.path.exists(path):
        return []
    state = _read_json(path)
    if not isinstance(state, dict) or state.get("version") != VERSION or \
            state.get("request_id") != request_id or not isinstance(state.get("attempts"), list):
        raise QuestionSourceError("invalid generation attempt registry")
    return _json_copy(state["attempts"])
