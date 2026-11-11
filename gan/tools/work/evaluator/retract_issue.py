"""retract_issue - withdraw a THIS-ROUND issue (a self-admitted false report).

Why this exists (`docs/20 §6`): a blind-phase finding is made on weak evidence.
When the reveal phase (or a grant-backed code read) shows it was wrong, the
honest act is to withdraw it -- otherwise a known-bad issue is delivered to the
planner, which then spends a round answering a defect that does not exist.

The withdrawal is PRE-DELIVERY by construction (it happens inside `evaluate()`,
while the planner only ever sees `make_feedback`'s filtered output), so a
retracted issue is never delivered, never judged and never counted as "raised".
Its trace stays in `runs/<genid>/eval.json` (`retracted` + `retract_reason`) --
a retraction without a reason is unauditable, hence the minimum length.

A PREVIOUS round's issue cannot be retracted: it is frozen, and the only act
available on it is `judge_fix`.
"""
from gan.framework.context import get_eval_context


def tool_info():
    return {
        "name": "retract_issue",
        "description": (
            "Withdraw one of YOUR issues from THIS round because it is wrong "
            "(weak blind-phase evidence, a misread trajectory, a defect that does "
            "not exist). A retracted issue is NOT delivered to the planner. A "
            "reason is required and audited. Cannot retract a previous round's "
            "issue (use judge_fix with the evidence instead)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "string",
                             "description": "The issue handle as reported this round."},
                "reason": {"type": "string",
                           "description": "Why the finding is wrong (>= 10 chars). "
                                          "Audited, not shown to the planner."},
            },
            "required": ["issue_id", "reason"],
        },
    }


def tool_function(issue_id, reason):
    ctx = get_eval_context()
    if ctx is None:
        return "Error: no eval context"
    return ctx.retract_issue(str(issue_id), str(reason))


op_info = tool_info
op_function = tool_function
