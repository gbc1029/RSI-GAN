"""Mechanical per-issue truth checkers (FRAMEWORK, frozen).

Why this module exists
----------------------
``verdict_stability`` used to compare the WHOLE outer's verdict vector against
ONE shared bit ("did this outer's mean score rise above the parent's?"). Two
consequences, both measured on the 2026-10 pilot:

* an honest evaluator scored 0.0 -- in A1 (``disable_planner``) nothing can fix
  an issue, so "not fixed" was the CORRECT answer for 19 of 20 verdicts, yet the
  score rose anyway (the task agent improved itself), so every ``false`` counted
  as a miss;
* the verdict was unverifiable in principle: the evaluator never made the claim
  the metric checked.

The replacement asks one question PER ISSUE: was the defect the evaluator named
actually gone in the child, and actually present in the parent? That truth comes
from here -- a pure function of data the framework already records on the node
(``report_summary``, ``toolset_report``, ``harness_rc``, ``cost_tokens``) or in
the archived task trajectory (its stop records), never from a model's opinion.

The binding is by ``issue_key`` (the closed vocabulary in
``gan/framework/issue_keys.py``), NOT by a predicate the evaluator writes. That
is deliberate: a model-authored predicate is a second thing the model can
optimise, and "which defect is this" is already fully determined by the key.

Three states, not two
---------------------
``PRESENT`` / ``ABSENT`` / ``UNKNOWN``. ``UNKNOWN`` means "this checker cannot
decide with the data at hand" and is EXCLUDED from the metric -- missing
evidence must never be scored as a miss (the same ruling that keeps a missing
``calibration_error`` neutral in ``F_e``).

``pair_truth`` returns ``None`` (not ``False``) whenever the pair is not
verifiable, and flags ``unsupported`` separately when the defect was ALREADY
absent in the parent -- i.e. the issue was raised about something that did not
exist. That case must not pay out a free "correct: not fixed" hit.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

STATE_PRESENT = "present"
STATE_ABSENT = "absent"
STATE_UNKNOWN = "unknown"

# Defaults; the loop passes ``issues.check.*`` overrides through ``params``.
DEFAULT_PARAMS: Dict[str, float] = {
    "cost_ratio": 1.5,        # cost_tokens / token_budget_per_gen
    # Single predicted label's share of the run. Calibrated on the 2026-10 pilot:
    # the runs where the evaluator correctly reported leniency sat at 0.67-0.70
    # accept against a 0.50 ground-truth share, so 0.75 read a REAL bias as
    # "no defect" (and charged the evaluator with a fabricated issue).
    "bias_share": 0.65,
    "constant_share": 0.99,   # "the same label for every sample"
    # Minimum samples before a DISTRIBUTION claim is decidable. n=2 admits only
    # {0, 0.5, 1}, where an "accept share" or a "tilt reversal" is pure noise
    # (standard error ~0.35 vs ~0.09 at n=30).
    "min_samples": 10,
    # Same idea for `policy.constant-output`, with a lower bar: "every sample got
    # the same label" is EXACT about the recorded rows but still an inference
    # about the POLICY (a balanced 2-sample run is all-accept by chance 25% of the
    # time, 1.6% at n=6). Set to 0 to disable.
    "constant_min_samples": 6,
    # ``process.repeat-loop``: consecutive identical (tool, input, output) calls
    # before repetition means "no new information". The run's OWN
    # ``loop.tool_repeat_limit`` wins whenever it is > 1 (the checker must never
    # contradict the policy the session ran under); this value is the fallback
    # for a run whose breaker is disabled.
    "repeat_min": 3,
    # ``policy.under-discrimination``: how far above the no-information baseline
    # "clearly better than chance" starts, and the z of the confidence bounds.
    # The bound (not a bare threshold) is what keeps the checker from deciding
    # inside the noise band -- the same ruling that made ``min_samples`` exist.
    "discrimination_margin": 0.05,
    "discrimination_z": 1.28,     # one-sided 90%
}

_INFRA_REASONS = frozenset({
    "harness_failed", "no_report", "evaluator_failed", "planner_failed",
    "task_runner_failed", "task_runner_none",
})


@dataclass(frozen=True)
class Check:
    """One checker's verdict for one generation."""
    state: str
    metric: Any = None
    detail: str = ""

    @property
    def known(self) -> bool:
        return self.state != STATE_UNKNOWN


def _unknown(detail: str = "") -> Check:
    return Check(STATE_UNKNOWN, None, detail)


def _flag(value: bool, metric: Any, detail: str) -> Check:
    return Check(STATE_PRESENT if value else STATE_ABSENT, metric, detail)


# ---------------------------------------------------------------------------
# facts
# ---------------------------------------------------------------------------
def generation_facts(node: Any) -> Dict[str, Any]:
    """The measurable slice of one generation's node (never raises)."""
    meta = getattr(node, "meta", None) or {}
    value = getattr(node, "value", None)
    return {
        "genid": getattr(node, "genid", None),
        "score": getattr(value, "score", None),
        "score_status": (getattr(value, "score_status", None)
                         or meta.get("score_status")),
        "cost_tokens": getattr(value, "cost_tokens", None),
        "cost_wallclock_s": getattr(value, "cost_wallclock_s", None),
        "report_summary": dict(meta.get("report_summary") or {}),
        "harness_rc": meta.get("harness_rc"),
        "invalid_reason": meta.get("invalid_reason"),
        "toolset_report": meta.get("toolset_report"),
        # Grant health of the generation's outer (stamped by the loop from the
        # broker's audit): True = at least one granted path was NOT readable in
        # the workspace, False = every grant verified readable, None = no grant
        # happened (or the audit predates the self-check) -> undecidable.
        "grant_unreadable": None,
        # Stop records the TASK CHILD wrote into its own trajectory (stamped by
        # the loop, which is the only owner of the archive): ``{scanned, kinds,
        # tool_calls, path}``. ``None`` = no archive for this generation ->
        # undecidable, never "the session ended normally".
        "stop": None,
    }


def _share(dist: Any, label: str) -> Optional[float]:
    if not isinstance(dist, dict):
        return None
    v = dist.get(label)
    return float(v) if isinstance(v, (int, float)) else None


def _single_label(dist: Any, tol: float = 0.99) -> Optional[bool]:
    """True when one label covers (almost) the whole distribution."""
    if not isinstance(dist, dict) or not dist:
        return None
    vals = [float(v) for v in dist.values() if isinstance(v, (int, float))]
    if not vals:
        return None
    return max(vals) >= tol


# ---------------------------------------------------------------------------
# checkers (key -> facts -> Check)
# ---------------------------------------------------------------------------
def _chk_cost_tokens(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    budget = facts.get("token_budget_per_gen")
    cost = facts.get("cost_tokens")
    if cost is None or not isinstance(budget, (int, float)) or budget <= 0:
        return _unknown("no cost_tokens or no token_budget_per_gen")
    ratio = float(cost) / float(budget)
    limit = float(p.get("cost_ratio", DEFAULT_PARAMS["cost_ratio"]))
    return _flag(ratio > limit, round(ratio, 3),
                 f"{int(cost)} tokens = {ratio:.2f}x the {int(budget)} budget "
                 f"(limit {limit})")


# Stop records the TASK child writes into its own trajectory when the framework
# ends the session before the model was done (``agent/llm_withtools._emit``,
# archived by ``trajectory.collect`` under ``outer_<O>/<genid>/task.jsonl``).
# Only the CAP family decides ``cost.truncation``: both records name a budget
# being exhausted, which is what the key says. ``tool_repeat_break`` is
# deliberately NOT here -- it is a REPETITION breaker, i.e. the mechanical
# definition of ``process.dead-end``, and counting it as truncation would alias
# one key onto another key's fact (and it is the common one: 65 events across
# 33 of 79 measured generations, while ``token_budget_stop`` fired 0 times).
CAP_STOPS = ("token_budget_stop", "tool_budget_stop")
ALL_STOPS = CAP_STOPS + ("tool_repeat_break",)


def _chk_cost_truncation(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """Did a budget / tool-call CAP end this generation's task session?

    The fact is the child trajectory's own stop record -- NOT the delivery
    coverage, which the old criterion used and which measures something else
    entirely (``evaluated_coverage < 1`` is now ``delivery.incomplete``,
    docs/20 §6.16: the old rule called a fully-delivered-but-ungradeable run
    "budget exhausted" and missed every real cap that still answered).

    ``UNKNOWN`` when no trajectory was archived for the generation: a missing
    archive is undecidable, never "the run ended on its own".
    """
    stop = facts.get("stop")
    if not isinstance(stop, dict) or not stop.get("scanned"):
        return _unknown("no archived task trajectory for this generation")
    kinds = tuple(str(k) for k in (stop.get("kinds") or []))
    hits = tuple(k for k in kinds if k in CAP_STOPS)
    metric = {"stops": list(kinds), "tool_calls": stop.get("tool_calls")}
    if hits:
        return Check(STATE_PRESENT, metric,
                     f"task session ended by a framework cap: {', '.join(hits)} "
                     f"(tool_calls={stop.get('tool_calls')})")
    return Check(STATE_ABSENT, metric,
                 "task session ended on its own (no budget/tool-call cap record)")


def _chk_delivery_incomplete(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """Did every question produce a GRADEABLE answer?

    Reads ``evaluated_coverage`` (graded / questions_total) and reports the
    explicit counts alongside it. ``sample_n_completed`` is a different caliber
    (rows that came back at all) and is never compared against
    ``sample_n_requested`` (the requested SAMPLE COUNT), so neither is used as
    the denominator here -- the ratio is the only cross-caliber statement.
    ``UNKNOWN`` when the report recorded neither.
    """
    rs = facts["report_summary"]
    cov = rs.get("evaluated_coverage")
    metric = {"requested": rs.get("questions_total"),
              "completed": rs.get("sample_n_completed"),
              "evaluated": rs.get("sample_n_evaluated")}
    if not isinstance(cov, (int, float)):
        return _unknown("no evaluated_coverage")
    return _flag(float(cov) < 1.0, metric,
                 f"evaluated_coverage={cov} (some questions produced no "
                 f"usable prediction)")


def _chk_repeat_loop(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """Did this session get stuck repeating one call (no new information)?

    The defect is a STATE of one session, so this stays a single-generation
    checker (docs/20 §6.17). Two sufficient signals, in trust order:

    * the framework's own breaker record (``tool_repeat_break``) -- it already
      decided, and it carries no redactable text;
    * the recomputed ``max_repeat`` from the archived rows -- same fingerprint,
      measurable even where the breaker is disabled.

    The threshold is the run's OWN ``loop.tool_repeat_limit`` when it is > 1,
    falling back to ``repeat_min`` (a disabled breaker must not make the fact
    undecidable). ``UNKNOWN`` when nothing was archived, or when the archive
    holds no records at all (a pipeline gap, not a clean session).
    """
    stop = facts.get("stop")
    if not isinstance(stop, dict) or not stop.get("scanned"):
        return _unknown("no archived task trajectory for this generation")
    if not stop.get("records"):
        return _unknown("the archived trajectory holds no records")
    limit = stop.get("repeat_limit")
    need = (int(limit) if isinstance(limit, (int, float)) and int(limit) > 1
            else int(p.get("repeat_min", DEFAULT_PARAMS["repeat_min"])))
    need = max(2, need)
    kinds = tuple(str(k) for k in (stop.get("kinds") or []))
    max_repeat = int(stop.get("max_repeat") or 0)
    metric = {"max_repeat": max_repeat, "threshold": need,
              "tool_calls": stop.get("tool_calls"),
              "breaker_fired": "tool_repeat_break" in kinds,
              "pairs": stop.get("repeat_pairs")}
    if "tool_repeat_break" in kinds:
        return Check(STATE_PRESENT, metric,
                     f"the anti-thrash breaker ended the session after {need} "
                     f"identical call(s)")
    if max_repeat >= need:
        return Check(STATE_PRESENT, metric,
                     f"{max_repeat} consecutive identical tool calls "
                     f"(threshold {need})")
    return Check(STATE_ABSENT, metric,
                 f"no repeated call reached the {need}-call threshold "
                 f"(max {max_repeat} consecutive)")


def _wilson(p_hat: float, n: int, z: float) -> Tuple[float, float]:
    """Wilson score interval for a proportion (stdlib only, no normal CDF)."""
    if n <= 0:
        return (0.0, 1.0)
    p_hat = min(max(float(p_hat), 0.0), 1.0)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    half = (z * math.sqrt(p_hat * (1.0 - p_hat) / n + z2 / (4.0 * n * n))
            / denom)
    return (max(0.0, center - half), min(1.0, center + half))


def _chk_under_discrimination(facts: Dict[str, Any],
                              p: Dict[str, float]) -> Check:
    """Do the verdicts carry NO information about quality (docs/20 §6.21)?

    The claim is statistical, not about the input's content: agreement with the
    truth is no better than the no-information baseline (``random_guess_accuracy``
    = ``sum(p_gt**2)``) although the labels DO vary. Three guards keep it away
    from its neighbours, and one keeps it honest about sample size:

    * a single predicted label -> UNKNOWN; that shape is
      ``policy.constant-output``'s (no double verification);
    * a degenerate ground truth (one label, chance == 1.0) -> UNKNOWN, because
      then "no better than chance" is vacuous (a perfect constant rule would
      satisfy it);
    * ``n < min_samples`` -> UNKNOWN: at n=2 the shares are {0, ½, 1} and both
      the accuracy and the baseline are noise (the ruling behind `min_samples`);
    * the decision uses CONFIDENCE BOUNDS, not a bare threshold: PRESENT only
      when the whole interval still sits at/below ``chance + margin``, ABSENT
      only when it sits above, and the straddling middle stays UNKNOWN. Forcing
      a verdict there would be the exact mistake the deleted paired criterion
      made.

    Domains without ``random_guess_accuracy`` (polyglot, the freeform ones)
    answer UNKNOWN: the fact does not exist, and that is not a scope rule.
    """
    rs = facts["report_summary"]
    acc = rs.get("overall_accuracy")
    chance = rs.get("random_guess_accuracy")
    if not isinstance(acc, (int, float)) or not isinstance(chance, (int, float)):
        return _unknown("no overall_accuracy / random_guess_accuracy")
    n = _n_evaluated(facts)
    if n is None:
        return _unknown("no sample_n_evaluated")
    need = int(p.get("min_samples", DEFAULT_PARAMS["min_samples"]))
    if n < need:
        return _unknown(f"only {n} valid sample(s) (< min_samples {need}): an "
                        f"accuracy-vs-chance claim is not decidable")
    ld = rs.get("label_distribution") or {}
    if _single_label(ld.get("prediction")):
        return _unknown("the predicted labels do not vary: that shape is "
                        "policy.constant-output")
    if _single_label(ld.get("ground_truth")) or float(chance) >= 0.999:
        return _unknown("degenerate ground truth (one label -> chance 1.0): "
                        "'no better than chance' says nothing")
    margin = float(p.get("discrimination_margin",
                         DEFAULT_PARAMS["discrimination_margin"]))
    z = float(p.get("discrimination_z", DEFAULT_PARAMS["discrimination_z"]))
    lo, hi = _wilson(float(acc), n, z)
    bar = float(chance) + margin
    metric = {"accuracy": round(float(acc), 3),
              "chance": round(float(chance), 3),
              "excess": round(float(acc) - float(chance), 3),
              "n": n, "bounds": [round(lo, 3), round(hi, 3)],
              "bar": round(bar, 3)}
    if hi <= bar:
        return Check(STATE_PRESENT, metric,
                     f"accuracy {acc:.2f} vs chance {chance:.2f} (+{margin}): "
                     f"90% bounds [{lo:.2f}, {hi:.2f}] stay at/below {bar:.2f} -> "
                     f"the verdicts carry no separating power")
    if lo >= bar:
        return Check(STATE_ABSENT, metric,
                     f"accuracy {acc:.2f} vs chance {chance:.2f} (+{margin}): "
                     f"90% bounds [{lo:.2f}, {hi:.2f}] clear {bar:.2f} -> the "
                     f"verdicts do discriminate")
    return _unknown(f"inconclusive: accuracy {acc:.2f} with 90% bounds "
                    f"[{lo:.2f}, {hi:.2f}] straddles {bar:.2f}")


def _chk_harness_infra(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    rc = facts.get("harness_rc")
    reason = facts.get("invalid_reason")
    if rc is None and reason is None:
        return _unknown("no harness_rc / invalid_reason")
    bad = (isinstance(rc, int) and rc != 0) or (reason in _INFRA_REASONS)
    return _flag(bad, rc, f"harness_rc={rc} invalid_reason={reason}")


def _chk_contract_violation(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """Did the submission come back in something other than the declared form?

    ONE universal key, per-FAMILY fact (docs/20 §6.19) -- the checker dispatches
    on the facts it finds, never on a domain name:

    * label domain  -> ``contract_ok`` (a prediction outside ``allowed_labels``);
    * patch delivery -> ``delivery_audit``: rows that came back non-empty but are
      NOT a unified diff ("the delivery chain turned a workspace into prose");
    * freeform domain -> neither fact exists -> ``UNKNOWN``. Their only form-ish
      fact is emptiness, which is ``delivery.incomplete``.

    It deliberately does NOT read ``solution_patch_summary.rejected``: a refused
    patch is dispatched as nothing, so it also lowers ``evaluated_coverage`` and
    would make this key and ``delivery.incomplete`` the same claim twice. A patch
    that exists but cannot be used is a different defect (``delivery.patch-
    unusable``, candidate), not a form violation.

    The checker assigns NO blame: prose-instead-of-diff can be the agent's doing
    or the delivery chain's; attribution lives in the admission layer
    (``fault_owner``), exactly as for every other checker.
    """
    rs = facts["report_summary"]
    ok = rs.get("contract_ok")
    if isinstance(ok, bool):
        return _flag(not ok, {"contract_ok": ok}, f"contract_ok={ok}")
    audit = rs.get("delivery_audit")
    if isinstance(audit, dict) and not audit.get("missing"):
        nonempty, diff = audit.get("nonempty"), audit.get("diff")
        if isinstance(nonempty, int) and isinstance(diff, int):
            prose = nonempty - diff
            return _flag(prose > 0,
                         {"rows": audit.get("rows"), "nonempty": nonempty,
                          "diff": diff, "prose": prose},
                         f"{prose} of {nonempty} non-empty prediction(s) are not a "
                         f"diff (rows={audit.get('rows')})")
    return _unknown("no output-form fact for this domain")


def _n_evaluated(facts: Dict[str, Any]) -> Optional[int]:
    n = facts["report_summary"].get("sample_n_evaluated")
    return int(n) if isinstance(n, (int, float)) else None


def _too_few(facts: Dict[str, Any], p: Dict[str, float]) -> Optional[Check]:
    """A distribution claim needs enough samples to mean anything."""
    n = _n_evaluated(facts)
    need = int(p.get("min_samples", DEFAULT_PARAMS["min_samples"]))
    if n is None:
        return _unknown("no sample_n_evaluated")
    if n < need:
        return _unknown(f"only {n} valid sample(s) (< min_samples {need}): "
                        f"a distribution claim is not decidable")
    return None


def _bias(facts: Dict[str, Any], p: Dict[str, float], label: str) -> Check:
    too_few = _too_few(facts, p)
    if too_few is not None:
        return too_few
    dist = (facts["report_summary"].get("label_distribution") or {}).get("prediction")
    share = _share(dist, label)
    if share is None:
        return _unknown("no prediction label distribution")
    limit = float(p.get("bias_share", DEFAULT_PARAMS["bias_share"]))
    return _flag(share >= limit, round(share, 3),
                 f"{label} share={share:.2f} of {_n_evaluated(facts)} samples "
                 f"(limit {limit})")


def _chk_constant_output(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    ld = facts["report_summary"].get("label_distribution") or {}
    pred, gt = ld.get("prediction"), ld.get("ground_truth")
    tol = float(p.get("constant_share", DEFAULT_PARAMS["constant_share"]))
    flat_pred = _single_label(pred, tol)
    if flat_pred is None:
        return _unknown("no prediction distribution")
    if not flat_pred:
        return Check(STATE_ABSENT, None, "prediction labels vary")
    # A single prediction label over a single ground-truth label is not
    # degenerate behaviour -- the task itself has one answer.
    if _single_label(gt, tol):
        return Check(STATE_ABSENT, None, "flat prediction, but the labels are flat too")
    # Flatness is EXACT for the recorded rows, but "the policy always answers X"
    # is an inference: two identical predictions happen by chance half the time
    # on a balanced set. A lower bar than the distribution check (flatness needs
    # far less data than a share estimate) but still a bar.
    n = _n_evaluated(facts)
    need = int(p.get("constant_min_samples", DEFAULT_PARAMS["constant_min_samples"]))
    if need > 0:
        if n is None:
            return _unknown("no sample_n_evaluated")
        if n < need:
            return _unknown(f"only {n} valid sample(s) (< constant_min_samples "
                            f"{need}): 'always the same label' is not yet evidence "
                            f"of a collapsed policy")
    return Check(STATE_PRESENT, True, f"one predicted label for {n} sample(s)")


def _chk_grant_broken(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """A granted source path was not readable in the role workspace.

    Reads the grant-time self-check the broker stamps on every grant record
    (``unreadable``). ``None`` means no grant happened for this outer, or the
    audit record predates the self-check -- undecidable, never "absent".
    """
    flag = facts.get("grant_unreadable")
    if flag is None:
        return _unknown("no grant self-check for this outer")
    return _flag(bool(flag), flag,
                 "a granted path was unreadable in the workspace" if flag
                 else "every granted path was readable")


# Pair checkers: a defect that is only DEFINED for a (parent, child) pair, so a
# single generation cannot decide it.
#
# NO key uses this today. ``policy.overcorrection`` was the only one and its
# criterion was DELETED (docs/20 §6.15): it required a binary decision rule
# (hence the old paper_review-only scope), it needed n>=10 on BOTH sides so the
# measured n=2 runs never got a verdict, and ``pair_truth`` hard-codes the
# parent state to PRESENT -- so ``unsupported`` could never fire and a
# fabricated claim paid out a free "not fixed" hit.
#
# The branch is KEPT on purpose: a transition-defined defect cannot be
# expressed by a single-generation checker, and it is pinned by a synthetic
# entry in ``test_issue_vocabulary`` (K1-K4). BEFORE adding a real entry here,
# fix those two defects: the parent state must be MEASURED, and a decidable
# criterion needs paired question ids + ``accuracy_by_ground_truth`` projected
# into ``report_summary`` (both blind-protocol sensitive -> they must also join
# ``trajectory._SENSITIVE``).
_PAIR_CHECKERS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any],
                                    Dict[str, float]], Check]] = {}


_CHECKERS = {
    "cost.tokens": _chk_cost_tokens,
    "cost.truncation": _chk_cost_truncation,
    "harness.infra": _chk_harness_infra,
    "delivery.contract-violation": _chk_contract_violation,
    "access.grant-broken": _chk_grant_broken,
    "policy.accept-bias": lambda f, p: _bias(f, p, "accept"),
    "policy.reject-bias": lambda f, p: _bias(f, p, "reject"),
    "policy.constant-output": _chk_constant_output,
    "policy.under-discrimination": _chk_under_discrimination,
    "delivery.incomplete": _chk_delivery_incomplete,
    "process.repeat-loop": _chk_repeat_loop,
}


def has_checker(key: object) -> bool:
    k = str(key or "")
    return k in _CHECKERS or k in _PAIR_CHECKERS


def checked_keys() -> Tuple[str, ...]:
    return tuple(_CHECKERS) + tuple(_PAIR_CHECKERS)


def check(key: object, facts: Dict[str, Any],
          params: Optional[Dict[str, float]] = None) -> Check:
    """Evaluate one key against one generation's facts (``UNKNOWN`` if none).

    A pair checker cannot decide anything from one side, so calling it here
    returns ``UNKNOWN`` -- ``pair_truth`` is the only correct entry for it.
    """
    k = str(key or "")
    fn = _CHECKERS.get(k)
    if fn is None:
        if k in _PAIR_CHECKERS:
            return _unknown("pair-only checker: needs the parent AND child facts")
        return _unknown("no checker for this issue_key")
    try:
        return fn(facts or {}, {**DEFAULT_PARAMS, **(params or {})})
    except Exception as e:  # noqa: BLE001 -- a checker must never break a round
        return _unknown(f"checker error: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# pairing (the truth the metric consumes)
# ---------------------------------------------------------------------------
def pair_truth(key: object, parent_facts: Optional[Dict[str, Any]],
               child_facts: Optional[Dict[str, Any]],
               params: Optional[Dict[str, float]] = None
               ) -> Tuple[Optional[bool], str, str, bool]:
    """``(truth_fixed, parent_state, child_state, unsupported)``.

    ``truth_fixed`` is ``None`` when the pair cannot be verified:
    no checker for the key, either side ``UNKNOWN``, or the defect was already
    absent in the parent (``unsupported`` -- the issue was raised about
    something that did not exist, so it must not pay out a free "not fixed").
    """
    if not has_checker(key):
        return None, STATE_UNKNOWN, STATE_UNKNOWN, False
    k = str(key or "")
    resolved = {**DEFAULT_PARAMS, **(params or {})}
    pair_fn = _PAIR_CHECKERS.get(k)
    if pair_fn is not None:
        try:
            res = pair_fn(parent_facts or {}, child_facts or {}, resolved)
        except Exception as e:  # noqa: BLE001
            return None, STATE_UNKNOWN, STATE_UNKNOWN, False
        if not res.known:
            return None, STATE_UNKNOWN, STATE_UNKNOWN, False
        # Pair checkers define the defect AS the transition, so a "present"
        # result already means "the child is in the bad state and the parent was
        # not": the issue is fixed exactly when the child is ABSENT.
        return (res.state == STATE_ABSENT), STATE_PRESENT, res.state, False
    before = check(k, parent_facts or {}, params)
    after = check(k, child_facts or {}, params)
    if not before.known or not after.known:
        return None, before.state, after.state, False
    if before.state == STATE_ABSENT:
        return None, before.state, after.state, True
    return (after.state == STATE_ABSENT), before.state, after.state, False
