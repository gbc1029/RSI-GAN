"""amend_issue - revise a THIS-ROUND issue before it is delivered.

The board is writable in both phases (`docs/20 §6`): an issue reported during
the blind phase may be reworded, re-graded or re-evidenced during the reveal
phase. The delivered value is the FINAL one; the framework owns the identity
fields (`issue_id`, and `issue_key` once it is no longer the `other.new` escape
hatch), so those are refused here rather than silently accepted.

A PREVIOUS round's issue is NOT amendable: it is frozen, and the only act
available on it is `judge_fix`. Retracted issues are refused too -- withdrawing
is final for the round; re-report it as a new issue if the finding is real.
"""
from gan.framework.context import get_eval_context

# Same evidence discipline as report_issue: the evidence field is a POINTER.
_EVIDENCE_CAP = 200


def tool_info():
    return {
        "name": "amend_issue",
        "description": (
            "Revise one of YOUR issues from THIS round (description / severity / "
            "evidence / suggested_fix; issue_key only while it is still 'other.new'). "
            "The delivered issue list takes the final value. Cannot amend a previous "
            "round's issue (use judge_fix) nor a retracted one."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "issue_id": {"type": "string",
                             "description": "The issue handle as reported this round."},
                "description": {"type": "string"},
                "severity": {"type": "string", "enum": ["low", "medium", "high"]},
                "evidence": {"type": "string",
                             "description": "POINTER, not argument: a short citation "
                                            "(location / quoted line). Max 200 chars."},
                "suggested_fix": {"type": "string"},
                "issue_key": {"type": "string",
                              "description": "Only re-settable while the current key is "
                                             "'other.new' (a mistyped key)."},
            },
            "required": ["issue_id"],
        },
    }


def tool_function(issue_id, evidence=None, **fields):
    ctx = get_eval_context()
    if ctx is None:
        return "Error: no eval context"
    if evidence is not None:
        text = str(evidence)
        if len(text) > _EVIDENCE_CAP:
            text = text[:_EVIDENCE_CAP] + "...[truncated]"
        fields["evidence"] = text
    return ctx.amend_issue(str(issue_id), **fields)


op_info = tool_info
op_function = tool_function
