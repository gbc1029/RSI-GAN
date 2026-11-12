"""respond_issue - planner's explicit response to an evaluator issue.

Required for the acceptance side of the issue-outcome classification. A missing
response is treated by the check step as "silently ignored" (rejected_no_feedback).

The response carries a REQUIRED structured ``response_kind`` stance. The
free-text ``feedback`` stays in the schema for the planner's own
session record and human audit, but is deliberately NOT put into
``ctx.record`` — the recorded op is what every planner→evaluator channel
projects from, so rationale is structurally out of that surface (facts flow,
rhetoric does not).
"""
from gan.framework.context import get_plan_context

# Stance buckets (distinct from the evaluator's fix verdicts; they state the
# planner's side, not a ruling):
_STANCES = ("acted", "acted_differently", "out_of_scope", "disputed", "deferred")


def tool_info():
    return {
        "name": "respond_issue",
        "description": (
            "Respond to ONE evaluator issue. Must be called for every issue raised "
            "last round, with a structured stance (response_kind). `accepted` = "
            "whether you acknowledge the FINDING is real (not whether you will fix "
            "it). The free-text feedback is for your own session record — it is NOT "
            "passed back to the evaluator."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "string"},
                # `accepted` is a CLAIM BY AN INTERESTED PARTY, never a ruling:
                # the framework cannot confirm it, and nothing downstream reads
                # it as "the defect exists" (the machine truth is
                # `issue_checks` + `judge_fix`). It is kept as its own required
                # parameter so the acknowledgement axis stays separate from the
                # action axis (`response_kind`) -- measured 2026-11-12: 8/8
                # responses said `accepted=true`, half of them `out_of_scope`,
                # because the old bare schema left the meaning to be guessed.
                "accepted": {
                    "type": "boolean",
                    "description": (
                        "Do you acknowledge this finding as REAL? This is YOUR "
                        "claim, not a framework ruling. true = you accept that the "
                        "defect exists -- even if it is not yours to fix "
                        "(out_of_scope) or you postpone it (deferred); false = you "
                        "dispute it. Must agree with response_kind: acted / "
                        "acted_differently / deferred / out_of_scope require true; "
                        "disputed requires false."
                    ),
                },
                "response_kind": {
                    "type": "string",
                    "enum": list(_STANCES),
                    "description": (
                        "Your stance: acted = did what was suggested; "
                        "acted_differently = acknowledged it and fixed differently; "
                        "out_of_scope = acknowledged, but not yours to fix; "
                        "disputed = you contest the finding (the only stance that "
                        "goes with accepted=false); "
                        "deferred = acknowledged but not this round."
                    ),
                },
                "feedback": {"type": "string",
                             "description": "Your reasoning, for the session record only."},
            },
            "required": ["issue_id", "accepted", "response_kind"],
        },
    }


def tool_function(issue_id, accepted, response_kind, feedback="", **kwargs):
    ctx = get_plan_context()
    if ctx is None:
        return "Error: no plan context"
    kind = str(response_kind)
    if kind not in _STANCES:
        return (f"Error: response_kind must be one of: {', '.join(_STANCES)}")
    # record WITHOUT the free text: downstream planner→evaluator channels
    # project from records/responses and must stay rationale-free by construction
    ctx.add_response(issue_id, bool(accepted), feedback, response_kind=kind)
    ctx.record("respond_issue", issue_id=str(issue_id), accepted=bool(accepted),
               response_kind=kind)
    return (f"response recorded for issue '{issue_id}': accepted={bool(accepted)}, "
            f"stance={kind}. Feedback noted for the session record only.")


op_info = tool_info
op_function = tool_function
