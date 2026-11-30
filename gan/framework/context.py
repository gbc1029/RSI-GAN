"""All context variables for the GAN framework (single place).

Tools are called by the LLM tool loop via ``tool_function(**tool_input)`` with no
explicit context argument, so per-session state travels via contextvars:

- ``PlanContext``   - planner's planning session (records + issue responses)
- ``EvalContext``   - evaluator's evaluation session (issues/verdicts/scores)
- ``DesignContext`` - the *target* design config that design operators edit
- ``AccessContext`` - source-access session (broker + role + node + seat)
"""
from __future__ import annotations

import contextvars
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Planner session
# ---------------------------------------------------------------------------
_PLAN_CTX: contextvars.ContextVar = contextvars.ContextVar("gan_plan_ctx", default=None)


@dataclass
class PlanContext:
    config: Any = None
    node_id: Any = None
    output_dir: Optional[str] = None
    records: List[Dict[str, Any]] = field(default_factory=list)
    responses: List[Dict[str, Any]] = field(default_factory=list)
    # Challenges the evaluator raised about the PARENT generation (docs/21).
    # The planner must take a stance on each; `respond_challenge` appends here.
    challenge_responses: List[Dict[str, Any]] = field(default_factory=list)
    # Framework-injected: the challenges this session is asked to answer. Set by
    # the loop BEFORE the session (never by a tool), so the model cannot widen
    # its own mandate.
    challenges: List[Dict[str, Any]] = field(default_factory=list)
    challenge_response_ids: frozenset = field(default_factory=frozenset)

    def record(self, op: str, **detail: Any) -> None:
        self.records.append({"op": op, **detail})

    def add_response(self, issue_id: str, accepted: bool, feedback: str = "",
                     response_kind: str = "unspecified") -> None:
        # Responses carry the structured stance; `feedback` stays
        # for the session record only — the evaluator-facing projection drops it.
        self.responses.append({"issue_id": issue_id, "accepted": bool(accepted),
                               "feedback": feedback or "",
                               "response_kind": str(response_kind)})

    def configure_challenge_responses(self, challenge_ids) -> None:
        self.challenge_response_ids = frozenset(
            str(value) for value in (challenge_ids or []) if str(value))

    def add_challenge_response(self, challenge_id: str, response_kind: str,
                               addressed: bool = True, feedback: str = "") -> None:
        self.challenge_responses.append({
            "challenge_id": str(challenge_id),
            "response_kind": str(response_kind),
            "addressed": bool(addressed),
            "feedback": feedback or "",
        })


def set_plan_context(ctx: PlanContext):
    return _PLAN_CTX.set(ctx)


def get_plan_context() -> Optional[PlanContext]:
    return _PLAN_CTX.get()


def reset_plan_context(token) -> None:
    _PLAN_CTX.reset(token)


# ---------------------------------------------------------------------------
# Evaluator session
# ---------------------------------------------------------------------------
_EVAL_CTX: contextvars.ContextVar = contextvars.ContextVar("gan_eval_ctx", default=None)


# Fields the evaluator may revise on a THIS-ROUND issue (docs/20 §6). The
# handle (`issue_id`), the cross-round identity (`issue_key`, except the
# `other.new` escape hatch) and provenance are framework-owned.
_AMENDABLE_FIELDS = ("description", "severity", "evidence", "suggested_fix")
# Minimum length of a retraction reason: a withdrawal without a stated reason is
# not auditable, and the whole point of keeping it is the audit trail.
RETRACT_REASON_MIN_CHARS = 10


@dataclass
class EvalContext:
    predicted_score: Optional[float] = None
    issues: List[Dict[str, Any]] = field(default_factory=list)
    fix_verdicts: List[Dict[str, Any]] = field(default_factory=list)
    # Admission/audit penalties carried into the packet. Only ``cannot_run``
    # (the admission verdict) changes anything downstream; its value carries
    # ``{reason, evidence}`` so eval.json states WHY the node was closed.
    penalties: Dict[str, Any] = field(default_factory=dict)
    # cost-budget state of this session, aggregated across all of its runs
    # (blind + reveal). Mirrors the plan/self receipts' budget flags.
    token_budget_exhausted: bool = False
    truncated: bool = False
    # Challenge proposals raised in the BLIND phase (docs/21 §4). A dataclass
    # field so it survives the IPC result contract (`_validated_result` mirrors
    # it); the loop locks them AFTER the session, so the tool itself can never
    # write the ledger.
    challenges: List[Dict[str, Any]] = field(default_factory=list)

    # NOTE (instance-private, deliberately NOT dataclass fields):
    # ``issue_domain`` / ``issue_contract`` are stamped by
    # ``Evaluator.evaluate`` so the issue tools can apply the per-domain key
    # scope (gan/framework/issue_keys.py). They stay OUT of the dataclass so
    # ``dataclasses.asdict`` keeps them out of the IPC result and the
    # ``role_process._validated_result`` exact-field-set check is untouched --
    # the same ruling the blind-phase flags follow.

    def add_issue(self, issue: Dict[str, Any]) -> None:
        self.issues.append(issue)

    def add_fix_verdict(self, issue_id: str, fixed: bool, evidence: str = "") -> str:
        """Record the FIX VERDICT for one issue — upsert by ``issue_id``.

        A verdict is a FINAL VALUE (docs/20 §6): the blind phase and the reveal
        phase may both judge the same issue, and the later call replaces the
        earlier one. It used to append, which made every re-judge a second
        observation and inflated the issue ledger's counters (measured:
        ``other.new`` raised once was folded as ``judged=2 / judged_fixed=2``).

        Returns ``"recorded"`` (new) or ``"updated"`` (replaced in place) so the
        tool can tell the model which one happened; the position is preserved so
        the delivered order still follows the reporting order.
        """
        item = {"issue_id": issue_id, "fixed": bool(fixed),
                "evidence": evidence or "", "judged_by": "evaluator"}
        for i, cur in enumerate(self.fix_verdicts):
            if isinstance(cur, dict) and str(cur.get("issue_id")) == str(issue_id):
                self.fix_verdicts[i] = item
                return "updated"
        self.fix_verdicts.append(item)
        return "recorded"

    # -- this round's issue list: amend / retract (docs/20 §6) -------------
    def find_issue(self, issue_id: str) -> Optional[Dict[str, Any]]:
        for it in self.issues:
            if isinstance(it, dict) and str(it.get("issue_id")) == str(issue_id):
                return it
        return None

    def _issue_ids(self) -> str:
        ids = [str(it.get("issue_id")) for it in self.issues
               if isinstance(it, dict) and it.get("issue_id")]
        return ", ".join(ids) if ids else "(none)"

    def amend_issue(self, iid: str = "", **fields: Any) -> str:
        """Revise a THIS-ROUND issue in place; returns a message or an error.

        Only the reporting fields are revisable. A parent-round issue (``judge_fix``
        territory) is refused: the previous round's conclusion is frozen, and the
        only act available on it is a fix verdict. ``issue_key`` may be re-set ONLY
        while it still holds the ``other.new`` escape hatch (a mistyped key must be
        repairable; a planner-owned/evaluator-owned key is a settled identity).
        """
        # `issue_id` may also arrive INSIDE the field bag (a caller spreading a
        # dict); it is framework-owned, so it is captured and refused rather than
        # shadowing the target.
        attempted_id = fields.pop("issue_id", None)
        issue_id = str(iid or attempted_id or "")
        it = self.find_issue(issue_id)
        if it is None:
            return (f"Error: unknown issue_id '{issue_id}'; this round has: "
                    f"{self._issue_ids()}")
        if it.get("retracted"):
            return (f"Error: issue '{issue_id}' was retracted; it cannot be amended "
                    f"(re-report it as a new issue if the finding is real).")
        applied: Dict[str, Any] = {}
        skipped: List[str] = []
        if attempted_id is not None and str(attempted_id) != issue_id:
            skipped.append("issue_id (framework-owned)")
        for k, v in (fields or {}).items():
            if k in _AMENDABLE_FIELDS:
                if v is not None:
                    applied[k] = v
                continue
            if k == "issue_key":
                from gan.framework.issue_keys import (is_applicable,
                                                     keys_for_domain,
                                                     normalize_issue_key,
                                                     validate_issue_key)
                if str(it.get("issue_key")) != "other.new":
                    skipped.append(f"issue_key (only re-settable from 'other.new', "
                                   f"current '{it.get('issue_key')}')")
                    continue
                err = validate_issue_key(v)
                if err:
                    skipped.append(f"issue_key ({err})")
                    continue
                # Domain scope (gan/framework/issue_keys.py): re-keying is a
                # DELIBERATE act, so a key that does not exist in this domain is
                # REFUSED with a reason (the tool result names the applicable
                # ones) rather than silently coerced back to the escape hatch.
                # An UNSTAMPED context (no resolved domain) applies no gate, so
                # a legacy/in-process session behaves exactly as before.
                _domain = getattr(self, "issue_domain", None)
                _contract = getattr(self, "issue_contract", None)
                if _domain and not is_applicable(v, _domain, _contract):
                    skipped.append(
                        f"issue_key ('{str(v).strip()}' cannot be decided in "
                        f"domain '{_domain}'; applicable: "
                        f"{', '.join(keys_for_domain(_domain, _contract))})")
                    continue
                applied["issue_key"] = normalize_issue_key(v)
                continue
            if k in ("issue_id", "retracted", "retract_reason"):
                skipped.append(f"{k} (framework-owned)")
                continue
            if v is not None:
                skipped.append(f"{k} (not an amendable field)")
        if not applied:
            return (f"Error: nothing amended on '{issue_id}'; amendable fields: "
                    f"{', '.join(_AMENDABLE_FIELDS)} (+ issue_key while 'other.new'). "
                    f"Refused: {'; '.join(skipped) if skipped else 'none given'}")
        it.update(applied)
        it["amended"] = int(it.get("amended") or 0) + 1
        msg = f"issue '{issue_id}' amended: {', '.join(sorted(applied))}"
        if skipped:
            msg += f"; refused: {'; '.join(skipped)}"
        return msg

    def retract_issue(self, issue_id: str, reason: str) -> str:
        """Withdraw a THIS-ROUND issue (a self-admitted false report).

        Retraction is pre-delivery by construction: it happens inside
        ``evaluate()`` whereas the planner only ever sees `make_feedback`'s
        output, so a retracted issue is never delivered, never judged and never
        folded as "raised" — its trace lives in ``eval.json`` and (optional) in
        the issue ledger's ``retracted`` counter. Idempotent.
        """
        it = self.find_issue(issue_id)
        if it is None:
            return (f"Error: unknown issue_id '{issue_id}'; this round has: "
                    f"{self._issue_ids()}")
        why = str(reason or "").strip()
        if len(why) < RETRACT_REASON_MIN_CHARS:
            return (f"Error: a retraction needs a reason of at least "
                    f"{RETRACT_REASON_MIN_CHARS} characters (got {len(why)}).")
        if it.get("retracted"):
            return f"issue '{issue_id}' was already retracted"
        it["retracted"] = True
        it["retract_reason"] = why
        return f"issue '{issue_id}' retracted (it will not be delivered to the planner)"
    def add_challenge(self, challenge: Dict[str, Any]) -> None:
        self.challenges.append(dict(challenge))


    def configure_challenges(self, *, domain: Optional[str], allowed_qids,
                             max_k: int, blind_only: bool) -> None:
        self._challenge_domain = str(domain or "")
        self._challenge_allowed_qids = frozenset(
            str(qid) for qid in (allowed_qids or []))
        self._challenge_max_k = int(max_k)
        self._challenge_blind_only = bool(blind_only)

    def challenge_config(self) -> Dict[str, Any]:
        return {
            "domain": getattr(self, "_challenge_domain", ""),
            "allowed_qids": getattr(self, "_challenge_allowed_qids", frozenset()),
            "max_k": getattr(self, "_challenge_max_k", 0),
            "blind_only": getattr(self, "_challenge_blind_only", False),
        }


def set_eval_context(ctx: EvalContext):
    return _EVAL_CTX.set(ctx)


def get_eval_context() -> Optional[EvalContext]:
    return _EVAL_CTX.get()


def reset_eval_context(token) -> None:
    _EVAL_CTX.reset(token)


# ---------------------------------------------------------------------------
# Design session (target config for design operators)
# ---------------------------------------------------------------------------
_DESIGN_CTX: contextvars.ContextVar = contextvars.ContextVar("gan_design_ctx", default=None)


@dataclass
class DesignContext:
    role: str                      # "task" | "planner" | "evaluator"
    config: Dict[str, Any]
    node_id: Any = None
    records: List[Dict[str, Any]] = field(default_factory=list)
    # Framework-owned output contract (F4/C1), stamped by the CALLER (the
    # loop passes the derived contract into plan()); NOT a config key --
    # set_config can never write it. Shape: {"text": ..., "source": ...}.
    output_contract: Optional[Dict[str, Any]] = None

    def record(self, op: str, **detail: Any) -> None:
        """Append one structured record; the framework stamps ``target_role``.

        ``target_role`` is the design this session EDITS
        (``self.role``) -- not who edits it. It is written AFTER ``detail`` so a
        caller cannot shadow it, and it is framework-owned: no design operator can
        write ``ctx.role``. Stamping it here rather than at each call site makes it
        impossible to forget (every operator, including future ones, carries it)
        and impossible to spoof, while keeping the label tied to the same field
        that already decides which design file is written/validated -- so a wrong
        label would imply a wrong edit, which the registry resolution and the
        persist path already police.
        """
        self.records.append({"op": op, **detail, "target_role": self.role})


def set_design_context(ctx: DesignContext):
    return _DESIGN_CTX.set(ctx)


def get_design_context() -> Optional[DesignContext]:
    return _DESIGN_CTX.get()


def reset_design_context(token) -> None:
    _DESIGN_CTX.reset(token)


# ---------------------------------------------------------------------------
# Source-access session
# ---------------------------------------------------------------------------
_ACCESS_CTX: contextvars.ContextVar = contextvars.ContextVar("gan_access_ctx", default=None)


@dataclass
class AccessContext:
    broker: Any
    role: str
    node_id: Any
    # The session seat controls which write roots this role may use.  It is
    # explicit because role-wide access is too broad for plan/evaluate/self_improve,
    # and it is REQUIRED + validated below: role/seat are supplied by framework code
    # (never by the agent), so a missing or misspelled seat is a bug that must
    # surface loudly instead of silently widening access to the role's union.
    seat: str
    # Explicit set of task generations whose trajectory this session may read
    # (resolved by the loop; avoids relying on the node already being in the tree).
    trajectory_genids: List[Any] = field(default_factory=list)
    # The session's effective ``cost.cm_mode`` (docs/10 §11.5): governs ONLY
    # the presentation of read_trajectory/read_session_trajectory (structural
    # index vs full blob). Stamped by the loop from the session owner's OWN
    # design; it never widens the visible set — trajectory_genids above and
    # redaction stay the sole permission surface (选择只能缩小).
    session_cm_mode: Optional[str] = None
    # The set of outers whose OWN session files this seat may read (the
    # read_session_trajectory face). Declared by the framework exactly like
    # ``trajectory_genids`` above — never provided by the agent. ``None``
    # keeps the legacy behavior (current outer only, derived from the node
    # id); the self seat declares {O, O-1}. Presentation (``session_cm_mode``)
    # never widens this set, and redaction stays the sole content filter.
    session_outers: Optional[frozenset] = None
    # fix3 sandbox lifecycle flag: set False by the framework's
    # begin/end_session bracket (access.py); tools and the workspace face
    # consult it to refuse work on a closed session. Framework-owned,
    # never agent-provided.
    active: bool = True

    def __post_init__(self) -> None:
        from gan.framework.frozen import assert_seat
        self.seat = assert_seat(self.role, self.seat)


def set_access_context(broker, role: str, node_id: Any, trajectory_genids=None, *,
                       seat: str, session_cm_mode: Optional[str] = None,
                       session_outers=None):
    return _ACCESS_CTX.set(AccessContext(broker, role, node_id,
                                          seat=seat,
                                          trajectory_genids=list(trajectory_genids or []),
                                          session_cm_mode=session_cm_mode,
                                          session_outers=(frozenset(session_outers)
                                                          if session_outers is not None
                                                          else None)))


def get_access_context() -> Optional[AccessContext]:
    value = _ACCESS_CTX.get()
    return value if value is not None and value.active else None


def reset_access_context(token) -> None:
    value = _ACCESS_CTX.get()
    if value is not None:
        value.active = False
    _ACCESS_CTX.reset(token)


def illegal_seat_error(actx: Any, tool: str) -> Optional[str]:
    """Return an error string when ``actx`` has no usable session seat, else None.

    The tool-layer counterpart of ``frozen.assert_seat``: role/seat are set by
    framework code, so a missing/illegal seat is a framework bug.  Tools must not
    raise (that would abort the agent session), so they return this string and
    refuse -- never guessing a (necessarily wider) write surface.  A best-effort
    audit event is recorded so the bug is visible.
    """
    from gan.framework.frozen import legal_seats
    role = getattr(actx, "role", "") if actx is not None else ""
    seat = getattr(actx, "seat", "") if actx is not None else ""
    if str(seat or "") in legal_seats(role):
        return None
    broker = getattr(actx, "broker", None) if actx is not None else None
    if broker is not None:
        try:
            broker.log_event({"type": "illegal_session_seat", "tool": tool,
                              "role": role, "seat": seat})
        except Exception:  # audit must never break the tool
            pass
    return (f"Error: illegal session seat {seat!r} for role {role!r} "
            f"(framework bug; legal: {legal_seats(role) or 'unknown role'})")


def session_overlay_root():
    """The access session's workspace root when it carries a ``gan/`` overlay.

    A session edits a **workspace copy** of the paths it granted; the deep tools
    scan that copy workspace-first, so selection-time validation must see
    the same effective registry or the read side and the write side disagree.
    Returns the workspace root (``broker.src_dir``) when it exists and contains a
    ``gan/`` directory, else ``None`` -- callers pass it to
    ``load_registry_for_role(overlay_root=...)``.

    Every role's design may use the overlay: the task design is healed right
    before persist via ``task_execution.heal_design_slots``; role self-designs
    get the same treatment at the successful patch-exit heal, with the
    exhausted-exit healing still backlog (docs/7 section 6.1).
    """
    actx = get_access_context()
    if actx is None:
        return None
    broker = getattr(actx, "broker", None)
    if broker is None:
        return None
    try:
        src = broker.src_dir(actx.role, actx.node_id)
    except Exception:  # noqa: BLE001 -- a stub broker: no overlay, never a crash
        return None
    return src if (src and os.path.isdir(os.path.join(src, "gan"))) else None


def ablation_flags() -> Dict[str, bool]:
    """Read the run's B-group ablation flags from the access context's broker.

    Used by the DESIGN tool layer to enforce ``disable_shallow`` (B4: freeze the
    whole shallow surface) and ``shallow_prompt_only`` (B3: only prompt edits).
    ``deep_view_only`` (B2) and the full-deep freeze (B1/B3) are enforced at the
    broker grant layer, not here. Returns all-false when no access context /
    broker is present (framework plumbing, tests) -- never raise.
    """
    actx = get_access_context()
    broker = getattr(actx, "broker", None) if actx is not None else None
    return {
        "disable_shallow": bool(getattr(broker, "disable_shallow", False)),
        "shallow_prompt_only": bool(getattr(broker, "shallow_prompt_only", False)),
        "deep_view_only": bool(getattr(broker, "deep_view_only", False)),
    }


def design_limits() -> Dict[str, Any]:
    """Non-ablation DESIGN-WRITE limits carried by the access context's broker.

    ``prompt_rewrite_min_similarity`` (R2): below this CHARACTER-level similarity
    a prompt write replaces the whole text and is refused by
    ``set_prompt.prompt_rewrite_error``. ``0.0`` disables the gate.

    Read from the broker for the same reason as the ablation flags: a role
    session runs in a CHILD process and its design tools call back over IPC, so
    the value is mirrored onto ``_RemoteBroker`` (role_process broker_info). A
    flag that is not mirrored silently reads as its default in the child. Absent
    context/broker => 0.0 (gate off: framework plumbing, offline tests).
    """
    actx = get_access_context()
    broker = getattr(actx, "broker", None) if actx is not None else None
    def _num(name: str) -> float:
        try:
            return float(getattr(broker, name, 0.0) or 0.0)
        except (TypeError, ValueError):  # noqa: BLE001 -- a bad value must not break a tool
            return 0.0
    return {"prompt_rewrite_min_survival": max(0.0, min(1.0, _num("prompt_rewrite_min_survival"))),
            "prompt_rewrite_min_similarity": max(0.0, min(1.0, _num("prompt_rewrite_min_similarity"))),
            "prompt_rewrite_max_growth": max(0.0, _num("prompt_rewrite_max_growth"))}


def shallow_op_error(op_name: str, key: Optional[str] = None) -> Optional[str]:
    """Return an error string when a B-group ablation forbids this shallow op.

    ``disable_shallow`` (B4) freezes the WHOLE shallow surface; the design tools
    refuse before mutating. ``shallow_prompt_only`` (B3) allows only
    ``set_prompt`` / ``set_config(key=\"prompt\")`` and refuses everything else.
    Returns ``None`` when the op is allowed (no ablation, or a prompt op under
    B3). Read-only: never mutates state, never raises.
    """
    flags = ablation_flags()
    if flags["disable_shallow"]:
        return ("Error: shallow design operators are DISABLED this run "
                "(ablation.disable_shallow=true); only deep source access "
                "(request_source_access + edit_source) is available.")
    if flags["shallow_prompt_only"]:
        is_prompt = (op_name == "set_prompt") or (
            op_name == "set_config" and str(key or "") == "prompt")
        if not is_prompt:
            return ("Error: only prompt edits are allowed this run "
                    "(ablation.shallow_prompt_only=true); component selection "
                    "and other config keys are frozen.")
    return None


def challenge_config() -> Dict[str, Any]:
    """The run's challenge-authoring config, as seen from a role session.

    Read from the access context's broker for the SAME reason as the ablation
    flags: a role session lives in a child process and calls back over IPC, so a
    value that is not mirrored onto ``_RemoteBroker`` (``broker_info``) silently
    reads as its default. The default here is the SAFE one --
    ``enabled=False`` -- so a missing mirror disables authoring instead of
    enabling a half-wired path.

    Returned keys:
    ``enabled`` (bool), ``domain`` (str|null), ``max_k`` (int),
    ``authorable`` (bool: the domain can actually be adjudicated + materialized),
    ``reason`` (why not, when ``authorable`` is false).
    """
    actx = get_access_context()
    broker = getattr(actx, "broker", None) if actx is not None else None
    raw = getattr(broker, "challenge", None) if broker is not None else None
    cfg = dict(raw) if isinstance(raw, dict) else {}
    try:
        max_k = int(cfg.get("max_k") or 0)
    except (TypeError, ValueError):
        max_k = 0

    def _int(value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    def _list(name: str) -> List[str]:
        value = cfg.get(name)
        if not isinstance(value, (list, tuple)):
            return []
        return [str(v) for v in value if str(v)]
    def _citable(raw: Any) -> Dict[str, Dict[str, int]]:
        if not isinstance(raw, dict):
            return {}
        out: Dict[str, Dict[str, int]] = {}
        for cls, fams in raw.items():
            if not isinstance(fams, dict):
                continue
            row = {}
            for fam, hits in fams.items():
                try:
                    row[str(fam)] = int(hits)
                except (TypeError, ValueError):
                    continue
            out[str(cls)] = row
        return out
    return {
        "enabled": bool(cfg.get("enabled")),
        "domain": (None if cfg.get("domain") in (None, "") else str(cfg.get("domain"))),
        "max_k": max(0, max_k),
        "authorable": bool(cfg.get("authorable")),
        "reason": str(cfg.get("reason") or ""),
        # Closed vocabularies, computed worker-side (where the domain package IS
        # importable) and mirrored here. Empty means "not wired" -- a caller must
        # treat that as "refuse", never as "anything goes": the first real round
        # fail-OPENED exactly that way.
        "defect_classes": _list("defect_classes"),
        "families": _list("families"),
        # THIS generation's citable table: ``{defect_class: {family: hits}}``.
        # Recomputed by the loop before every evaluate session, because what is
        # citable is a property of the round, not of the run. Missing/empty = no
        # family currently shows an adjudicable defect (do NOT challenge).
        "citable": _citable(cfg.get("citable")),
        "citable_genid": str(cfg.get("citable_genid") or ""),
        # Compliance record for the AUTHOR (docs/21 §16): how many rounds so far
        # published something citable and still produced no admitted challenge.
        # It is a rule, not a score -- the note tells the author its own record;
        # it does NOT move fitness.
        "authoring_missed": max(0, _int(cfg.get("authoring_missed"))),
        "authoring_rounds": max(0, _int(cfg.get("authoring_rounds"))),
    }
