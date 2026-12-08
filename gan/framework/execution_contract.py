"""Versioned platform facts and seat-scoped, non-scoring feedback projection."""
from __future__ import annotations

import contextvars
import copy
import hashlib
import json

_CONTRACT = contextvars.ContextVar("execution_contract", default=None)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     default=str).encode("utf-8")).hexdigest()


def build(domain, domain_cfg):
    episode = str(domain).startswith("balrog_")
    facts = {
        "version": 1, "domain": domain,
        "task_process_unit": "environment_step" if episode else "question",
        "forward_calls_per_process": 1,
        "module_and_object_state_survives_next_unit": False,
        "question_timeout_s": int(domain_cfg.get("question_timeout_s") or 300),
        "timeout_unit": "environment_step" if episode else "question",
        "isolation": "Each task unit starts a fresh sandboxed child process. "
                     "A Python global, object field, or local file is not a "
                     "supported cross-unit persistence channel.",
        "scope": "Task execution only; these facts do not describe role sessions.",
    }
    if episode:
        facts["cross_step_inputs"] = (
            "Use only explicitly supplied inputs and environment feedback. "
            "The harness renders a bounded history window when enabled; history "
            "may change even if the current observation repeats. Context tools "
            "inside a step do not imply memory across step processes.")
    facts["contract_hash"] = fingerprint(facts)
    return facts


def get_contract():
    """Return a snapshot, never a mutable reference to the injected contract."""
    return copy.deepcopy(_CONTRACT.get())


def bind(contract):
    return _CONTRACT.set(copy.deepcopy(contract))


def reset(token):
    _CONTRACT.reset(token)


def render(payload, *, revealed=False):
    """Current candidate evidence cannot reach the evaluator's blind turn."""
    if not payload:
        return ""
    blocks = []
    if payload.get("contract"):
        blocks.append("## Framework execution contract (read-only)\n" +
                      json.dumps(payload["contract"], ensure_ascii=False))
    seat = payload.get("seat")
    if seat in ("plan", "self_improve") and payload.get("attempts"):
        blocks.append(
            "## Completed attempts across branches (reference evidence only)\n"
            "These attempts are not inherited state or a blacklist. Evaluator "
            "claims are not mechanical truth; changed context can justify retrying.\n" +
            json.dumps(payload["attempts"], ensure_ascii=False))
    if seat == "evaluate" and revealed and payload.get("mechanism_observations"):
        blocks.append("## Candidate mechanism observations (not effectiveness)\n" +
                      json.dumps(payload["mechanism_observations"], ensure_ascii=False))
    return "\n\n".join(blocks)
