"""Explicit experimental IMO protocol, model capabilities and admission checks."""
from __future__ import annotations

import hashlib
import json

TRIAL_PROTOCOL = "imo_sol_trial_v6"
CONFIG_PROTOCOL = "sol_fatal_v6"
STAGE_LABELS = {"author": "trial_author", "solve": "trial_solver", "rubric": "trial_solver",
                "audit": "trial_screen", "effect": "trial_effect"}
SCOPE_LABELS = {"igen" + stage: label for stage, label in STAGE_LABELS.items()}


def enabled(cfg):
    return cfg.get("challenge.generation.protocol", "proof_audit_v3") == CONFIG_PROTOCOL


def model_entries():
    from gan.framework import models
    return {"trial_author": models.resolve_entry("gan.evaluator"),
            "trial_effect": models.resolve_entry("domains.imo_problem_verification"),
            "trial_solver": {"model": "openai/gpt-6.2-sol"},
            "trial_screen": {"model": "openai/gpt-6-luna"}}


def candidate_hash(candidate):
    from gan.framework.imo_author_contract import CANDIDATE_FIELDS
    value = {key: candidate[key] for key in CANDIDATE_FIELDS}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def screened(verification):
    return (isinstance(verification, dict) and verification.get("protocol") == TRIAL_PROTOCOL
            and verification.get("status") == "admitted"
            and verification.get("generation_credit_eligible") is True
            and (verification.get("math_review") or {}).get("protocol") == "imo_fatal_math_screen_v1"
            and (verification.get("math_review") or {}).get("math_passed") is True
            and (verification.get("math_review") or {}).get("candidate_sha256") == verification.get("candidate_sha256")
            and not (verification.get("math_review") or {}).get("blocking_findings")
            and (verification.get("effect_review") or {}).get("quality") == "valid")


def admission_valid(candidate, manifest):
    verification = candidate.get("verification") or {}
    if (manifest.get("generation_protocol") != TRIAL_PROTOCOL
            or verification.get("protocol") != TRIAL_PROTOCOL
            or verification.get("candidate_sha256") != candidate_hash(candidate)):
        return False
    if verification.get("status") == "fallback_ready":
        return (verification.get("generation_credit_eligible") is False
                and (verification.get("math_review") or {}).get("status") == "skipped_static_fallback"
                and (verification.get("math_review") or {}).get("math_passed") is None
                and isinstance(verification.get("fallback"), dict))
    return screened(verification)


def content_id(content, *, scope, anchor_id, manifest):
    # Experimental aliases retain scope/anchor identity, including static fallback
    # aliases. Identical statements are recorded, not rejected for lack of novelty.
    if manifest.get("generation_protocol") == TRIAL_PROTOCOL:
        return {"content": content, "scope": scope, "anchor_id": anchor_id, "protocol": TRIAL_PROTOCOL}
    return content
