"""Frozen protocol-2 reader for offline saved-response audits only."""
from __future__ import annotations

import json

PROTOCOL_VERSION = 2
ACTIONABILITY_BASES = {"transferable_strategy", "instance_specific_content", "uncertain"}
MODIFICATION_SCOPES = {
    "transferable_strategy", "instance_specific_memory", "answer_leakage", "uncertain",
}
_STATUSES = {"satisfied", "violated", "uncertain"}
_ASSESSMENT_KEYS = {
    "obligations", "parent_consistency", "child_consistency", "actionable",
    "actionability_basis", "modification_scope", "scope_quotes", "scope_reason",
}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _normalized(value):
    return " ".join(str(value).split())


def _quotes(value, source=None, field="quotes"):
    if not isinstance(value, list) or not all(_text(q) for q in value):
        raise ValueError("invalid_evidence_quotes@" + field)
    if source is not None:
        for index, quote in enumerate(value):
            if _normalized(quote) not in _normalized(source):
                raise ValueError(f"evidence_quote_not_in_source@{field}[{index}]")


def _check(value, source=None, field="check"):
    if not isinstance(value, dict) or set(value) != {"status", "quotes", "verification"}:
        raise ValueError("invalid_obligation_check@" + field)
    if value["status"] not in _STATUSES or not _text(value["verification"]):
        raise ValueError("invalid_check_status_or_verification@" + field)
    _quotes(value["quotes"], source, field + ".quotes")
    # An absent argument can violate an obligation without a quotation.
    # Successful obligations, however, must locate supporting submitted text.
    return value


def validate_assessment(value, inputs=None):
    if not isinstance(value, dict) or set(value) != _ASSESSMENT_KEYS:
        raise ValueError("invalid_assessment_fields")
    items = value["obligations"]
    if not isinstance(items, list) or not items:
        raise ValueError("missing_repair_obligations")
    for index, item in enumerate(items):
        field = f"obligations[{index}]"
        if not isinstance(item, dict) or set(item) != {
                "criterion_quote", "obligation", "parent", "child"}:
            raise ValueError("invalid_repair_obligation")
        if not _text(item["criterion_quote"]) or not _text(item["obligation"]):
            raise ValueError("empty_repair_obligation")
        _quotes([item["criterion_quote"]],
                inputs["repair_criterion"] if inputs is not None else None,
                field + ".criterion_quote")
        for side in ("parent", "child"):
            check = _check(item[side], inputs[f"{side}_answer"] if inputs is not None else None,
                           field + "." + side)
            if check["status"] == "satisfied" and not check["quotes"]:
                raise ValueError("satisfied_obligation_without_evidence@" + field + "." + side + ".quotes")
    for side in ("parent", "child"):
        _check(value[f"{side}_consistency"],
               inputs[f"{side}_answer"] if inputs is not None else None,
               side + "_consistency")
    basis = value["actionability_basis"]
    if (type(value["actionable"]) is not bool or basis not in ACTIONABILITY_BASES
            or value["actionable"] != (basis == "transferable_strategy")):
        raise ValueError("invalid_actionability")
    if value["modification_scope"] not in MODIFICATION_SCOPES:
        raise ValueError("invalid_modification_scope@modification_scope")
    if not _text(value["scope_reason"]):
        raise ValueError("empty_scope_reason@scope_reason")
    _quotes(value["scope_quotes"], inputs["task_change"] if inputs is not None else None,
            "scope_quotes")
    if (value["modification_scope"] in {"instance_specific_memory", "answer_leakage"}
            and not value["scope_quotes"]):
        raise ValueError("non_transferable_scope_without_evidence")
    return value


def parse_assessment(raw, inputs):
    text = str(raw or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1]) if len(lines) >= 3 else text
    return validate_assessment(json.loads(text), inputs)


def assessment_failure(exc):
    """Content-free diagnostics; never forward arbitrary provider/JSON text."""
    if isinstance(exc, json.JSONDecodeError):
        return {"code": "invalid_json", "field": ""}
    # Accept only this module's known error codes and field-path alphabet.
    message = str(exc)
    code, _, field = message.partition("@")
    allowed = {
        "invalid_assessment_fields", "missing_repair_obligations",
        "invalid_repair_obligation", "empty_repair_obligation",
        "invalid_obligation_check", "invalid_check_status_or_verification",
        "invalid_evidence_quotes", "evidence_quote_not_in_source",
        "satisfied_obligation_without_evidence", "invalid_actionability",
        "invalid_modification_scope", "empty_scope_reason", "non_transferable_scope_without_evidence",
    }
    if code not in allowed or any(not (c.isascii() and (c.isalnum() or c in "_.[]")) for c in field):
        return {"code": "invalid_assessment", "field": ""}
    return {"code": code, "field": field}
