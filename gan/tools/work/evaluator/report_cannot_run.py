"""report_cannot_run - close this generation as a PARENT-SELECTION candidate.

This is NOT a finding: a finding names a defect someone can fix (that is
``report_issue``). This call states an ADMISSION verdict -- the round cannot be
reproduced from, because it never ran, produced no work product, or its output
is obviously unreasonable -- and the framework acts on it by setting
``valid_parent = False``.

Three properties are deliberate:

* it does NOT change the score: the measurement stays on the node for audit;
* it needs EVIDENCE (a pointer, at least ``_EVIDENCE_MIN_CHARS``) and a REASON
  from a closed set -- a bare boolean must not be able to veto a scored node;
* it is ALWAYS-ON (``gan/tools/work/evaluator/``), not an opt-in component, so
  the role it judges cannot deselect or unregister the only veto over itself.
"""
from gan.framework.context import get_eval_context

#: Why the round is not a valid reproduction candidate. Closed set: a free
#: string would make the ledger unaggregatable.
REASONS = ("no_report", "zero_work", "unreasonable_output")

#: A veto without a citable pointer is not auditable.
_EVIDENCE_MIN_CHARS = 10
_EVIDENCE_CAP = 200


def _clip(evidence: str) -> str:
    evidence = str(evidence or "")
    if len(evidence) > _EVIDENCE_CAP:
        return evidence[:_EVIDENCE_CAP] + "...[truncated]"
    return evidence


def tool_info():
    return {
        "name": "report_cannot_run",
        "description": (
            "Declare that this generation must NOT become the next parent: the "
            "round never ran, produced no work product, or its output is obviously "
            "unreasonable. It closes the node as a parent candidate; it does NOT "
            "change the score. Needs a reason and a citable pointer."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "enum": list(REASONS),
                    "description": "no_report = no harness report / crashed round; "
                                   "zero_work = a score exists but nothing was "
                                   "produced; unreasonable_output = delivered, but "
                                   "plainly not a solution to the task.",
                },
                "evidence": {
                    "type": "string",
                    "description": "POINTER, not argument: trajectory segment, "
                                   "report field or file path (>= "
                                   f"{_EVIDENCE_MIN_CHARS} chars).",
                },
            },
            "required": ["reason", "evidence"],
        },
    }


def tool_function(reason: str, evidence: str = "", **kwargs):
    ctx = get_eval_context()
    if ctx is None:
        return "Error: no eval context"
    r = str(reason or "").strip()
    if r not in REASONS:
        return (f"Error: reason must be one of {', '.join(REASONS)} "
                f"(got {reason!r}); no penalty recorded")
    ev = _clip(evidence).strip()
    if len(ev) < _EVIDENCE_MIN_CHARS:
        return (f"Error: evidence needs at least {_EVIDENCE_MIN_CHARS} chars "
                "(a citable pointer); no penalty recorded")
    ctx.penalties["cannot_run"] = {"reason": r, "evidence": ev}
    return (f"cannot_run recorded (reason={r}); this generation will not be "
            f"eligible as the next parent. The score is unchanged.")


op_info = tool_info
op_function = tool_function
