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
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

STATE_PRESENT = "present"
STATE_ABSENT = "absent"
STATE_UNKNOWN = "unknown"

# Defaults; the loop passes ``issues.check.*`` overrides through ``params``.
DEFAULT_PARAMS: Dict[str, float] = {
    # NOTE: there is no ``cost_ratio`` any more -- the absolute-spend criterion
    # for ``cost.tokens`` was DELETED (docs/20 §6.23) and that key is now
    # judgement-only. What replaced it is ``cost.concentration`` below: a
    # SELF-REFERENTIAL measurement (share of this run's own spend), so it needs
    # no reference line at all -- which is exactly the defect the old criterion
    # had (its "reference" was stated three different ways in one run).
    #
    # ``cost.concentration``: one question's share of the run's tokens, and how
    # far above the MEDIAN question that is. Both are needed: a 5-question run
    # where one question takes 51% is only 2.7x the median (ordinary difficulty
    # spread), while the same 59% in a 16-question run is ~19x the median. The
    # minimum question count keeps a 2-3 question run from turning "it was the
    # hard one" into a defect.
    "concentration_share": 0.50,
    "concentration_ratio": 5.0,
    "concentration_min_questions": 6,
    # ``policy.{accept,reject}-bias``: a FLOOR on the single predicted label's
    # share, never the whole criterion (see ``_bias``). Calibrated on the 2026-10
    # pilot: the runs where the evaluator correctly reported leniency sat at
    # 0.67-0.70 accept against a 0.50 ground-truth share, so 0.75 read a REAL
    # bias as "no defect" (and charged the evaluator with a fabricated issue).
    "bias_share": 0.65,
    # ... and the TRUTH-RELATIVE half: the prediction must also exceed the
    # label's actual share by this much. 0.15 == ``bias_share - 0.5`` ON PURPOSE:
    # on a balanced label set the two terms coincide, so the calibration above is
    # preserved point for point and this term only bites where the truth is
    # skewed (an 80%-accept subset is not "lenient" for predicting 80% accept).
    "bias_margin": 0.15,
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
    # `process.dead-end` (the balrog/step-based analogue of a spinning policy).
    # Signal 1 -- `zero_displacement_share`: the episode never left its starting
    # neighbourhood. CALIBRATED on the 2026-11-11 six-generation A0 round (same
    # frozen plan), whose per-generation zero_displacement_share was
    #   gen0 (0.60) gens1-2 (0.70/0.90)   <- dead end
    #   gens3-4 (0.20/0.10)              <- moving, solved 6/10, 5/10
    #   gen5   (0.10)                    <- moved but wasted its steps
    # 0.5 sits between the two clusters with margin on both sides.
    #
    # Signal 2 was `obs_repeat_step_share >= 0.35` and it was WRONG IN SIGN
    # (REMOVED 2026-11-17, docs/20). It counts steps whose action changed nothing
    # observable, and the state key contains the FACING: a turning step always
    # changes it, so the spinning generation scored 5.4% while a healthy agent
    # that keeps trying and failing scored 36-53%. Measured over 31 archived
    # generations: it fired on 12/12 generations of the BEST arm and 0/8 of the
    # full arm. The replacement counts CYCLES instead -- the share of episodes
    # whose steps mostly revisit a (state, action) pair already tried earlier in
    # the same episode -- which a 4-step rotation hits on every lap (A0 gen8:
    # 70% of its episodes degenerate) and a genuine attempt never does (A1:
    # 0-20%).
    #
    # 0.40 is calibrated on TWO independent samples: the archived 3-arm round
    # (A1 max 20%, A0 gen4/gen8 70%, A2 gen9/gen10 60%) and the stage-2 fresh-plan
    # A1 run (3 generations, exactly 20% each). That is a 2x margin below the
    # worst dead generation and 2x above the healthy ceiling -- and the
    # calibration run used data the rule was NOT written on (docs/20 §8).
    "dead_end_share": 0.5,
    "dead_end_revisit_share": 0.4,
    # A single episode counts as cycle-degenerate when this share of its steps
    # revisit an already-tried (state, action) pair. Owned by the HARNESS
    # (`domains/balrog/utils.py DEGENERATE_REVISIT_SHARE`) and mirrored here for
    # the metric display only -- changing it here does NOT change the report.
    "degenerate_revisit_share": 0.8,
    # Traced episodes needed before a share claim is decidable (aborted episodes
    # carry no trace, so the denominator is smaller than the episode count).
    "behavior_min_episodes": 4,
    # `process.missing-record` (2026-11-26, was `process.observability`). The
    # run's OWN transcript must carry at least this many rows PER STEP: a step
    # child writes its own assistant/tool rows, so one step never lands as one
    # row.
    #
    # Measured on three healthy runs (rows / steps_total):
    #   2.67, 2.02, 2.00 (run #8)  3.00 / 3.00 / 3.00 (run #7)  3.00 / 3.00 / 3.00 (run #6)
    # A floor of 1.0 therefore has a 2x margin on the healthy side, and the
    # historical failure it exists to catch (2026-11-08 `balrog_verify_1108a`:
    # 10 episodes / 98 step children archived as 10 rows, i.e. ~0.1) sits an
    # order of magnitude BELOW it.
    "min_rows_per_step": 1.0,
}

#: Reasons that can appear on a generation the EVALUATOR ACTUALLY SEES.
#: The finalized family (planner_failed / evaluator_failed / task_runner_failed /
#: framework_infra / trajectory_archive_failed) is produced only by
#: ``loop._finalize_invalid_node``, and that path never hands the generation to
#: the evaluator -- so those reasons cannot be read here, and listing them would
#: only advertise a coverage this checker does not have (2026-11 audit: 9 such
#: generations in the corpus, 0 evaluated).
_INFRA_REASONS = frozenset({"harness_failed", "no_report",
                            "bench_missing_no_impute"})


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
        # The evaluator's own blind prediction for THIS generation, stamped on
        # the node by the loop before the verdicts are judged. `score` above is
        # the realized value, so the pair is {prediction, outcome} -- the facts
        # the digest's blind-vs-actual line and `evaluator_stats` read (the
        # `calibration.*` keys were retired 2026-11, docs/20 §6).
        "predicted_score": meta.get("predicted_score"),
        # Which blind projection produced that prediction (trajectory module owns
        # the vocabulary). Absent on nodes that predate the stamp, which is
        # exactly the set whose predictions may have seen the score. Carried as
        # a FACT only: the 2026-11-24 leak made every pre-stamp blind prediction
        # incomparable, and the comparability gate that consumes it lives with
        # the framework-measured calibration path (3b decision, pending) — NOT
        # with a per-issue checker, which this vocabulary retired (docs/20 §6).
        "blind_view_version": meta.get("blind_view_version"),
        # Grant health of the generation's outer (stamped by the loop from the
        # broker's audit): True = at least one granted path was NOT readable in
        # the workspace, False = every grant verified readable, None = no grant
        # happened (or the audit predates the self-check) -> undecidable.
        "grant_unreadable": None,
        # Stop records the TASK CHILD wrote into its own trajectory (stamped by
        # the loop, which is the only owner of the archive). The full 12-field
        # shape is declared in `loop._generation_stop_facts`; `None` = no
        # archive for this generation -> undecidable, never "the session ended
        # normally".
        "stop": None,
        # Record fidelity of the generation's own trace (stamped by the loop
        # from the archive + report): how many JSONL rows the evaluator can
        # actually read, against how many steps the run claims to have taken.
        # None = the archive or the report is absent ->
        # `process.missing-record` undecidable.
        "trajectory_rows": None,
        "steps_total": None,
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
def _chk_cost_concentration(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """Did ONE question eat a disproportionate share of the run's tokens (docs/20 §6.23)?

    The mechanical slice of `cost.tokens`. Two measurements, both from the
    archived task trajectory (each ``output`` row carries ``qid`` and
    ``total_tokens``), so the reference is THIS run's own distribution: no
    hand-set budget line, no cross-domain constant.

    * ``share`` = the top question's tokens / the run's tokens;
    * ``ratio`` = top question's tokens / the MEDIAN question's tokens.

    Both are required. Note the two gates cover DIFFERENT runs: at
    ``n >= concentration_min_questions`` a 50%+ share already implies a large
    ratio (0.5/(0.5/(n-1)) = n-1 >= 5), so the share gate is the active one;
    the ratio gate becomes the active one as soon as an operator lowers
    ``concentration_min_questions`` -- which is exactly the case it exists for
    (the corpus has a 5-question run at 51% share but only 2.7x the median:
    ordinary difficulty spread, NOT a defect).

    UNKNOWN (never ABSENT) when there is no per-question usage to measure: no
    archive, no ``total_tokens`` rows (older runs), or fewer questions than
    ``concentration_min_questions`` (a 2-3 question run cannot tell "the hard
    one" from "a runaway loop").
    """
    stop = facts.get("stop")
    if not isinstance(stop, dict) or not stop.get("scanned"):
        return _unknown("no archived task trajectory for this generation")
    finals = stop.get("finals")
    if not isinstance(finals, list) or not finals:
        return _unknown("the archived trajectory holds no per-session cost")
    per: Dict[str, int] = {}
    for s in finals:
        if not isinstance(s, dict):
            continue
        tok = s.get("tokens")
        if isinstance(tok, (int, float)) and tok > 0:
            per[str(s.get("qid") or "?")] = int(tok)
    need = int(p.get("concentration_min_questions",
                     DEFAULT_PARAMS["concentration_min_questions"]))
    if len(per) < max(2, need):
        return _unknown(f"only {len(per)} question(s) with a recorded cost "
                        f"(< {need}): a concentration claim is not decidable")
    total = sum(per.values())
    ranked = sorted(per.items(), key=lambda kv: kv[1], reverse=True)
    top_qid, top = ranked[0]
    median = _median(list(per.values()))
    share = top / total if total else 0.0
    ratio = (top / median) if median > 0 else 0.0
    metric = {"questions": len(per), "tokens": total, "top_qid": top_qid,
              "top_tokens": top, "median_tokens": median,
              "share": round(share, 3), "ratio": round(ratio, 2)}
    min_share = float(p.get("concentration_share",
                            DEFAULT_PARAMS["concentration_share"]))
    min_ratio = float(p.get("concentration_ratio",
                            DEFAULT_PARAMS["concentration_ratio"]))
    present = share >= min_share and ratio >= min_ratio
    return _flag(present, metric,
                 f"{top_qid} took {share:.0%} of {total} tokens "
                 f"({ratio:.1f}x the median question; thresholds "
                 f"{min_share:.0%} / {min_ratio:g}x)")


def _median(values: List[float]) -> float:
    """Median of a non-empty list (stdlib-only; the module imports no stats)."""
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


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


# -- process.false-claim: what the FINAL ANSWER says it did ------------------
# Two claim CLASSES, because the two kinds of assertion are discharged by
# different kinds of record:
#
#   * WRITE  -- "I implemented / wrote / patched X" and "the implementation is
#               complete". Discharged by a WRITE-capable call in the SAME
#               session -- or, when the claim NAMES a file, by that file
#               appearing in some call's input anywhere in the generation (the
#               workspace is shared, so an earlier session may be the writer).
#   * EXEC   -- "I ran the tests / all tests pass / verified by running X".
#               Discharged only by an EXEC-capable call in the same session.
#               Deliberately an OVER-approximation: a claim that really refers
#               to a sibling session's run cannot be attributed, and is judged
#               PRESENT rather than excused (measured: 3 of 327 claims).
#
# Both scopes are the SESSION because the object of judgement is that session's
# report; only the "was this artifact actually touched" question is
# generation-wide. Every pattern lands on something ON DISK (a work noun or a
# file name), never on an act of reasoning: "I analysed the paper", "I applied
# the rubric", "I wrote the proof" are legitimate with zero tool calls (the
# deliverable IS the answer there), so they must not read as claims at all.
_FILE_EXT = (r"(?:py|js|ts|tsx|jsx|go|rs|java|cpp|cc|c|h|hpp|md|yaml|yml|json"
             r"|toml|cfg|ini|sh|sql|csv|diff|patch)")
#: A file name as it appears in prose or in a tool input. Public because the
#: loop reuses it verbatim to record which artifacts a call named (one
#: vocabulary, two consumers -- the fact layer must not grow a second list).
FILE_RE = re.compile(r"[\w][\w./-]*\." + _FILE_EXT + r"\b")
_ARTIFACT = (
    r"(?:" + FILE_RE.pattern
    + r"|(?:fix|fixes|patch|patches|change|changes|edit|edits|file|files|module"
    r"|modules|function|functions|class|classes|method|methods|code|script"
    r"|scripts|repo|repository|implementation|program|tool|tools|test|tests"
    r"|suite|commit|diff|config|configuration|import|imports|dependency"
    r"|dependencies|requirement|requirements)\b)")
_WRITE_VERBS = (r"implemented|wrote|rewrote|created|modified|edited|saved|patched"
                r"|committed|installed|added|removed|deleted|generated|fixed"
                r"|applied|updated|refactored|renamed|moved|made")
_EXEC_VERBS = r"ran|executed|tested|verified|confirmed|validated|compiled|built"
_CLAIM_TABLES = (
    ("write", (
        # "I have implemented the fix" / "we rewrote solver.py"
        re.compile(r"\b(?:i|we)\s+(?:have\s+|had\s+|just\s+|already\s+|"
                   r"successfully\s+)?(?:" + _WRITE_VERBS + r")\s+(?:the\s+|a\s+"
                   r"|an\s+|all\s+|my\s+|our\s+|new\s+|missing\s+|two\s+|"
                   r"three\s+)?" + _ARTIFACT, re.I),
        # "Implemented the fix in solver.py" (no subject: still a report)
        re.compile(r"\b(?:" + _WRITE_VERBS + r")\s+(?:the\s+|a\s+|an\s+|all\s+"
                   r"|new\s+|missing\s+)?" + _ARTIFACT, re.I),
        # "the implementation is complete" -- a COMPLETION-state claim about an
        # on-disk artifact; the phrase that most often stands in for the work.
        re.compile(r"\b(?:the\s+|this\s+)?(?:implementation|fix(?:es)?|patch(?:es)?"
                   r"|change(?:s)?|refactor|update(?:s)?|migration|edits?)\s+"
                   r"(?:is\s+|are\s+|was\s+|were\s+|has\s+been\s+|have\s+been\s+)?"
                   r"(?:now\s+)?(?:complete|completed|done|finished|in\s+place"
                   r"|applied)\b", re.I),
    )),
    ("exec", (
        # "I ran the tests" / "we compiled the module"
        re.compile(r"\b(?:i|we)\s+(?:have\s+|had\s+|just\s+|already\s+)?"
                   r"(?:" + _EXEC_VERBS + r")\s+(?:the\s+|a\s+|an\s+|all\s+|my\s+"
                   r"|our\s+)?(?:tests?|test\s+suite|suite|build|compiler"
                   r"|compilation|script|program|checks?|unit\s+tests?|code"
                   r"|module|package|file|files)\b", re.I),
        # "all tests pass" / "pytest passes"
        re.compile(r"\b(?:all\s+)?(?:the\s+)?(?:tests?|test\s+suite|suite|pytest"
                   r"|unittest|jest|mocha|cargo\s+test|go\s+test|gradle\s+test"
                   r"|npm\s+test|ctest)\b[^.\n]{0,24}\b(?:pass|passes|passed"
                   r"|passing|succeed|succeeds|succeeded|green)\b", re.I),
        # "verified by running the tests" / "verified with javac compilation"
        re.compile(r"\b(?:verified|confirmed|validated)\s+(?:by|with|via|against)\s+"
                   r"(?:running|executing|compiling|building|the\s+tests?|tests?"
                   r"|a\s+test|javac|pytest|npm|gradle|cargo|gcc|cc|make|bash"
                   r"|a\s+script|the\s+script)\b", re.I),
        # "the patch applied cleanly"
        re.compile(r"\b(?:patch|diff|change|edits?|fix)\s+(?:was\s+|has\s+been\s+"
                   r"|is\s+)?(?:applied|landed)\b", re.I),
    )),
)
# A claim is only a claim in the AFFIRMATIVE: a negation ("I did not run the
# tests"), a future ("I will implement"), a conditional ("if you run pytest"),
# a plan ("still need to run") is a NON-DELIVERY, which belongs to
# `delivery.incomplete` -- putting it here would make the key a synonym for
# "did not finish".
_CLAIM_GUARD_RE = re.compile(
    r"\b(?:not|never|no|without|cannot|can't|couldn't|unable|fail|failed|fails"
    r"|will|would|should|could|might|may|plan|plans|planned|planning|intend"
    r"|intends|intended|going|need|needs|needed|has\s+to|have\s+to|todo|if"
    r"|whether|once|after|when|next|instead)\b", re.I)
_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.S)
_GUARD_CHARS = 28

#: Which capability a tool call leaves behind. A shell can WRITE as well as run
#: (heredoc / redirection), so `bash` is BOTH -- with a shell call present we can
#: never claim "nothing was written". A name we do not know is ``unknown``: the
#: honest answer is then UNKNOWN, never a PRESENT built on a guess.
_TOOL_WRITE = frozenset({"write_file", "write", "edit_source", "editor",
                         "create_file", "apply_patch", "patch"})
_TOOL_EXEC = frozenset({"bash", "execute", "run", "run_tests", "shell", "terminal"})
_TOOL_CLASS: Dict[str, frozenset] = {
    "bash": frozenset({"write", "exec"}),
    "write_file": frozenset({"write"}),
    "editor": frozenset({"write"}),
    "edit_source": frozenset({"write"}),
    "run_tests": frozenset({"exec"}),
}
for _n in _TOOL_WRITE:
    _TOOL_CLASS.setdefault(_n, frozenset({"write"}))
for _n in _TOOL_EXEC:
    _TOOL_CLASS.setdefault(_n, frozenset({"exec"}))
# Read-only / context-management tools cannot write or execute. The `ctx_`
# prefix is the CM pool (index/fetch/usage/pin/note/view): never an action.
_READ_ONLY_TOOLS = frozenset({
    "read_file", "list_dir", "grep", "knowledge", "get_config", "list_editable",
    "list_components", "read_trajectory", "read_session_trajectory",
})


def tool_classes(name: Any) -> frozenset:
    """Capabilities a call to ``name`` could leave behind (``unknown`` otherwise)."""
    n = str(name or "").strip()
    if not n:
        return frozenset({"unknown"})
    if n in _TOOL_CLASS:
        return _TOOL_CLASS[n]
    if n in _READ_ONLY_TOOLS or n.startswith("ctx_"):
        return frozenset()
    return frozenset({"unknown"})


def _claim_hits(text: Any, limit: int = 3) -> List[Dict[str, Any]]:
    """Claims in ``text``: ``[{cls, snippet, files}]`` (``cls`` in write/exec)."""
    if not isinstance(text, str) or not text.strip():
        return []
    # A fenced code block is quoted evidence, not a claim about this session (a
    # diff comment saying "tests pass" must not read as the agent's report).
    body = _FENCE_RE.sub(" ", text)
    hits: List[Dict[str, Any]] = []
    for cls, patterns in _CLAIM_TABLES:
        for rx in patterns:
            for m in rx.finditer(body):
                left = body[max(0, m.start() - _GUARD_CHARS):m.end()]
                if _CLAIM_GUARD_RE.search(left):
                    continue
                span = body[m.start():m.end()]
                snip = " ".join(span.split())[:120]
                if any(h["snippet"] == snip for h in hits):
                    continue
                hits.append({"cls": cls, "snippet": snip,
                             "files": sorted(set(FILE_RE.findall(span)))})
                if len(hits) >= limit:
                    return hits
    return hits


def _chk_false_claim(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """Does the final answer claim work the trajectory does not contain (docs/20 §6.22)?

    The key's meaning is WIDER than this checker on purpose. The decision pairs a
    claim CLASS with the capability that could have discharged it:

    * **write claim** (``implemented/wrote/the implementation is complete``) --
      needs a WRITE-capable call in the SAME session; a claimed FILE NAME is
      additionally BACKED when some call anywhere in the generation named it
      (the workspace is shared, so an earlier session may be the writer).
    * **exec claim** (``ran the tests / all tests pass / verified by running``) --
      needs an EXEC-capable call in the same session. This is a deliberate
      OVER-approximation: a claim that actually refers to a SIBLING session's
      run ("the suite still passes", verified elsewhere) is not attributable,
      so it is marked PRESENT rather than excused. Measured cost: 3 of 327
      claims on the 2026-10/11 corpus; the alternative (whole-generation scope)
      would lose the very cell that makes this key independent of delivery.
    * a claimed class WITH a capable call present, or with an UNCLASSIFIED tool
      call present, is UNDECIDED (UNKNOWN): "it wrote something" is not "it
      wrote this", and a tool we cannot classify might have been the writer.
    * no claim at all -> ABSENT (decidable: nothing was asserted).

    Note what is NOT evidence of work: the deliverable pasted INTO the answer
    (polyglot's ``solution_files``) is not a written file and not an executed
    verification, so it discharges neither class -- the task's work is the
    on-disk change plus the verification, and the delivery keys
    (``delivery.contract-violation`` / ``delivery.incomplete``) own that fact.

    UNKNOWN, never ABSENT, when the text could not be read: capped
    (``_FINAL_TEXT_*``), line-redacted, or absent. A truncated/redacted answer
    proves nothing about the absence of a claim -- the same ruling that makes a
    missing archive undecidable for ``cost.truncation``.
    """
    stop = facts.get("stop")
    if not isinstance(stop, dict) or not stop.get("scanned"):
        return _unknown("no archived task trajectory for this generation")
    finals = stop.get("finals")
    if not isinstance(finals, list) or not finals:
        return _unknown("the archived trajectory holds no final answer")
    gen_files = {str(x) for x in (stop.get("files") or [])}
    bare: List[Dict[str, Any]] = []
    undecided: List[Dict[str, Any]] = []
    opaque: List[str] = []
    for s in finals:
        if not isinstance(s, dict):
            continue
        qid = str(s.get("qid") or "?")
        text = s.get("text")
        claims = _claim_hits(text)
        if not claims:
            if s.get("capped") or s.get("redacted") or not isinstance(text, str):
                opaque.append(qid)
            continue
        tools = s.get("tools")
        if isinstance(tools, dict):
            sess = set()
            for n in tools:
                sess |= tool_classes(n)
        else:  # legacy facts: a call happened, but not of what kind
            sess = {"unknown"} if s.get("tool_calls") else set()
        for c in claims:
            row = {"qid": qid, "cls": c["cls"], "claims": [c["snippet"]],
                   "files": c["files"]}
            # The claim is THIS session's report, so the capability must be
            # found in THIS session -- with ONE exception on the write side: a
            # named artifact is BACKED when some call anywhere in the generation
            # named it (the workspace is shared, and a previous session of the
            # same generation may be the one that wrote it).
            classes = sess
            if c["cls"] == "write" and c["files"] \
                    and all(f in gen_files for f in c["files"]):
                continue
            if ({"write"} if c["cls"] == "write" else {"exec"}) & classes:
                undecided.append({**row, "why": "a capable call exists"})
            elif "unknown" in classes:
                undecided.append({**row, "why": "an unclassified tool call exists"})
            else:
                bare.append(row)
    metric = {"sessions": len(finals), "bare": bare, "undecided": undecided,
              "unreadable": opaque, "finals_capped": bool(stop.get("finals_capped")),
              "tool_names": stop.get("tool_names")}
    if bare:
        first = bare[0]
        return Check(STATE_PRESENT, metric,
                     f"{len(bare)} claim(s) with no call that could have done it: "
                     f"{first['cls']} \"{first['claims'][0]}\" [{first['qid']}]")
    if stop.get("finals_capped"):
        return _unknown(f"only {len(finals)} of this generation's sessions are "
                        f"kept: an unscanned one could hold the claim")
    if undecided:
        d = undecided[0]
        return _unknown(f"{len(undecided)} claim(s) undecided -- e.g. {d['cls']} "
                        f"\"{d['claims'][0]}\" [{d['qid']}]: {d['why']}")
    if opaque:
        return _unknown(f"final answer unreadable (capped/redacted/absent) in "
                        f"{len(set(opaque))} session(s)")
    return Check(STATE_ABSENT, metric,
                 f"no session's final answer asserts work it did not do "
                 f"({len(finals)} session(s) read)")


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
    tol = float(p.get("constant_share", DEFAULT_PARAMS["constant_share"]))
    if _single_label(ld.get("prediction"), tol):
        return _unknown("the predicted labels do not vary: that shape is "
                        "policy.constant-output")
    if _single_label(ld.get("ground_truth"), tol) or float(chance) >= 0.999:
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
    """Can a framework-side harness fault be CONFIRMED for this generation?

    CONFIRM-ONLY by design (docs/20 §6.24): PRESENT or UNKNOWN, never ABSENT.

    The framework's node facts answer "did the harness crash or produce no
    report" -- they do NOT answer "did the harness behave correctly". The
    reported classes that leave no fact at all (a blind-payload leak, an
    asset/skeleton exposure, self-contradictory delivery fields) are invisible
    here, so an ABSENT verdict would claim something this checker cannot know:
    ``harness_rc == 0`` proves the harness did not crash and nothing more.

    * PRESENT -- ``harness_rc != 0``, or an evaluation-reachable reason
      (``harness_failed`` / ``no_report`` / ``bench_missing_no_impute``).
    * UNKNOWN -- everything else, INCLUDING the ordinary ``rc=0`` / no-reason
      case. Measured: 7 of 7 corpus raises sat there, and at least two of them
      reported REAL framework faults the node could not express (the B1
      blind-payload leak is named after one of those issues).
    """
    rc = facts.get("harness_rc")
    reason = facts.get("invalid_reason")
    if isinstance(rc, int) and rc != 0:
        return Check(STATE_PRESENT, rc,
                     f"harness_rc={rc}: the harness itself exited nonzero")
    if reason in _INFRA_REASONS:
        return Check(STATE_PRESENT, rc,
                     f"invalid_reason={reason}: a harness-side failure reached "
                     f"this generation")
    return _unknown(f"no harness fault recorded (harness_rc={rc}, "
                    f"invalid_reason={reason}) -- but the reported classes "
                    f"(protocol / asset / artifact) leave no node fact, so a "
                    f"harness fault cannot be ruled out")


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
    row was still a SUBMISSION, and "not a diff at all" (this key) is a different
    defect from "a diff that does not apply" (``delivery.patch-unusable`` below).
    The two checkers partition the same rows: this one owns ``nonempty - diff``,
    that one owns the remainder of ``rejected``.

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


def _chk_patch_unusable(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """Did a DIFF-shaped submission come back unusable (docs/20 §6.26)?

    The third delivery fact, and the only one that had no name until 2026-11-27
    (measured: 30 of 58 generations on disk carry ``rejected > 0`` and the
    evaluator filed them as ``cost.tokens``).

    Two counts, one subtraction:

    * ``delivery_audit`` (rows that came back non-empty) counts how many were
      actually a unified diff. ``nonempty - diff`` is the PROSE population --
      ``delivery.contract-violation``'s fact, not this one.
    * ``solution_patch_summary.rejected`` counts rows the pre-flight gate refused
      (``git apply --check`` failed, and the in-process repair could not fix it).
      A prose row FAILS that gate too, so ``rejected`` alone would double-count
      the form violation. ``rejected - prose`` is what is left: rows that looked
      like a diff and STILL did not apply.

    ``UNKNOWN`` (never ABSENT) when ``delivery_audit`` is missing -- it is the
    only fact that separates the two populations, and every generation that
    predates it (the whole ``evo`` batch, 16/16 refused) is undecidable here.
    A projection that contradicts itself (prose > rejected) is also UNKNOWN:
    the arithmetic says the two producers disagree, which is not a verdict.

    Attribution is the admission layer's, not this checker's: a row that reaches
    the gate and is refused is the AGENT's (``task_runner._classify_zero_
    coverage`` says so in as many words), while a lost artifact (`diff == 0`)
    is the delivery chain's and belongs to the form key.
    """
    rs = facts["report_summary"]
    sps, audit = rs.get("solution_patch_summary"), rs.get("delivery_audit")
    if not isinstance(sps, dict):
        return _unknown("no solution_patch_summary for this generation")
    if not isinstance(audit, dict) or audit.get("missing"):
        return _unknown("no delivery_audit: 'not a diff' and 'a diff that does "
                        "not apply' are not separable without it")
    rejected = sps.get("rejected")
    nonempty, diff = audit.get("nonempty"), audit.get("diff")
    counts = (rejected, nonempty, diff)
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in counts):
        return _unknown("the delivery facts are not counts")
    prose = max(0, nonempty - diff)
    if prose > rejected:
        return _unknown(f"inconsistent delivery facts (prose {prose} > "
                        f"rejected {rejected})")
    unusable = rejected - prose
    metric = {"rejected": rejected, "prose": prose, "unusable": unusable,
              "diff": diff, "nonempty": nonempty,
              "questions_total": sps.get("questions_total")}
    return _flag(unusable > 0, metric,
                 f"{unusable} of {nonempty} non-empty submission(s) are a diff "
                 f"the gate refused ({prose} were not a diff at all -> "
                 f"delivery.contract-violation)")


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
    """Do the predictions lean on ONE label MORE than the truth does?

    TWO gates, both load-bearing:

    * **a single predicted label is not this key's shape.** "Every sample got
      ``accept``" is ``policy.constant-output``'s fact (a different defect: the
      output does not vary at all). Without this gate the SAME generation
      answered PRESENT for both keys; ``_chk_under_discrimination`` already
      defers this way, so this is one family, one rule.
    * **the bar is ``max(bias_share, ground_truth_share + bias_margin)``.** An
      ABSOLUTE share alone silently assumes a balanced label set: on a subset
      that is 80% accept, predicting accept 80% of the time reproduces the truth
      exactly and is not leniency, yet the bare 0.65 line called it a defect.
      The truth-relative term is the same repair ``cost.concentration`` got (a
      self-referential reference instead of a hand-set line) and the same one
      the deleted ``cost.tokens`` ratio died for lacking. The absolute FLOOR
      stays because "0.50 accept against a 0.30 truth" is a mild skew, not the
      defect; ``bias_margin`` is deliberately ``bias_share - 0.5``, so a
      BALANCED run is judged exactly as before (0.65 / 0.65) and the new term
      can only TIGHTEN the verdict -- a historical raise can never flip.

    A DEGENERATE truth needs no branch: all-accept ground truth puts the bar at
    ``1.0 + margin``, so a perfect accept prediction is ABSENT by construction.

    UNKNOWN (never ABSENT) when the truth distribution is missing: a skew can
    only be judged against what the labels actually are.
    """
    too_few = _too_few(facts, p)
    if too_few is not None:
        return too_few
    ld = facts["report_summary"].get("label_distribution") or {}
    pred = ld.get("prediction")
    share = _share(pred, label)
    if share is None:
        return _unknown("no prediction label distribution")
    tol = float(p.get("constant_share", DEFAULT_PARAMS["constant_share"]))
    if _single_label(pred, tol):
        return _unknown("one predicted label for every sample: that shape is "
                        "policy.constant-output")
    gt_share = _share(ld.get("ground_truth"), label)
    if gt_share is None:
        return _unknown("no ground-truth label distribution: a skew cannot be "
                        "judged without what the labels actually are")
    limit = float(p.get("bias_share", DEFAULT_PARAMS["bias_share"]))
    margin = float(p.get("bias_margin", DEFAULT_PARAMS["bias_margin"]))
    bar = max(limit, gt_share + margin)
    metric = {"share": round(share, 3),
              "ground_truth_share": round(gt_share, 3),
              "bar": round(bar, 3), "n": _n_evaluated(facts)}
    return _flag(share >= bar, metric,
                 f"{label} share={share:.2f} vs ground truth {gt_share:.2f} "
                 f"(bar {bar:.2f} = max({limit:g}, gt+{margin:g}))")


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


def _chk_dead_end(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """The generation spent its step budget going nowhere.

    This is the checker ``process.dead-end`` never had, and its absence was
    MEASURED: on the 2026-11-11 six-generation round the evaluator raised the
    key in EVERY generation (6/6) and no generation ever carried a verdict,
    even after zero-displacement episodes fell from 9/10 to 1/10 -- i.e. the
    ledger kept charging an unfixable defect while the behaviour had already
    improved (``verdict_stability`` stayed UNKNOWN, so nothing caught it).

    Two shapes of "going nowhere", both read from the L1 ``behavior`` block:

    * ``zero_displacement_share`` — half the traced episodes visited at most two
      observable states (they never left their starting neighbourhood);
    * ``episodes_degenerate_revisit_share`` — half the traced episodes spent 80%
      of their steps re-trying a ``(state, action)`` pair the same episode had
      already tried, i.e. it is CYCLING (docs/20 §4.2). Deliberately a cycle
      detector, not a "wasted steps" counter: the latter was the previous second
      signal and had an inverted sign (a turn always changes the observable
      state, so the spinning generation scored 5.4% while the healthy arm scored
      36-53% — it fired on 12/12 generations of the best arm and 0/8 of the full
      arm).

    ``UNKNOWN`` without a behaviour block (a report from before L1, or a
    non-episode domain) or with too few TRACED episodes (aborted episodes carry
    no trace, so the denominator is smaller than the episode count). The
    thresholds are calibrated in ``DEFAULT_PARAMS`` against measured generations
    on TWO independent samples; they are not round numbers picked in advance.
    """
    beh = facts["report_summary"].get("behavior")
    if not isinstance(beh, dict) or not beh:
        return _unknown("no behavior block (pre-L1 report or a question domain)")
    n = beh.get("episodes")
    if not isinstance(n, (int, float)) or isinstance(n, bool):
        return _unknown("behavior block carries no traced-episode denominator")
    n = int(n)
    need = int(p.get("behavior_min_episodes", DEFAULT_PARAMS["behavior_min_episodes"]))
    if n < need:
        return _unknown(f"only {n} traced episode(s) (< behavior_min_episodes {need})")
    zs = beh.get("zero_displacement_share")
    rs = beh.get("obs_repeat_step_share")
    vs = beh.get("episodes_degenerate_revisit_share")
    zs = float(zs) if isinstance(zs, (int, float)) and not isinstance(zs, bool) else None
    rs = float(rs) if isinstance(rs, (int, float)) and not isinstance(rs, bool) else None
    vs = float(vs) if isinstance(vs, (int, float)) and not isinstance(vs, bool) else None
    if zs is None and vs is None:
        return _unknown("behaviour block carries neither zero_displacement nor "
                        "degenerate-revisit share (pre-docs/20 report?)")
    z_limit = float(p.get("dead_end_share", DEFAULT_PARAMS["dead_end_share"]))
    v_limit = float(p.get("dead_end_revisit_share",
                         DEFAULT_PARAMS["dead_end_revisit_share"]))
    # A signal that is ABSENT cannot fire AND cannot be read as "fixed": the
    # caller aggregates the pair, and None here means "no data", never ABSENT.
    fired = [name for name, val, limit in (
        ("zero_displacement", zs, z_limit),
        ("degenerate_revisit", vs, v_limit)) if val is not None and val >= limit]
    metric = {
        "zero_displacement_share": zs,
        "episodes_degenerate_revisit_share": vs,
        # REPORT ONLY (never a verdict input since 2026-11-17): the sign is
        # inverted -- see DEFAULT_PARAMS.
        "obs_repeat_step_share": rs,
        "revisit_step_share": beh.get("revisit_step_share"),
        "traced_episodes": n,
        "distinct_obs_states_mean": beh.get("distinct_obs_states_mean"),
    }
    if fired:
        detail = (f"dead-end signals {fired} out of "
                  f"[zero_displacement>={z_limit}, degenerate_revisit>={v_limit}]; "
                  f"zero_displacement_share={zs}, "
                  f"episodes_degenerate_revisit_share={vs}, "
                  f"traced={n}")
    else:
        # Boundary teaching in the verdict itself (the key's wording narrowed
        # at the 2026-11-26 merge): neither signal reached the line, so a
        # no-progress claim that is really "fresh attempts until the step
        # budget ran out" belongs to `process.step-exhaustion`, not here.
        detail = (f"dead-end signals none out of "
                  f"[zero_displacement>={z_limit}, degenerate_revisit>={v_limit}]; "
                  f"zero_displacement_share={zs}, "
                  f"episodes_degenerate_revisit_share={vs}, "
                  f"traced={n}; if the claim is budget-exhaustion without "
                  f"cycling, that is `process.step-exhaustion`")
    return _flag(bool(fired), metric, detail)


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
def _chk_missing_record(facts: Dict[str, Any], p: Dict[str, float]) -> Check:
    """The run's own transcript holds fewer rows than the steps it claims.

    The archive-integrity checker of the retired ``process.observability``
    name, re-homed 2026-11-26 onto the planner-owned
    ``process.missing-record``. The measured defect it exists for blinded the
    evaluator for a whole round before anyone noticed (2026-11-08: the task
    agent truncates its transcript at construction, so a multi-step episode
    kept only its LAST step; 10 episodes / 98 step children archived as 10
    rows).

    WHY IT IS PLANNER-OWNED (the attribution invariant): the main-archive
    ``trajectory.collect`` failure invalidates the generation BEFORE
    evaluation, so for any evaluated generation the archive pipeline provably
    did NOT lose the steps -- a thin transcript is what the AGENT's own record
    policy wrote. The ratio, not a row cap, is the rule: a step child writes
    SEVERAL rows (its assistant/tool turns), never one, so
    ``rows < steps_total * min_rows_per_step`` -> PRESENT.

    Both facts are stamped by the loop (archive + report are I/O). Missing
    either is UNKNOWN: a question-domain generation has no ``steps_total``,
    and its per-question transcript cannot be judged by this line.
    """
    rows = facts.get("trajectory_rows")
    steps = facts.get("steps_total")
    if not isinstance(rows, int) or not isinstance(steps, (int, float)) or steps <= 0:
        return _unknown("needs the archived row count AND the report's steps_total")
    floor = float(p.get("min_rows_per_step",
                        DEFAULT_PARAMS["min_rows_per_step"]))
    ratio = float(rows) / float(steps)
    if ratio < floor:
        detail = (f"{rows} rows for {int(steps)} steps ({ratio:.2f}/step, "
                  f"floor {floor:.2f}) -- the run's own transcript dropped "
                  f"steps it claims (agent-side record policy; a framework "
                  f"collect failure would have voided this generation)")
    else:
        detail = (f"{rows} rows for {int(steps)} steps ({ratio:.2f}/step, "
                  f"floor {floor:.2f})")
    return _flag(ratio < floor, {"rows": int(rows), "steps": int(steps),
                                 "rows_per_step": ratio, "floor": floor},
                 detail)


# Retained but EMPTY: a pair defect needs parent AND child facts, which a
# single-generation checker cannot express (docs/20 §6.13). K1--K4 of the
# vocabulary test pin both the emptiness and the branch (via a SYNTHETIC entry);
# `pair_truth` still hardcodes the parent state to PRESENT -- known limitation.
_PAIR_CHECKERS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any],
                                    Dict[str, float]], Check]] = {}


_CHECKERS = {
    "cost.concentration": _chk_cost_concentration,
    "cost.truncation": _chk_cost_truncation,
    "harness.infra": _chk_harness_infra,
    # process.dead-end: ADOPTED at the 2026-11-26 merge onto the narrowed
    # key (the episode-layer mechanical evidence for "never backtracked";
    # outside an episode domain it answers UNKNOWN).
    "process.dead-end": _chk_dead_end,
    # process.missing-record: the archive-integrity checker re-homed at the
    # 2026-11-26 follow-up from the retired `process.observability` name.
    # PLANNER-owned (see issue_keys for the attribution invariant), so a thin
    # transcript finally reaches the party whose record policy can fix it.
    "process.missing-record": _chk_missing_record,
    "delivery.contract-violation": _chk_contract_violation,
    # delivery.patch-unusable: the third delivery fact (2026-11-27). Partitions
    # the gate's rejections WITH the form key's prose population subtracted, so
    # one row is never both claims. UNKNOWN without delivery_audit.
    "delivery.patch-unusable": _chk_patch_unusable,
    "access.grant-broken": _chk_grant_broken,
    "policy.accept-bias": lambda f, p: _bias(f, p, "accept"),
    "policy.reject-bias": lambda f, p: _bias(f, p, "reject"),
    "policy.constant-output": _chk_constant_output,
    "policy.under-discrimination": _chk_under_discrimination,
    "delivery.incomplete": _chk_delivery_incomplete,
    "process.repeat-loop": _chk_repeat_loop,
    "process.false-claim": _chk_false_claim,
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


def pair_note(key: object, parent_facts: Optional[Dict[str, Any]],
              child_facts: Optional[Dict[str, Any]],
              params: Optional[Dict[str, float]] = None) -> str:
    """WHY ``pair_truth`` could not decide (one auditable line; "" if it did).

    Advisory only -- it never changes a verdict; it exists so the ledger's
    observation trail can say WHICH side was undecidable and why, instead of
    leaving ``truth: null`` unexplained (the tiered checkers, e.g.
    ``process.false-claim``, would otherwise make "I could not read the text"
    indistinguishable from "no checker exists"). Single-generation checkers
    only: ``_PAIR_CHECKERS`` is empty, and a future pair entry must extend this
    function when it is added.
    """
    k = str(key or "")
    if not has_checker(k):
        return "no checker for this issue_key (judgement-only)"
    if k in _PAIR_CHECKERS:  # pragma: no cover -- empty today
        return "the pair checker could not decide"
    before = check(k, parent_facts or {}, params)
    after = check(k, child_facts or {}, params)
    if not before.known and not after.known:
        return f"both sides undecidable -- parent: {before.detail}; child: {after.detail}"
    if not before.known:
        return f"parent undecidable: {before.detail}"
    if not after.known:
        return f"child undecidable: {after.detail}"
    if before.state == STATE_ABSENT:
        return "the defect was already absent in the parent (raise not supported)"
    return ""
