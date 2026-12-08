"""Dual-loop scheduler.

Outer loop = select measured parent -> self-improve (except outer 1) -> measure/archive.
Inner loop = one task-agent generation (plan -> task run -> evaluate -> commit).

Collaborators are duck-typed so the loop can be smoke-tested offline; every
call is made by KEYWORD (see ``run``), so the lists below only name the main
inputs:
    planner.plan(parent_summary, parents, parent_feedback, evaluator_issues, config, node_id, broker)
        -> {"records": [...], "responses": [...], "config": Config, "patch": str}
    task_runner(plan, parent, genid, base) -> Node
    evaluator.evaluate(run_summary, parent_feedback, benchmark_score, node_id, broker) -> EvalContext-like
    planner.self_improve(recent) / evaluator.self_improve(recent)

Evaluator feedback is TEXT (a digest), not a numeric reward.

Failure semantics:
- planner / task / evaluator execution failure => the round is INVALID: archived
  but never a parent.
- bench score completely missing => imputed from same-parent siblings' median
  (else the parent's score); imputed scores are NOT used as the evaluator's anchor.
- partial coverage => score kept, ``score_status="partial"``, ``evaluated_coverage``
  (graded/requested) and ``sample_completion`` (rows/requested) recorded.

Checkpointing: ``checkpoint.json`` is the latest snapshot; outer boundaries
additionally write an immutable numbered ``ckpt/outer_<N>.json``. An outer
checkpoint is written after that outer's self-improvement, so it carries the design
used by the next outer. ``resume=True`` continues and ``rollback_to_outer()`` reverts
to the last outer boundary (append-only ``op=reset`` marker, no log truncation).

Instances: planner/evaluator are refreshed every outer generation
(``_refresh_roles``) from the active design, with a cleared source workspace; task
agents are refreshed every inner generation. Scheduling is a **single chain** — no
accept/reject and no parent selection for roles; ``outer_improved`` is logged only.
"""
from __future__ import annotations

import glob
import inspect
import hashlib
import glob
import json
import math
import os
import random
import re
import shutil
import statistics
import threading
import time
import uuid
from copy import deepcopy
from typing import Any, Callable, Dict, List, Optional, Tuple

from gan.design import initial_config
from gan.framework import checkpoint as ckpt
from gan.framework import cost_ledger
from gan.framework import cost_keys
from gan.framework import issue_keys
from gan.framework import paths, scores, trajectory
from gan.framework import ledger as ledger_mod
from gan.framework import challenge_adjudication as _challenge_adjudication
from gan.framework import challenge_ledger as _challenge_ledger_mod
from gan.framework import challenge_metrics as _challenge_metrics
from gan.framework import challenge_questions as _challenge_questions
from gan.framework import defect_lines as defect_lines_mod
from gan.framework import task_execution as tx
from gan.framework.loader import load_registry, resolve_domain
from gan.framework.task_runner import DomainTaskRunner
from gan.framework.reward.evaluator_reward import build_feedback_digest
from gan.framework.reward.packet import RewardPacket
from gan.summary import build_diff_summary, make_feedback, project_responses_for_evaluator
from gan.framework.tree.store import Node, NodeValue, TreeStore

# The allowlist of node-meta keys the EVALUATOR may see in its
# run summary. Everything else in `child.meta` is the planner's decision
# paperwork — notably `records`, which carries the planner's respond_issue
# free text (its argumentation to the evaluator). Default-deny: a new meta key
# is invisible to the evaluator until it is added here on purpose.
_EVALUATOR_META_KEYS = (
    # ONE object for the agent-code pipeline (docs/20 §7): named subject +
    # named outcome state. It replaces `patch_applied` / `task_patch_files` /
    # `task_patch_rejected`, which stay on the node (framework consumers) but
    # are NOT projected -- `patch_applied: false` reads as "the delivered
    # solution failed", and `false` could not separate "no patch proposed" from
    # "proposed and rejected". `no_patch` is normal; delivery is a DIFFERENT
    # fact (`report_summary.solution_patch_summary` / `delivery_audit`).
    "agent_code_patch",
    "task_code_commit", "code_commit", "base_commit",
    "toolset_report",          # design-claims vs assembly
    "design_stripped",         # healing record
    "harness_rc", "invalid_reason", "score_status", "imputed",
    "admission", "fault_owner", "failure_stage", "artifact_valid",
    "delivery_audit",
    "modify_depth",
    "final_output_summary",
    # deliberately NOT here: "records" (planner rationale), "receipt" (projected
    # separately, see _receipt_for_evaluator), "delta_vs_parent" (selection
    # pressure must not be fittable), "feedback", "run_dir"/"report_path"/
    # "report_sha"/"design_path"/"model" (paperwork, not judgement input).
    # Also NOT here (docs/20 §10.5): "benchmark_score"/"fitness_score" — the
    # a154940 allowlist entry let the measured round's REAL score ride this
    # projection into the BLIND-phase prompt (task_runner stamps node meta at
    # construction), defeating the blind discipline. The evaluator's ONLY
    # legitimate benchmark_score consumer is the dedicated evaluate()
    # argument (reveal phase / C1 ablation) — the meta copy had no reader.
    # Guard: test_projection_hygiene pins meta_view ∩ _SENSITIVE = ∅.
)


def _challenge_val_scope(outer: Any) -> str:
    """The challenge-val round's genid/scope (the broker keys the plan on it).

    ``cval_outer<N>`` is a THIRD scope kind next to the main line (``<genid>``)
    and the fixed-root evaluation (``eval_outer<N>_s<M>``): the broker treats a
    ``cval_`` prefix as a pinned episode round, and the run seed file keys the
    plan on this exact string, so the round can only ever play its own ids.
    """
    return f"cval_outer{outer}"


def _challenge_evidence(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """One episode row -> the ``_evidence_ok`` shape the contract validates.

    Only a played episode with valid progression is evidence. An infrastructure
    abort must not be interpreted as a behavioral defect or its absence.
    """
    if not isinstance(row, dict) or not row.get("id"):
        return None
    points = row.get("progression")
    if (type(points) not in (int, float) or not math.isfinite(points)
            or not 0 <= points <= 1 or row.get("aborted") or row.get("imputed")
            or row.get("stop_reason") == "aborted"):
        return None
    return {"qid": str(row["id"]), "points": points, "qid_score_status": "ok",
            "qid_coverage": 1.0, "imputed": False}


def _challenge_episode_rows(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Index episode evidence; a duplicate ID is ambiguous, even if one row looks valid."""
    index = {}
    seen = set()
    for row in report.get("episodes") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        eid = str(row["id"])
        if eid in seen:
            index.pop(eid, None)
        else:
            seen.add(eid)
            if _challenge_evidence(row) is not None:
                index[eid] = row
    return index


def _balrog_primitive(domain: str, defect_class: str, row: Dict[str, Any],
                      lines: Dict[str, float]) -> Optional[bool]:
    """The per-episode defect predicate of a domain adapter (``None`` = undecidable).

    Read through the adapter rather than re-implemented here: the challenge
    channel and the ordinary issue channel must answer "is this episode
    defective" with the SAME primitive, or the two can disagree about one
    episode (docs/21 §3.3).
    """
    module = _challenge_adjudication._challenge_submodule(  # noqa: SLF001 -- same package
        domain, "challenge_adjudication")
    fn = getattr(module, "defect_present", None) if module is not None else None
    if not callable(fn):
        return None
    try:
        return fn(defect_class, row, lines)
    except Exception:  # noqa: BLE001 -- a broken predicate is "undecidable"
        return None


def _report_view_for_evaluator(report_summary):
    """The BLIND-phase projection of the task's ``report_summary``.

    Exclusion set = the trajectory redaction vocabulary (``trajectory``), ONE
    sensitive-key source governing BOTH evaluator-visible channels (rendered
    trajectory views and this meta projection), so they cannot drift again.
    The B1 lesson (issue ``harness.infra``, g0/i-2): the old inline strip list
    named two scalars while ``label_distribution`` rode through with the
    ground-truth distribution, compromising the blind protocol from the
    framework side.

    TWO layers, because one was not enough (measured 2026-11-24): the projection
    used to filter EXACT top-level keys only, so `episodes_solved` /
    `mean_progression` (added to the summary by P1-9) rode straight into the
    blind prompt — the evaluator's own transcript shows it wrote
    "10 played, 8 solved → 80% success rate" into its reasoning. A solved COUNT
    is the score numerator and a mean progression IS the score, so both are
    dropped now, together with the outcome-bearing sub-keys of ``behavior``
    (``_SENSITIVE_NESTED``).

    What SURVIVES is the process evidence the evaluator is supposed to reason
    from: coverage / sample counts / contract_ok / invalid rates / aborted
    ratio, the action distribution (predictions, not ground truth), and the
    geometry facts inside ``behavior`` (zero-displacement, revisit, action-class
    shares, wasted-step counts).

    The objective outcome family is revealed only through the reveal mechanism
    (one number), never through this payload.
    """
    from gan.framework.trajectory import _SENSITIVE_KEYS, _SENSITIVE_NESTED
    if not isinstance(report_summary, dict):
        return {}
    view = {k: v for k, v in report_summary.items() if k not in _SENSITIVE_KEYS}
    for block, sub_keys in _SENSITIVE_NESTED.items():
        inner = view.get(block)
        if isinstance(inner, dict):
            view[block] = {k: v for k, v in inner.items() if k not in sub_keys}
    return view


# The cost record's ``cm`` CONTRACT (docs/19 §12.43/§12.44): a field absent
# from this tuple is LOST from cost_sessions.jsonl even though the session
# reported it (assembly_* / traj_segments / thread_leaks used to be dropped).
# These are the SUMMARY counters of a role seat; the task child's event-shape
# node lives in runs/<genid>/cost.json ``task_cm`` (two shapes, one mapping
# table in docs/19 §12.44).
_CM_COST_KEYS = (
    "mode", "turns", "blocks", "ops_total", "ops_applied", "ops_refused",
    "policy_failures", "policy_disabled", "violations", "est_chars_saved",
    # N4 (docs/19 §12.46): the AGENT-source half of the flow, so the cost row
    # can attribute (seam half = est_chars_saved - est_saved_agent; the
    # conditional field stays absent when there is no agent-source flow).
    "est_saved_agent",
    # F7: the seam's health facts that used to be summary-only.
    "substituted",
    "emit_failures",
    "assembly_active", "assembly_failures", "assembly_disabled",
    "assembly_violations", "policy_violations",
    "assembly_overruns", "policy_overruns",
    "traj_segments",
    # CM-03 leak observability: a leaked worker thread must not vanish from
    # the cost record (absence = clean). ``thread_leaks_live`` is the MEASURED
    # restart signal; the other two are its prediction / census sibling.
    "thread_leaks", "thread_leaks_live", "thread_leak_delta",
    # WHO leaked (docs/19 §12.67): the COUNT alone was unattributable, two real
    # rounds reported the same "delta=1" on the same seat with no name.
    "thread_leak_names",
    # SEND FACT (docs/19 §12.54-C): turns whose SENT widths disagreed with the
    # render's claim. Conditional in ``summary()`` (absence = clean), so a
    # "rendered but never shipped" session can never read as healthy here.
    "send_mismatches", "send_drift_chars",
    # C (docs/19 §12.55): turns whose send was not the canonical list, so the
    # view was refused rendering. Conditional too (absence = the view shipped).
    "send_unrendered_turns",
)


# U (docs/19 §12.64): the summary keys that are deliberately NOT in the cost
# record. Both are actionable "fix this module" REPORTS for the next
# self-improve session (they ride ``policy_report``/``assembly_report`` into the
# prompt, docs/19 §12.17) — a cost row carries counters, not remedies.
_CM_SUMMARY_ONLY = ("assembly_report", "policy_report")


def _cm_cost_node(cm_sum: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The ``cm`` node of a ``cost_sessions.jsonl`` row: the whitelist transform.

    Extracted from the (very long) cost writer so the CONTRACT is testable in
    one line: which ``summary()`` keys reach the record, and that a session
    with **zero turns** still speaks (U, docs/19 §12.64).

    * ``None`` in -> ``None`` out: no session means no node (absence = "CM was
      never wired" — the meaning ``rec["cm"]`` is missing must keep).
    * A 0-turn session still yields a node. It used to be gated on
      ``summary()["turns"]``, so a seat built with a disabled/latched module
      that died before its first LLM call reported ``policy_disabled: true`` to
      the receipt while the cost row said nothing at all.
    * Unknown keys are DROPPED (default-deny): the whitelist is the record's
      contract, and a field the whitelist does not name is invisible on disk.
    """
    if cm_sum is None:
        return None
    return {k: cm_sum[k] for k in _CM_COST_KEYS if k in cm_sum}


def _receipt_for_evaluator(receipt):
    """The evaluator's projection of the plan receipt — outcomes only.

    The FULL receipt is the planner's decision input (``render_receipt``) and
    must not reach the evaluator wholesale: ``code_patch.rejected_reason``
    quotes the planner's own artifacts (comments/identifiers inside compile
    errors), ``grants`` carry agent free text, and ``design.ops`` duplicate the
    diff_summary channel. The evaluator calibrates on patch OUTCOMES
    (applied/rejected/budget), not on the planner's paperwork.

    ``budget`` is a NAMED projection (docs/19 §12.44): explicit allowlists in
    ``receipt.project_budget_for_evaluator``, so a future budget/summary field
    is invisible here until added on purpose. ``budget.cm`` is the REDUCED
    summary (health counters + ``cm_degraded``), never the planner's module
    report (its ``last_error``/``where`` text stays on the planner's own
    ``cm_policy`` channel).
    """
    if not isinstance(receipt, dict):
        return {}
    from gan.framework.receipt import project_budget_for_evaluator
    cp = receipt.get("code_patch") or {}
    # Cost projection: TASK-ONLY (docs/10 §4). The planner's plan-session
    # cost is the planner's own business; the evaluator never sees it here
    # (its own costs arrive via its cost statement / self-improve payload).
    return {
        # The lagged facts below describe the PARENT round -- label them with
        # the receipt's own genid so the evaluator cannot misread them as
        # current-round events. ``toolset`` stays: it is inherited-baseline
        # context, not a current-round event.
        "round": receipt.get("genid"),
        "budget": project_budget_for_evaluator(receipt.get("budget") or {}),
        "cost": {"task": (receipt.get("cost") or {}).get("task")},
        "design_stripped": receipt.get("design_stripped") or [],
        "toolset": receipt.get("toolset") or {},
        "code_patch": {"proposed": cp.get("proposed"), "applied": cp.get("applied")},
        "patch_rejected": bool(cp.get("rejected_reason")),
    }
from utils.soft_fail import soft_fail
from utils import prune

_MEASURED = ("ok", "partial")

# A task-child trajectory label as the materialization sees it: the numeric genid
# dir (main chain) or the fixed-root evaluation round's own dir. Every one of
# these is EXPECTED to be outside a p/e seat's sandbox bind (docs/19 §12.48 has
# no task-trajectory mount), which is why the seat-bind demotion is only noisy
# rather than alarming for exactly this shape (docs/19 §12.70).
_TASK_TRAJ_LABEL_RE = re.compile(r"^(?:\d+|eval_outer\d+_s\d+)/task\.jsonl$")

# How much of a session's FINAL ANSWER the facts keep for `process.false-claim`.
# Both ends are kept because a claim lives at one of them ("I have implemented
# X" opens, "all tests pass" closes); the middle of a long answer is evidence
# for nothing this checker asks. A capped/redacted text can never yield an
# ABSENT verdict (docs/20 §6.22) -- only a PRESENT one, which needs the words
# to actually be there.
_FINAL_TEXT_HEAD = 1500
_FINAL_TEXT_TAIL = 2500
# Sessions whose final answer is kept. A 100-question run has 100 sessions; the
# zero-tool-call ones are kept FIRST (they are the only ones that can prove a
# bare claim) and the rest fill the budget. More than this and the checker
# answers UNKNOWN unless it already found a PRESENT.
_FINALS_MAX = 16


def stagnation_metric(anchor_child: Optional[float], anchor_parent: Optional[float],
                      score_child: Optional[float],
                      score_parent: Optional[float]) -> Tuple[str, Any, Any]:
    """Pick the (metric, current, previous) triple for the stagnation verdict.

    R4 (docs/11 §3.0 sibling rationale): ``benchmark.mean`` is measured on a
    per-generation question draw, so a ``(child - parent)`` on it compares two
    different exams -- 30 questions give SE ~0.16, which is the same order as the
    effects being chased. The anchor core (``sampling.anchor_k``) is the only
    part of the sample held identical across generations, so its correct COUNT
    is cross-generation comparable: coarse but noise-free, and it costs nothing
    because those questions were already answered.

    The anchor value is a points total, so partial credit is preserved for
    domains that expose graded per-question results. Falls back to the score
    comparison whenever the anchor core cannot be
    compared (no anchors configured -- e.g. ``sampling.anchor_k: 0``, a
    non-parent-scored domain, or a parent generation with no report), so the
    legacy behaviour stays reachable by turning anchors off.
    """
    if anchor_child is not None and anchor_parent is not None:
        return "anchor_points", anchor_child, anchor_parent
    return "benchmark_mean", score_child, score_parent


def stagnation_improvement(
    metric: str,
    current: Optional[float],
    previous: Optional[float],
    anchor_reference: Optional[float],
    min_anchor_gain: float,
    epsilon: float,
) -> Tuple[bool, Optional[float], Optional[float]]:
    """Judge one inner result and update the outer's accepted anchor level.

    Anchor gains are compared with the last level that reset patience, not the
    direct parent. Small rebounds therefore cannot reset patience repeatedly;
    several small gains can still accumulate until they reach the threshold.
    Domains without a comparable anchor retain the legacy score comparison.
    """
    if current is None:
        return False, anchor_reference, None
    if metric != "anchor_points":
        gain = ((current - previous) if previous is not None else None)
        improved = previous is None or gain > epsilon
        return improved, anchor_reference, gain

    reference = anchor_reference if anchor_reference is not None else previous
    gain = ((current - reference) if reference is not None else None)
    improved = reference is None or gain >= max(0.0, min_anchor_gain)
    return improved, (current if improved else reference), gain


def should_require_deep_probe(
    no_improve: int,
    patience: int,
    attempted: bool,
    deep_available: bool,
) -> bool:
    """Reserve at most one deep probe immediately before stagnation breaks."""
    return bool(
        patience > 0
        and no_improve == patience - 1
        and not attempted
        and deep_available
    )


def _evaluate_caps(cfg: Any) -> Tuple[int, int, int]:
    """The evaluate seat's three tool-call caps: DECLARED in loop.yaml only.

    Returns ``(blind, reveal, blind_retry)``. The three numbers exist in exactly
    one place -- ``gan/framework/loop.yaml`` -- and a caller whose cfg omits them
    (a hand-built test cfg, an embedder) INHERITS that declaration instead of
    getting a code default. What was removed here is the second and third
    definition (a ``30`` in the loop, an ``else 30`` + a blind-derived
    ``reveal`` rule inside the role), because those made the number in force
    differ from the declared one with nothing in the record saying which
    (docs/20 §9).

    A key missing FROM loop.yaml itself still refuses the run: the declaration
    is the contract, so nothing may quietly substitute a value.
    """
    keys = ("loop.evaluate_max_tool_calls",
            "loop.evaluate_reveal_max_tool_calls",
            "loop.evaluate_blind_retry_max_tool_calls")
    declared: Optional[Dict[str, Any]] = None
    out: List[int] = []
    for key in keys:
        raw = cfg.get(key)
        if raw is None:
            if declared is None:
                from gan.framework.loader import load_gan_loop_config
                declared = load_gan_loop_config({})
            raw = declared.get(key)
        if raw is None:
            raise ValueError(
                f"{key!r} must be declared in gan/framework/loop.yaml: the evaluate "
                f"seat's tool-call caps are declared once, never defaulted in code")
        value = int(raw)
        if value <= 0:
            raise ValueError(f"{key!r} must be a positive int (got {value})")
        out.append(value)
    return out[0], out[1], out[2]


def _delivered_issues(ctx: Any) -> List[Dict[str, Any]]:
    """This round's issues MINUS retracted ones and RETIRED-key ones (docs/20 §6).

    The ONE seam every downstream consumer reads from: the planner injection, the
    next round's judging set, the ledger's ``raised`` counter, the feedback digest
    and the supernode's issue counts. ``eval.json`` deliberately keeps the FULL
    list (written earlier from ``ctx.issues``) as the audit trail, so a withdrawal
    is never erased -- only withheld from delivery.

    A RETIRED key (``issue_keys.RETIRED_KEYS``: the category was removed from the
    closed set because its claim is measured by the framework itself, e.g.
    ``calibration.*`` -> ``evaluator_stats.bias`` + the digest) is withheld for
    the same reason a retraction is: it cannot be acted on by anyone, so
    delivering it only buys a mandatory ``respond_issue`` and a ``declined``
    stance. Reachable on a RESUME of a run whose evaluator still spoke the old
    vocabulary -- the live path can no longer produce such a key.
    """
    from gan.framework.issue_keys import is_retired
    out: List[Dict[str, Any]] = []
    for it in (getattr(ctx, "issues", None) or []):
        if not isinstance(it, dict):
            continue
        if it.get("retracted"):
            continue
        if is_retired(it.get("issue_key")):
            continue
        out.append(it)
    return out


class GanLoop:
    def __init__(
        self,
        output_dir: str,
        domains: List[str],
        cfg: Any,
        planner: Any = None,
        evaluator: Any = None,
        task_runner: Callable[..., Node] = None,
        eval_runner: Optional[Callable[..., Node]] = None,
        anchor_ids: Optional[List[str]] = None,
        broker: Any = None,
        resume: bool = False,
        enable_checkpoint: bool = True,
        planner_factory: Optional[Callable[[int], Any]] = None,
        evaluator_factory: Optional[Callable[[int], Any]] = None,
        code_root: Optional[str] = None,
        ledger_writer: Optional[Any] = None,
        roots: Optional[Any] = None,
        token_budget_per_gen: Optional[int] = None,
    ):
        self.output_dir = os.path.abspath(output_dir)
        # B46 step-1 gate: the per-run WriterToken guards every decision-grade
        # artifact write (scores / design configs / checkpoints). build_gan_loop
        # mints one and threads it everywhere; a directly-constructed loop
        # auto-mints so legacy constructions keep working (the token gates the
        # WRITE API surface, it is not a secret).
        self.ledger_writer = ledger_writer or ledger_mod.open_run(self.output_dir)
        self.domains = list(domains)
        self.cfg = cfg
        self.planner = planner
        self.evaluator = evaluator
        # P1/P2 trust hardening (docs/19 §12.14): a module that failed once is
        # NOT re-attempted until its CONFIGURATION actually changes. The latch
        # stores the fingerprint of (effective cm_* keys, module bytes): a
        # change releases it, which is exactly "p/e keeps the latch for the
        # whole outer" (their writer is the once-per-outer self_improve)
        # without any outer-boundary plumbing.
        # The TASK seat is session-scoped inside ``CMSession`` (one failed
        # attempt per generation): its session is built by the task runner,
        # whose config path the loop does not own. (p/e latch table moved to
        # the kind-keyed `_cm_agent_latch`, docs/19 §12.17.)
        # The tables below are keyed by ``(role, seat, SCOPE)`` — scope is
        # "main" for the outer's seats and "eval" for the fixed-root
        # evaluation's own throwaway seat (docs/19 §12.45): those two seats
        # resolve DIFFERENT workspaces (``outer_<N>__<seat>`` vs
        # ``outer_<N>_eval__<seat>``), so a shared entry would let either seat
        # release the other's latch and overwrite its failure report. Scope is
        # part of the KEY only: a scope entry still persists across outers,
        # exactly like the main one.
        # Last settled "your CM module failed" facts per (role, seat, scope)
        # (docs/19 §12.14 feedback; seat keyed in §12.60-O): the next
        # self-improve session reads the MAIN/self_improve seat's entry
        # (``_cm_report_for``), falling back to any other seat of the role.
        # Before O the key was (role, scope) only, so the plan seat and the
        # self_improve seat of the same role overwrote each other's failure
        # report — the self-improve session could read a report written by a
        # seat it never repairs against.
        self._cm_assembly_report: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self._cm_policy_report: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        # kind-keyed fingerprint latch (docs/19 §12.17): one table for BOTH
        # agent-owned CM modules; entry shape {kind: {fp, stem, reason, ...}}.
        self._cm_agent_latch: Dict[Tuple[str, str, str],
                                   Dict[str, Dict[str, Any]]] = {}
        self.task_runner = task_runner
        # Separate runner for the fixed-root evaluation (docs/14 §5.5). It is
        # pinned to the run-persistent EVALUATION question set (held-out val
        # split, fixed ids, never re-sampled), so every supernode of the run is
        # measured on exactly the same questions. Falling back to the main-line
        # runner keeps offline smokes / legacy constructions working.
        self.eval_runner = eval_runner or task_runner
        self.broker = broker
        self.resume = bool(resume)
        self.enable_checkpoint = bool(enable_checkpoint)
        self.planner_factory = planner_factory
        self.evaluator_factory = evaluator_factory
        self.keep_workdirs = bool(cfg.get("loop.keep_workdirs", False))
        # Cost ledger (phases A/B, docs/10 §9): per-session cost records +
        # framework-rendered cost statements. ``cost.record_usage`` gates the
        # RUNTIME emit only -- the ledger still aggregates offline (A3).
        # ``cost.token_budget_per_gen`` is the statements' reference line here;
        # its clamp consumer arrives with the reserved-key phase (C).
        self.record_usage = bool(cfg.get("cost.record_usage", True))
        # Per-generation reference line for the plan/evaluate cost statements
        # AND the clamp ceiling threaded to _task_budget_keys. build_gan_loop
        # resolves the per-domain override (domains.yaml token_budget_per_gen
        # > loop.yaml cost.token_budget_per_gen) and passes it explicitly;
        # None keeps the loop.yaml global (legacy constructions).
        self.token_budget_per_gen = (
            token_budget_per_gen if token_budget_per_gen is not None
            else cfg.get("cost.token_budget_per_gen"))
        # Session cost records settled by THIS loop (outer summary + audit).
        self._session_costs: List[Dict[str, Any]] = []
        self.self_improve_max_tool_calls = int(cfg.get("loop.self_improve_max_tool_calls", 30))
        self.plan_max_tool_calls = int(cfg.get("loop.plan_max_tool_calls", 40))
        # The evaluate seat has its OWN budget: it must at minimum complete the
        # seat's mandatory checks, so reusing the planner's (smaller) plan
        # budget starves it. Its phases are DECLARED, not derived: the blind
        # phase explores and files issues, the reveal phase only finalizes
        # verdicts, and the three caps live in ONE file (loop.yaml) -- a partial
        # cfg inherits them, nothing invents one -- and ride the session's
        # audit event (``cost_keys_applied.evaluate_caps``), so a truncated
        # phase always traces to a value + its origin (docs/20 §9).
        (self.evaluate_max_tool_calls,
         self.evaluate_reveal_max_tool_calls,
         self.evaluate_blind_retry_max_tool_calls) = _evaluate_caps(cfg)
        self.tool_repeat_limit = int(cfg.get("loop.tool_repeat_limit", 3))
        self.patch_retry_k = int(cfg.get("loop.patch_retry_k", 2))
        # EXTRA attempts for a role session that died on a TRANSIENT upstream
        # failure (the retried session keeps the SAME genid, so no generation is
        # burnt). 0 = the pre-2026-11-27 behaviour.
        self.planner_retry_k = max(0, int(cfg.get("loop.planner_retry_k", 1)))
        # C batch: per-CALL tool budget stamped onto every refreshed role
        # instance (dispatch-level net lives in agent.llm_withtools; roles pass
        # the instance attribute through Role.run).
        self.tool_call_timeout_s = int(cfg.get("loop.tool_call_timeout_s", 600))
        # Ablation switches (docs/11_消融实验设计.md is the authority). B1 lives
        # under source_access.deny_deep (consumed by build.py -> AccessBroker);
        # everything else is read here and consumed in run() / the tool layer.
        self.ablation = {
            "disable_planner": bool(cfg.get("ablation.disable_planner", False)),
            "disable_evaluator": bool(cfg.get("ablation.disable_evaluator", False)),
            "disable_self_improve": bool(cfg.get("ablation.disable_self_improve", False)),
            "disable_planner_self_improve": bool(cfg.get("ablation.disable_planner_self_improve", False)),
            "disable_evaluator_self_improve": bool(cfg.get("ablation.disable_evaluator_self_improve", False)),
            "task_only_single_round": bool(cfg.get("ablation.task_only_single_round", False)),
            "disable_blind": bool(cfg.get("ablation.disable_blind", False)),
            "feedback_numeric_only": bool(cfg.get("ablation.feedback_numeric_only", False)),
            "feedback_no_diff_summary": bool(cfg.get("ablation.feedback_no_diff_summary", False)),
            "feedback_benchmark_score_only": bool(cfg.get("ablation.feedback_benchmark_score_only", False)),
            "trajectory_visibility": str(cfg.get("ablation.trajectory_visibility", "parent")),
        }
        self.code_root = os.path.abspath(code_root) if code_root else None
        # Split layout (docs/12): per-owner repo roots; single layout == code_root.
        from gan.framework.repo_roots import RepoRoots
        self.roots = roots if roots is not None else RepoRoots.single(self.code_root)
        # The rolling mirrors below carry PARENT-CHILD semantics only --
        # they are refreshed at parent selection (from parent.meta) and are NEVER
        # written at settle time. The durable per-round record lives on the child
        # node meta (``feedback`` / ``feedback_digest`` / ``receipt``), which the
        # next selection reads back -- so nothing here needs checkpointing.
        self._parent_receipt: Optional[Dict[str, Any]] = None
        # Per-role self receipts: one entry per role, so a role can never render
        # another role's receipt.
        self._self_receipts: Dict[str, Dict[str, Any]] = {}
        # Per-role design as it was BEFORE this outer's self-improve sessions
        # ran. The exit heal compares against it to tell a name the session
        # DROPPED from one that was never declared -- restoring the former is the
        # reverse-dangling alignment, restoring the latter would be a guess.
        # In-memory only (no disk write, no checkpoint).
        self._self_design_pre: Dict[str, Dict[str, Any]] = {}
        # Names stripped from a role design by the STARTUP repair; merged
        # into that role's first self receipt so the actionable note reaches it
        self.preflight_design_stripped: Dict[str, list] = {}
        # run-attempt id: identifies THIS loop instantiation (one per outer worker /
        # in-process run). Outer-level trajectory files are keyed by it so that
        # re-running an outer never truncates or mixes a previous attempt's traces.
        self._attempt = uuid.uuid4().hex[:8]
        # role self-edit commits made by this run (audit)
        self._role_commits: Dict[str, str] = {}
        # Frozen after role restoration at outer entry. Inner/challenge records
        # must remain attributed to the design that actually ran them, even
        # though self-improve mutates the live design before supernode write.
        self._outer_versions: Dict[str, Optional[str]] = {}
        # -- outer-level selection (docs/14) ---------------------------------
        self.outer_select_enabled = bool(cfg.get("outer_select.enabled", False))
        self.tournament_k = int(cfg.get("outer_select.tournament_k", 3))
        self.restore_max_tries = int(cfg.get("outer_select.restore_max_tries", 3))
        self.heal_tool_overlap = float(cfg.get("outer_select.heal_tool_overlap", 0.5))
        self.cold_start_min = int(cfg.get("mome.cold_start_min", 10))
        self.reference_window = int(cfg.get("mome.reference_window", 10))
        if self.reference_window < self.cold_start_min:
            raise ValueError(
                f"mome.reference_window ({self.reference_window}) must be >= "
                f"mome.cold_start_min ({self.cold_start_min}); otherwise the "
                f"rolling reference window can never reach the cold-start "
                f"threshold and outer parent selection is permanently disabled")
        self.novelty_k = int(cfg.get("mome.novelty_k", 5))
        self.max_elites_per_cell = int(cfg.get("mome.max_elites_per_cell", 3))
        # -- cross-outer issue ledger (gan/framework/issue_ledger.py) ---------
        # The ledger is what makes "still unfixed after N outers" visible; the
        # carrier is ``ckpt/issues/ledger.json`` keyed by the closed issue_key
        # vocabulary. ``carried_limit`` bounds the prompt block (one line per
        # key), and ``not_actionable_stances`` is the count of declined stances
        # after which a key stops being routed to the planner.
        self.issue_ledger_enabled = bool(cfg.get("issues.ledger_enabled", True))
        self.issue_carried_limit = int(cfg.get("issues.carried_limit", 6))
        self.issue_not_actionable_stances = max(
            1, int(cfg.get("issues.not_actionable_stances", 2)))
        # Thresholds for the mechanical issue checkers (gan/framework/issue_checks.py).
        self.issue_check_params: Dict[str, float] = {
            # NO ``cost_ratio``: the absolute-spend criterion was deleted
            # (docs/20 §6.23). ``cost.concentration`` replaces it with a
            # self-referential measurement (this run's own distribution).
            "concentration_share":
                float(cfg.get("issues.check.concentration_share", 0.50)),
            "concentration_ratio":
                float(cfg.get("issues.check.concentration_ratio", 5.0)),
            "concentration_min_questions":
                int(cfg.get("issues.check.concentration_min_questions", 6)),
            "bias_share": float(cfg.get("issues.check.bias_share", 0.65)),
            # The truth-relative half of the same criterion (``_bias``): the
            # prediction must also exceed the label's ACTUAL share by this much.
            # 0.15 == bias_share - 0.5, so a balanced run is judged exactly as
            # before and the term only bites on a skewed label set.
            "bias_margin": float(cfg.get("issues.check.bias_margin", 0.15)),
            "constant_share": float(cfg.get("issues.check.constant_share", 0.99)),
            "min_samples": int(cfg.get("issues.check.min_samples", 10)),
            "constant_min_samples": int(cfg.get("issues.check.constant_min_samples", 6)),
            "repeat_min": int(cfg.get("issues.check.repeat_min", 3)),
            "discrimination_margin":
                float(cfg.get("issues.check.discrimination_margin", 0.05)),
            "discrimination_z":
                float(cfg.get("issues.check.discrimination_z", 1.28)),
            "dead_end_share": float(cfg.get("issues.check.dead_end_share", 0.5)),
            # REPLACED `dead_end_repeat_share` 0.35 on 2026-11-17 (docs/20): that
            # signal had an INVERTED sign -- the state key carries the facing, so
            # a turning step always changes it, and it fired on 12/12
            # generations of the best arm while missing the spinning one. The
            # replacement counts CYCLES (already-tried (state, action) pairs).
            # The old key is no longer read: drop it from any saved override.
            "dead_end_revisit_share": float(
                cfg.get("issues.check.dead_end_revisit_share", 0.4)),
            "degenerate_revisit_share": float(
                cfg.get("issues.check.degenerate_revisit_share", 0.8)),
            "behavior_min_episodes": int(
                cfg.get("issues.check.behavior_min_episodes", 4)),
            # process.missing-record's archive-integrity floor (2026-11-26;
            # the origin line shipped the param DEFAULT-only -- loop.yaml had
            # no key and this dict never read it, so the override was dead).
            "min_rows_per_step": float(
                cfg.get("issues.check.min_rows_per_step", 1.0)),
        }
        self.eval_samples = int(cfg.get("eval.eval_samples", 3))
        self.eval_base_ref = str(cfg.get("eval.eval_base", "eval_base"))
        # The evaluation question set (docs/14 §5.5): a held-out subset with a
        # run-persistent anchor core, resolved by ``build.py`` from
        # ``ckpt/sample_seed.json``. Empty = no dedicated set (legacy behaviour:
        # the evaluation reuses the main-line runner's sampling).
        self.eval_subset = str(cfg.get("eval.subset", "") or "")
        self.eval_anchor_k = int(cfg.get("eval.anchor_k", 0) or 0)
        # MAIN-LINE anchor core (``sampling.anchor_k``: ckpt/sample_seed.json
        # ``anchor_ids``). It is the ONLY part of a generation's question sample
        # that is identical across generations, so the inner-stagnation verdict
        # is judged on its correct COUNT (R4) instead of ``benchmark.mean``
        # (whose question set is re-drawn per generation). Empty when anchors are
        # off -- the verdict then falls back to the score comparison.
        self.anchor_ids = [str(a) for a in (anchor_ids or [])]
        # Per-batch wall-clock budget for the fixed-root evaluation (s). 0/None =
        # unbounded. Checked BETWEEN rounds (a single in-flight round cannot be
        # interrupted in-process, so a hung round still overruns).
        self.eval_timeout_s = float(cfg.get("eval.eval_timeout_s", 0) or 0.0)
        # docs/14 §3.3 / §4.3: bucket specs + fitness weights are config-driven.
        # int bucket values assert the built-in count (fail loud on mismatch);
        # list values are explicit boundaries. Resolved eagerly so a bad config
        # refuses the run at construction instead of silently degrading.
        # `mome.z_buckets` was retired with the eval-point channel: refuse a
        # stale override instead of silently accepting a key with no consumer.
        if cfg.get("mome.z_buckets") is not None:
            raise ValueError(
                "mome.z_buckets was retired (docs/20 §6.30); remove it from "
                "loop.yaml overrides -- the z axis is a constant compatibility "
                "slot in the cell key, not a configurable bucket")
        from gan.framework.archive import resolve_buckets
        self.buckets = resolve_buckets(cfg.get("mome.x_buckets"),
                                       cfg.get("mome.y_buckets"))
        self.beta_variance = float(cfg.get("fitness.beta_variance", 0.1))
        self.lambda_novelty = float(cfg.get("fitness.lambda_novelty", 0.2))
        self.w1_calibration = float(cfg.get("fitness.w1_calibration", 0.6))
        self.w2_verdict_stability = float(cfg.get("fitness.w2_verdict_stability", 0.4))
        self.challenge_fitness_enabled = bool(
            cfg.get("challenge.fitness.enabled", False)) and bool(
                self.domains and self.domains[0] == "imo_proof")
        self.challenge_fitness_min_supported = int(
            cfg.get("challenge.fitness.min_supported", 30))
        self.challenge_fitness_min_determinate_rate = float(
            cfg.get("challenge.fitness.min_determinate_rate", 0.8))
        self.challenge_lambda_p = float(cfg.get("challenge.fitness.lambda_p", 0.10))
        self.challenge_lambda_e = float(cfg.get("challenge.fitness.lambda_e", 0.05))
        self.challenge_lambda_precision = float(
            cfg.get("challenge.fitness.lambda_precision", 0.05))
        self.challenge_val_min_delta = cfg.get("challenge.val_min_delta")
        self.challenge_noop_repeats = max(0, int(
            cfg.get("challenge.pilot_noop_repeats", 0) or 0))
        self._archive: Any = None
        self._outer_select_rng = random.Random()
        self.cooldown_window = int(cfg.get("outer_select.cooldown_window", 3))
        self._selected_history: Dict[int, int] = {}
        self._parent_supernode: Optional[Dict[str, Any]] = None
        os.makedirs(self.output_dir, exist_ok=True)
        self.task_tree = TreeStore(self.output_dir, "task").load()
        self.planner_tree = TreeStore(self.output_dir, "planner").load()
        self.evaluator_tree = TreeStore(self.output_dir, "evaluator").load()
        self._gen_counter = self._max_int_genid() + 1
        # rolling state
        self._parent_feedback: Optional[Dict[str, Any]] = None
        self._parent_digest: Optional[str] = None
        # Kept assigned + checkpointed only for state-file back-compat; the
        # digest reads the selected parent's meta instead.
        self._prev_predicted: Optional[float] = None
        self._prev_benchmark: Optional[float] = None
        self._digests: List[str] = []
        self._advantages: List[float] = []
        self._start_outer = 1
        self._start_inner = 1
        # Human-readable task description for the task domain (framework-injected;
        # NOT part of the evolvable design). Used by planner/evaluator prompts.
        self.task_brief = ""
        if self.domains:
            try:
                self.task_brief = resolve_domain(load_registry(), self.domains[0]).get("task_brief") or ""
            except Exception as e:
                # A resolution failure (broken registry / schema) must abort the
                # run — silently degrading the whole run to an empty task brief
                # would strip every prompt of its task definition with zero signal.
                # (Domains may legitimately declare no task_brief: an empty value
                # stays allowed and is recorded below.)
                raise RuntimeError(
                    f"cannot resolve task_brief for domain {self.domains[0]!r}: {e} "
                    f"— the framework-injected task definition is missing, the run "
                    f"cannot proceed"
                ) from e
            if not self.task_brief:
                self.log_event({"type": "task_brief_missing", "domain": self.domains[0]})

        # -- per-domain issue-key scope (gan/framework/issue_keys.py) --------
        # The vocabulary is partitioned by DOMAIN NAME (universal keys + the
        # keys specific to this domain), and the evaluator is handed the
        # filtered list WITH meanings -- the flat tool enum says nothing about
        # applicability, which is how a label-less domain accumulated 22
        # `policy.accept-bias` + 29 label-only contract raises that no checker
        # could ever settle. Resolution needs only the name; the
        # contract is resolved for the instruction TEXT (it explains why the
        # list looks like this). A domain with no key of its own is supported:
        # the list is then exactly the universal set.
        self.issue_domain: Optional[str] = self.domains[0] if self.domains else None
        self.output_contract: Dict[str, Any] = {}
        if self.issue_domain:
            try:
                self.output_contract = resolve_domain(
                    load_registry(), self.issue_domain).get("output_contract") or {}
            except Exception as e:  # noqa: BLE001 -- scope only, never the run
                self.output_contract = {}
                self.log_event({"type": "issue_scope_unresolved",
                                "domain": self.issue_domain, "error": str(e)[:200]})
        self.issue_keys_for_domain: tuple = issue_keys.keys_for_domain(
            self.issue_domain, self.output_contract)
        self.issue_glossary: str = issue_keys.prompt_block(
            self.issue_domain, self.output_contract)
        self.log_event({"type": "issue_scope",
                        "domain": self.issue_domain,
                        "kind": (self.output_contract or {}).get("kind"),
                        "keys": len(self.issue_keys_for_domain),
                        "universal": len(issue_keys.universal_keys()),
                        "specific": list(issue_keys.domain_specific_keys(
                            self.issue_domain))})
        # ------------------------------------------------------------------
        # CHALLENGE (docs/21): the evaluator may author a same-family fresh
        # question about a defect it found; a mechanical adjudicator then decides
        # from the child's own episode. Default OFF -- and "off" must be
        # INDISTINGUISHABLE from the pre-docs/21 framework, so everything below
        # only computes state and never touches a report when disabled.
        #
        # Startup fail-closed (docs/21 §4.1): the train batch must still fit
        # anchor_k + max_k + random_min inside num_samples. Refusing here beats
        # silently dropping a challenge slot (a challenge that never runs looks
        # exactly like one that was answered).
        # ------------------------------------------------------------------
        self.challenge_enabled = bool(cfg.get("challenge.enabled", False))
        self.challenge_domain = (self.domains[0] if self.domains else "")
        from gan.framework.challenge_questions import challenge_limits
        self.challenge_max_k, self.challenge_random_min = challenge_limits(
            cfg, self.challenge_domain)
        self.challenge_progression_tol = float(cfg.get("challenge.progression_tol", 0.0) or 0.0)
        self.challenge_metrics_cfg = {
            "min_supported": int(cfg.get("challenge.metrics.min_supported", 30) or 30),
            "min_determinate_rate": float(
                cfg.get("challenge.metrics.min_determinate_rate", 0.8) or 0.8),
        }
        self.challenge_weights = {
            "precision": float(cfg.get("challenge.metrics.weights.precision",
                                       _challenge_metrics.DEFAULT_WEIGHTS["precision"]) or 0.0),
            "actionability": float(cfg.get("challenge.metrics.weights.actionability",
                                           _challenge_metrics.DEFAULT_WEIGHTS["actionability"]) or 0.0),
            "calibration": float(cfg.get("challenge.metrics.weights.calibration",
                                         _challenge_metrics.DEFAULT_WEIGHTS["calibration"]) or 0.0),
        }
        # THE WIRED PATH (docs/21 §16). One term only -- the claim accuracy --
        # blended into ``verdict_stability`` with a sample-size anneal. Read here
        # so a design/CLI change moves one place; the inertness rule is that with
        # no settled challenge the blend returns the un-blended number EXACTLY.
        self.challenge_diagnose = bool(cfg.get("challenge.metrics.diagnose", True))
        self.challenge_fitness_cfg = {
            "weight_max": float(cfg.get("challenge.metrics.fitness.weight_max", 0.10) or 0.0),
            "shrink_n0": float(cfg.get("challenge.metrics.fitness.shrink_n0", 10.0) or 0.0),
            "min_outer": int(cfg.get("challenge.metrics.fitness.min_outer", 3) or 0),
            "determinate_min": float(
                cfg.get("challenge.metrics.fitness.determinate_min", 0.8) or 0.0),
        }
        self._challenge_cfg_state = {"authorable": False, "reason": "disabled"}
        # Closed vocabularies the author may use (empty when authoring is off).
        self._challenge_defect_classes: List[str] = []
        self._challenge_families: List[str] = []
        if self.challenge_enabled:
            from gan.framework import challenge_questions as _cq

            _state = {"authorable": False, "reason": ""}
            try:
                _dcfg = resolve_domain(load_registry(), self.challenge_domain) or {}
            except Exception as e:  # noqa: BLE001 -- resolution failure = not authorable
                _dcfg = {}
                _state["reason"] = f"domain registry error: {e}"
            if not _state["reason"]:
                _ok_auth, _why = _cq.authorable(self.challenge_domain, _dcfg)
                _state = {"authorable": _ok_auth, "reason": _why}
            self._challenge_cfg_state = _state
            # The AUTHOR cannot infer these two closed vocabularies from the
            # report: measured 2026-11-19 (first real round) the evaluator filed
            # `defect_class="no_progress_loop"` on `family="balrog_babyai"` --
            # both plausible, both unusable -- and the tool then fail-OPENED
            # because it resolved the vocabulary by importing domain code in a
            # child that has no `domains` package. They are therefore computed
            # HERE (worker side, where the domain is importable) and ride the
            # broker mirror to both the instruction and the tool.
            _classes = list(_challenge_adjudication.supported_classes_for(
                self.challenge_domain))
            _space = (_dcfg or {}).get("challenge_space") or {}
            _params = (_space.get("params") if isinstance(_space, dict) else None) or {}
            _families = sorted(str(f) for f in _params) if isinstance(_params, dict) else []
            self._challenge_defect_classes = _classes
            self._challenge_families = _families
            if _state["authorable"] and (not _classes or not _families):
                self._challenge_cfg_state = {
                    "authorable": False,
                    "reason": ("no_adjudicable_defect_class" if not _classes
                               else "no_family_band_declared")}
                _state = self._challenge_cfg_state
            if _state["authorable"]:
                # The batch size belongs to the RUNNER (it is what the harness is
                # told), so the budget is checked against it instead of a second
                # copy of the number living here. Offline / loop-only
                # constructions have no runner batch to check: the fact is
                # recorded, never silently assumed to fit.
                _n = int(getattr(self.task_runner, "num_samples", 0) or 0)
                if _n <= 0:
                    self.log_event({"type": "challenge_budget_unverified",
                                    "reason": "no task_runner batch size in scope"})
                else:
                    try:
                        _cq.batch_budget_check(
                            k=self.challenge_max_k, num_samples=_n,
                            anchor_k=self._challenge_anchor_k(_dcfg, _n),
                            random_min=self.challenge_random_min)
                    except Exception as e:  # noqa: BLE001 -- fail closed, never truncate
                        raise RuntimeError(
                            f"challenge batch budget refused: {e}") from e
            else:
                # Authorable=False is NOT fatal: the run proceeds with authoring
                # off and SAYS so once, so "enabled but nothing ever proposed" is
                # answerable from events instead of from silence.
                self.log_event({"type": "challenge_unavailable",
                                "domain": self.challenge_domain,
                                "reason": _state["reason"]})
            self.log_event({
                "type": "challenge_config", "enabled": True,
                "max_k": self.challenge_max_k,
                "authorable": _state["authorable"],
                "reason": _state["reason"],
            })
        # Mirror onto the broker so the AUTHORING TOOLS (which run in the role
        # child and read `context.challenge_config()`) see the same answer. An
        # unmirrored value reads as "disabled" there -- the B1 lesson. The
        # boolean is LOGGED because a broker object without the slot (a proxy, a
        # stub) would otherwise fail silently: the tools would refuse every
        # proposal and the ledger would simply stay empty.
        _mirrored = bool(broker is not None and hasattr(broker, "challenge"))
        if _mirrored:
            broker.challenge = {
                "enabled": self.challenge_enabled,
                "domain": self.challenge_domain,
                "max_k": self.challenge_max_k,
                "authorable": bool(self._challenge_cfg_state.get("authorable")),
                "reason": str(self._challenge_cfg_state.get("reason") or ""),
                # Closed vocabularies for the author + the tool's own check.
                "defect_classes": list(self._challenge_defect_classes),
                "families": list(self._challenge_families),
            }
        if self.challenge_enabled:
            self.log_event({"type": "challenge_broker_mirror",
                            "applied": _mirrored,
                            "broker": type(broker).__name__ if broker is not None else None})
        # Ledger handle: the run's BLIND challenge lifecycle (locked ->
        # materialized -> reserved -> consumed -> settled). Loaded lazily so a
        # disabled run never touches the file. NOTE the name: `_challenge_data`
        # is the ACCESSOR, so the cache cannot share its name -- an attribute
        # shadowing the method turned every call into "dict is not callable".
        self._challenge_cache: Optional[Dict[str, Any]] = None
        # Last challenge-val column (also stamped on the supernode): kept here so
        # the current outer can be read without re-opening the supernode file.
        self._challenge_val_last: Dict[str, Any] = {}

    # -- helpers -----------------------------------------------------------
    def _max_int_genid(self) -> int:
        mx = -1
        for k in self.task_tree.nodes:
            try:
                mx = max(mx, int(k))
            except (TypeError, ValueError):
                continue
        return mx

    def log_event(self, event: Dict[str, Any]) -> None:
        from utils import trajectory_log
        trajectory_log.append(paths.events_path(self.output_dir), event)

    def _parent_summary(self, parent: Node) -> Dict[str, Any]:
        return {
            "genid": parent.genid,
            "parents": parent.parents,
            "depth": parent.depth,
            "children": parent.children,
            "score": parent.value.score,
            "scores": parent.scores,
            "modify_depth": parent.modify_depth,
        }

    def _initial_task_config(self) -> Dict[str, Any]:
        # The model is NOT part of the evolvable design any more; it is resolved
        # centrally by gan/framework/models.py and injected by the runner.
        # Generation-0 prompt comes from gan/design/seeds/task.md, through the
        # SAME helper the planner/evaluator self-designs use.
        #
        # docs/19 §12.69: a PRE-SEEDED root design is AUTHORITATIVE. The
        # planner/evaluator seeds already obey that rule (their store file is
        # the authority and is never re-seeded), but the TASK root did not:
        # generation 0 always ran the code seed, so nobody could pre-set the
        # reserved ``cost`` slot — the only way to a non-default task CM mode
        # was to wait for a planner session to ``set_config`` it. Reading
        # ``design/task/initial/config.json`` when present gives the task root
        # the same contract (and makes a task-side CM round reproducible
        # instead of dependent on a planner's whim).
        try:
            from gan.design.store import DesignStore
            from gan.design.schema import normalize_config
            _store = DesignStore(paths.design_root(self.output_dir))
            _root = _store.path("task", "initial")
            if os.path.isfile(_root):
                return normalize_config(_store.load("task", "initial"))
        except Exception as exc:  # noqa: BLE001 -- a pre-seed must never fail silent
            soft_fail(f"pre-seeded task root design ignored "
                      f"({type(exc).__name__}: {exc})",
                      event_path=paths.events_path(self.output_dir))
        return initial_config("task")

    def _parent_config(self, parent: Optional[Node]) -> Dict[str, Any]:
        cd = parent.meta.get("config_dict") if (parent is not None and parent.meta) else None
        cfg = deepcopy(cd) if cd else self._initial_task_config()
        # Fold legacy slot names so a resumed pre-unification checkpoint
        # cannot pass ``skills``/``eval_points`` down the inheritance chain
        from gan.design.schema import normalize_config
        return normalize_config(cfg)

    # -- ablation helpers (docs/11) ---------------------------------------
    def _ab(self, key: str) -> bool:
        """Ablation switch accessor (docs/11_消融实验设计.md)."""
        return bool(self.ablation.get(key, False))

    def _empty_plan_result(self, parent_cfg: Dict[str, Any]) -> Dict[str, Any]:
        """A1/A6: a no-op plan result that runs the task on the parent config.

        Satisfies every downstream ``plan_result.get(...)`` consumer
        (``_make_receipt`` / ``build_diff_summary`` / ``_settle_feedback_digest``)
        with empty structural fields -- no planner session ever ran.
        """
        cfg = deepcopy(parent_cfg) if isinstance(parent_cfg, dict) else self._initial_task_config()
        return {
            "records": [],
            "responses": [],
            # Mirrors the real plan result's shape (docs/21): a no-planner arm
            # answers nothing, and the loop's challenge settle step must read a
            # KEY, not a special case.
            "challenge_responses": [],
            "config": cfg,
            "patch": "",
            "patch_proposed": "",
            "patch_rejection": None,
            "attempts": 0,
            "truncated": False,
            "patch_repeated": False,
            "patch_retries_spent": False,
            "token_budget_exhausted": False,
        }

    def _traj_vis(self, own: List[Any], parents: List[Any]) -> List[Any]:
        """D-group: resolve the visible trajectory genids for a seat.

        ``own`` = genids this seat directly owns (e.g. the current generation for
        evaluate), ``parents`` = the parent history. The baseline ("parent") is
        the seat's default set; "current" drops the parent history; "all" unions
        every existing non-initial generation.
        """
        vis = str(self.ablation.get("trajectory_visibility", "parent"))
        if vis == "current":
            return [g for g in list(own) if g is not None]
        if vis == "all":
            all_gens = [n.genid for n in self.task_tree.nodes.values()
                        if str(n.genid) != "initial"]
            out: List[Any] = []
            for g in list(own) + list(parents) + all_gens:
                if g is not None and g not in out:
                    out.append(g)
            return out
        # "parent" (baseline): own + parents, deduped, order-preserving
        out = []
        for g in list(own) + list(parents):
            if g is not None and g not in out:
                out.append(g)
        return out

    def _run_task_only_single_round(self) -> TreeStore:
        """A6: run the gen0 task agent once (seed config), archive, score, return.

        The lowest baseline -- measures the TOTAL gain of the whole evolution
        mechanism. No planner, no evaluator, no inner/outer loop: exactly one
        task generation on the generation-0 seed config.
        """
        from gan.framework import code_repo
        parent = self.task_tree.get("initial")
        genid = self._gen_counter
        self._gen_counter += 1
        # The regular loop pins ``outer_<O>_base`` at the top of each outer, but
        # A6 returns BEFORE that loop -- yet ``_align_code_base`` resolves the
        # initial parent to exactly that ref. Without this pin the checkout fails
        # with ``pathspec 'outer_1_base' did not match`` (A6 died in 18s in the
        # 2026-10-22 matrix). Pin the entry HEAD here, once, idempotently.
        self._pin_outer_base(1)
        base = self._align_code_base(parent, 1, genid)
        plan_result = self._empty_plan_result(self._initial_task_config())
        try:
            child = self.task_runner(plan=plan_result, parent=parent,
                                     genid=genid, base=base)
        except code_repo.RepoIntegrityError:
            raise
        except Exception as e:
            self._archive_invalid("task_runner_failed", parent, [parent], genid,
                                  str(e), outer=1, inner=1)
            return self.task_tree
        if child is None:
            self._archive_invalid("task_runner_none", parent, [parent], genid,
                                  outer=1, inner=1)
            return self.task_tree
        child.parents = [parent.genid]
        child.parent_genid = parent.genid
        child.meta["config_dict"] = plan_result["config"]
        self._finalize_child(child, parent)
        try:
            trajectory.collect(child.meta.get("run_dir", ""), f"gan_{genid}",
                               self.output_dir, 1, genid)
        except Exception as e:
            soft_fail(f"A6 trajectory archive failed for genid {genid}: {e}")
        self.task_tree.add_node(child)
        self._append_score(child)
        self.log_event({"type": "ablation_task_only", "genid": genid,
                        "score": child.value.score,
                        "score_status": child.value.score_status})
        return self.task_tree


    def _build_packet(self, child: Node, ctx: Any) -> RewardPacket:
        return RewardPacket(
            numeric={
                "benchmark": child.value.score,
                "delta_vs_parent": child.meta.get("delta_vs_parent"),
                "cost_tokens": child.value.cost_tokens,
                "cost_wallclock_s": child.value.cost_wallclock_s,
                "score_status": child.value.score_status,
                "evaluated_coverage": child.value.evaluated_coverage,
                "sample_completion": child.value.sample_completion,
            },
            textual={
                # No role-authored qualitative block ships today: every finding
                # (including process quality) is an issue with a key, a severity
                # and evidence. The field stays for packet-schema compatibility.
            },
            penalties=dict(getattr(ctx, "penalties", {}) or {}),
        )

    # -- issue identity: genid prefix + cross-outer carry-over --------------
    @staticmethod
    def _parent_issue_id_map(parent_feedback: Optional[Dict[str, Any]]) -> Dict[str, str]:
        """bare id (``i-1``) -> qualified id (``g9/i-1``) for the PARENT's issues."""
        out: Dict[str, str] = {}
        for it in ((parent_feedback or {}).get("issues") or []):
            if not isinstance(it, dict):
                continue
            iid = str(it.get("issue_id") or "").strip()
            if not iid:
                continue
            out.setdefault(iid.rsplit("/", 1)[-1], iid)
        return out

    def _qualify_issue_ids(self, ctx: Any, genid: Any,
                           parent_feedback: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Namespace this round's issue ids by GENERATION (``g<genid>/i-1``).

        ``issue_id`` is a per-round handle: it restarts at ``i-1`` whenever a
        round has no parent issue list to continue (a fresh outer, a branch off
        ``initial``), so two rounds of DIFFERENT outers can both hold ``i-1``.
        Nothing downstream could tell them apart, which is exactly why the loop
        used to strip a cross-outer parent's issues wholesale. Stamping the
        generation makes the handle globally unique, so carrying issues across an
        outer no longer collides.

        The prefix is applied HERE, by the framework, and not by the evaluator:
        an id the model invents is not an identity (the same reason the design
        stamp and the receipt facts are framework-owned). Verdict and response
        references are then normalized back to the qualified form, so a model
        that echoes a bare ``i-1`` still lands on the right issue instead of
        silently becoming ``unjudged``.
        """
        prefix = f"g{genid}/"
        renamed: List[str] = []
        seen: Dict[str, int] = {}
        for it in (getattr(ctx, "issues", []) or []):
            if not isinstance(it, dict):
                continue
            raw = str(it.get("issue_id") or "").strip()
            if not raw:
                continue
            qid = raw if "/" in raw else prefix + raw
            seen[qid] = seen.get(qid, 0) + 1
            if seen[qid] > 1:
                # A duplicate handle would make the verdict map ambiguous (later
                # writes win silently), so it is disambiguated and logged rather
                # than left to corrupt the classification.
                qid = f"{qid}-dup{seen[qid]}"
                renamed.append(qid)
            it["issue_id"] = qid
        norm = self._normalize_issue_refs(getattr(ctx, "fix_verdicts", []),
                                          "issue_id", parent_feedback)
        return {"renamed": renamed, "verdict_refs_normalized": norm}

    def _normalize_issue_refs(self, items: Any, id_key: str,
                              parent_feedback: Optional[Dict[str, Any]]) -> int:
        """Rewrite bare ``i-N`` references to the parent's qualified ids."""
        pmap = self._parent_issue_id_map(parent_feedback)
        fixed = 0
        for it in (items or []):
            if not isinstance(it, dict):
                continue
            iid = str(it.get(id_key) or "").strip()
            if not iid or "/" in iid:
                continue
            qid = pmap.get(iid)
            if qid:
                it[id_key] = qid
                fixed += 1
        return fixed

    def _normalize_plan_issue_refs(self, plan_result: Dict[str, Any],
                                   parent_feedback: Optional[Dict[str, Any]]) -> int:
        """Same normalization for the planner's side (responses + records)."""
        if not isinstance(plan_result, dict):
            return 0
        fixed = self._normalize_issue_refs(plan_result.get("responses"),
                                           "issue_id", parent_feedback)
        for rec in (plan_result.get("records") or []):
            if isinstance(rec, dict) and rec.get("op") == "respond_issue" \
                    and self._normalize_issue_refs([rec], "issue_id", parent_feedback):
                fixed += 1
        return fixed

    def _carried_over(self, audience: str) -> List[Dict[str, Any]]:
        """The ledger's open issues, or ``[]`` (disabled / unreadable / empty).

        Advisory by construction: a broken ledger must never cost a round.
        """
        if not self.issue_ledger_enabled:
            return []
        try:
            from gan.framework import issue_ledger
            return issue_ledger.carried_over(
                self.output_dir, limit=self.issue_carried_limit, audience=audience)
        except Exception as e:  # noqa: BLE001 -- advisory sink
            soft_fail(f"issue ledger read failed: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="issue_ledger_read_failed")
            return []

    def _settle_feedback_digest(
        self,
        plan_result: Dict[str, Any],
        ctx: Any,
        genid: Any,
        parent_feedback: Optional[Dict[str, Any]],
        parent_meta: Optional[Dict[str, Any]],
    ) -> Optional[str]:
        """Build the TEXT digest pairing THIS round's planner responses with the
        SELECTED parent's issues (parent-child semantics; the planner
        session whose ``plan_result`` we are settling responded to exactly these
        issues). Calibration reads the parent's persisted predicted/benchmark
        (per-node) instead of loop-local rolling values.

        ``diff_summary`` is NOT an input: the planner-action inventory rides its
        own named projection (the ``feedback.diff_summary`` JSON block, written
        by the caller alongside this digest), not the calibration narrative."""
        if not parent_feedback:
            return None
        prev_issues = parent_feedback.get("issues") or []
        if not prev_issues:
            return None
        digest = build_feedback_digest(
            issues=prev_issues,
            # The ONLY planner→evaluator projection of issue
            # responses — free-text `feedback` never reaches the reward module.
            responses=project_responses_for_evaluator(plan_result.get("responses") or []),
            verdicts=getattr(ctx, "fix_verdicts", []) or [],
            predicted_score=(parent_meta or {}).get("predicted_score"),
            benchmark_score=(parent_meta or {}).get("benchmark_score"),
            # The patch outcome is session-level fact; a rejected patch means
            # "acted" stances above may not have materialized (rendered as a tail
            # line by the digest builder).
            patch_outcome={"rejected": bool(plan_result.get("patch_rejection")),
                           "attempts": plan_result.get("attempts", 0)},
            # The label rides the digest HEADER: the self_improve view
            # concatenates the last digests, and without it they cannot be
            # attributed to their planner rounds.
            round_label=str(genid),
        )
        run_dir = paths.runs_dir(self.output_dir, genid)
        os.makedirs(run_dir, exist_ok=True)
        with open(os.path.join(run_dir, "feedback_digest.md"), "w", encoding="utf-8") as f:
            f.write(digest)
        self._digests.append(digest)
        self.log_event({"type": "feedback_digest", "genid": genid, "bytes": len(digest)})
        return digest

    # -- scoring / failure handling ---------------------------------------
    def _design_hash(self, role: str) -> Optional[str]:
        """sha256 of the role's design config content (docs/13 §2.2).

        Advisory: a missing/unparseable design yields None (the stamp is
        evidence, never a hard gate).
        """
        try:
            from gan.design.store import DesignStore
            cfg = DesignStore(paths.design_root(self.output_dir)).load(role)
            data = json.dumps(cfg, sort_keys=True, ensure_ascii=False, default=str)
            return hashlib.sha256(data.encode("utf-8")).hexdigest()
        except Exception:  # noqa: BLE001 -- advisory stamp
            return None

    def _capture_outer_versions(self, outer: int) -> Dict[str, Optional[str]]:
        """Freeze active role design/code versions for one outer."""
        from gan.framework import code_repo
        roles_commit = None
        roles_root = self._roles_root()
        if roles_root:
            try:
                roles_commit = code_repo.current_commit(roles_root)
            except Exception:  # noqa: BLE001 -- advisory metadata
                roles_commit = None
        self._outer_versions = {
            "planner_design_hash": self._design_hash("planner"),
            "evaluator_design_hash": self._design_hash("evaluator"),
            "planner_commit": roles_commit,
            "evaluator_commit": roles_commit,
        }
        self.log_event({"type": "outer_versions_frozen", "outer": outer,
                        **self._outer_versions})
        return dict(self._outer_versions)

    def _frozen_role_version(self, role: str) -> str:
        """Version identity required by challenge credit attribution (§2.10)."""
        design = self._outer_versions.get(f"{role}_design_hash")
        commit = self._outer_versions.get(f"{role}_commit")
        if design and commit:
            return f"{design}@{commit}"
        return str(design or commit or "unknown")

    def _impute_score(self, parent: Optional[Node]) -> Optional[float]:
        """Impute a missing benchmark score: siblings' median, else parent score."""
        if parent is None:
            return None
        sibs = [
            n.value.score for n in self.task_tree.nodes.values()
            if n.parent_genid == parent.genid
            and n.value.score is not None
            and n.value.score_status in _MEASURED
        ]
        if len(sibs) >= 2:
            return float(statistics.median(sibs))
        return parent.value.score

    def _finalize_child(self, child: Node, parent: Optional[Node]) -> None:
        """Decide score/validity: measured / partial / imputed / invalid."""
        # Task-child cost (tokens + wall clock) from the proxy audit; recorded
        # on every settled child so packet.json / UCB cost_penalty see real
        # numbers instead of a permanent None. (Moved to cost_ledger, phase A.)
        cost = cost_ledger.task_cost_for_gen(self.output_dir, child.genid)
        if cost is not None:
            child.value.cost_tokens, child.value.cost_wallclock_s = cost
        status = getattr(child.value, "score_status", "ok") or "ok"
        child.meta.setdefault("report_summary", {})
        if child.value.score is not None and status in _MEASURED:
            # A measured score is not automatically EVIDENCE about the agent:
            # see `_guard_no_work_product` (docs/20 §6.25 addendum).
            self._guard_no_work_product(child)
            return
        # A failed harness/evaluator result may still have a parent score
        # available for audit or imputation, but it is not evidence that the
        # child is safe to reproduce. Keep the row and score status visible;
        # only the parent-selection flag is closed here.
        if status == "invalid":
            child.valid_parent = False
            child.value.score_status = "invalid"
            return
        if status == "task_failed":
            # No graded sample, but the failure is attributable to the task
            # agent.  It is a real candidate failure (never imputed, never a
            # benchmark zero); the evaluator still gets process evidence.
            child.valid_parent = False
            child.value.score_status = "task_failed"
            child.meta["invalid_reason"] = "task_failed"
            child.meta.setdefault("fitness_score", 0.0)
            return
        if status == "failed":
            child.valid_parent = False
            child.meta["invalid_reason"] = (
                child.meta.get("invalid_reason") or "task_failure")
        # bench missing -> impute; if no basis, mark invalid (cannot be parent)
        imputed = self._impute_score(parent)
        if imputed is None:
            child.valid_parent = False
            child.value.score_status = "invalid"
            child.meta["invalid"] = True
            child.meta["invalid_reason"] = child.meta.get("invalid_reason") or "bench_missing_no_impute"
            return
        child.value.score = imputed
        child.value.score_status = "imputed"
        child.meta["imputed"] = True
        child.meta["imputed_score"] = imputed

    def _guard_no_work_product(self, child: Node) -> None:
        """Close the parent slot when a score exists but NO usable deliverable does.

        The selector reads the SCORE, so a zero-work generation whose tests pass
        without its patch is the most attractive parent available -- the loop
        would breed "do nothing". Measured (2026-10-22 `polyglot/smoke_1022_222630`
        gen0): `score = 1.0`, `score_status = partial`, `valid_parent = true`,
        zero tool calls, and the delivered diff carried only a framework runtime
        file (`.gan_runtime/tools_load_report.json`).

        The fact is the DELIVERABLE PIPELINE, never activity: per question, did a
        usable solution patch survive the solution-path gate
        (``solution_patch_summary.ok`` / ``.repaired``). Only a patch-delivery
        domain writes that summary (polyglot today), so the field's ABSENCE is the
        scope -- answer/action domains are judged by the coverage classifier
        instead, and "zero tool calls" is deliberately NOT a predicate there (a
        one-turn label answer is the normal shape).

        Two limits are deliberate:

        * ``score == 0`` never fires: "worked and failed" is a legitimate data
          point (measured: every ``ok == 0`` generation on disk scored 0.0);
        * the measurement is NOT touched -- no score / ``score_status`` /
          ``invalid_reason`` change. Only reproduction eligibility ends; the row
          and its evidence stay auditable.

        Advisory by construction: a malformed summary must never cost a round.
        """
        try:
            rs = (child.meta or {}).get("report_summary") or {}
            sps = rs.get("solution_patch_summary") or {}
            score = child.value.score
            if (not isinstance(sps, dict) or not sps
                    or score is None or float(score) <= 0):
                return
            total = int(sps.get("questions_total") or 0)
            if total <= 0:
                # An empty summary states nothing about the deliverable.
                return
            usable = int(sps.get("ok") or 0) + int(sps.get("repaired") or 0)
            if usable > 0:
                return
            facts = {
                "score": float(score),
                "ok": int(sps.get("ok") or 0),
                "repaired": int(sps.get("repaired") or 0),
                "rejected": int(sps.get("rejected") or 0),
                "no_prediction": int(sps.get("no_prediction") or 0),
                "questions_total": total,
            }
            child.valid_parent = False
            child.meta["no_work_product"] = facts
            self.log_event({"type": "no_work_product", "genid": str(child.genid),
                            **facts})
        except Exception as e:  # noqa: BLE001 -- advisory guard, never fatal
            soft_fail(f"no-work-product guard failed for genid "
                      f"{getattr(child, 'genid', '?')}: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="no_work_product_guard_failed")

    # -- cost ledger (phases A/B, docs/10 §9) -------------------------------
    def _record_session_cost(self, role: str, seat: str, outer: Any,
                             genid: Any = None,
                             cm_session: Any = None,
                             cm_summary: Optional[Dict[str, Any]] = None,
                             failed: bool = False,
                             error: Optional[BaseException] = None
                             ) -> Optional[Dict[str, Any]]:
        """Settled-session cost record (A5): append to
        ``logs/cost_sessions.jsonl`` + a ``cost_session`` event.

        Records SUCCESS and FAILURE. Failure used to be dropped ("cost record
        stays success-only"), which made a burnt session invisible: measured
        2026-11-26, gen 2 of ``challenge_verify_1126b`` spent ~34 minutes in a
        planner session that died on `planner_failed`, and no cost record, no
        ``cost_session`` event and no ``runs/2/cost.json`` mentioned it -- the
        money simply vanished from every report. A failed session's tokens are
        REAL spend (the proxy already metered them), and the trajectory file
        written before the crash carries them, so ``failed=True`` records the
        same numbers with ``status: "failed"`` + ``error``. When the file is
        missing the record still lands, with explicit ABSENCE (no token keys)
        instead of a silent zero -- "unknown" and "no session" stay distinct.

        Audit-only: a ledger failure is surfaced via ``soft_fail`` and never
        fails the generation. genid-keyed seats (plan/evaluate) read the
        session trajectory directly; the self-improve seat resolves the role's
        newest outer-level file (canonical or attempt-keyed — the loop binds
        the attempt-keyed sink, which sorts newest)."""
        if not self.record_usage:
            return None
        try:
            if genid is not None:
                rec = cost_ledger.session_cost_from_file(
                    # seat is REQUIRED under the seat-keyed layout: without it
                    # the path resolves to the legacy non-seat shape
                    # (outer_<O>/<genid>/<role>.jsonl, which no role writes)
                    # and every plan/evaluate session cost read as None — the
                    # cost_sessions.jsonl ledger stayed empty all run (F5).
                    paths.session_traj_file(self.output_dir, outer, genid, role,
                                            seat=seat),
                    role=role, seat=seat, outer=outer, genid=genid,
                    output_dir=self.output_dir)
            else:
                recs = cost_ledger.self_session_costs(self.output_dir, outer, role)
                rec = recs[0] if recs else None
            if rec is None:
                if not failed:
                    return None
                # No trajectory at all: record the FAILURE with explicit absence.
                # Deliberately no zero token keys -- absence must not read as
                # "spent nothing" (the same rule behaviour facts follow).
                rec = {"role": role, "seat": seat, "outer": outer,
                       "genid": (str(genid) if genid is not None else None),
                       "attempt": None, "source": "no_trajectory",
                       "ts": time.time()}
            if failed:
                rec["status"] = "failed"
                rec["error"] = f"{type(error).__name__}: {error}"[:300] if error else "unknown"
            # The summary arrives EITHER as a live session object (in-process)
            # OR as the dict a cross-process seat published on the event
            # channel -- one shape, two transports (``cm_wiring.summary_of``).
            cm_sum = cm_summary
            if cm_sum is None and cm_session is not None:
                try:
                    cm_sum = cm_session.summary()
                except Exception:  # noqa: BLE001 -- audit-only enrichment
                    cm_sum = None
            if cm_sum is not None:
                try:
                    # The whitelist is the cost record's CONTRACT: a field
                    # absent from it is lost from cost_sessions.jsonl even
                    # though the session reported it. assembly_* /
                    # traj_segments used to be dropped, so a run with a
                    # configured named assembly read exactly like one without
                    # it (both had no assembly fields at all).
                    #
                    # U (docs/19 §12.64): gated on "a session EXISTS", never on
                    # ``turns``. A 0-turn session is legal and can carry
                    # decision-grade state (a latched/disabled module, a
                    # degraded build); gating on turns made those rows read as
                    # "CM was never wired".
                    node = _cm_cost_node(cm_sum)
                    if node is not None:
                        rec["cm"] = node
                except Exception:  # noqa: BLE001 -- audit-only enrichment
                    pass
            # 幂等：同 key 记录已存在时不重复写入文件（防止 reconcile 重复
            # 结算产生重复行）。复用已有记录并保留会话级记账与事件暴露。
            key = (rec.get("role"), rec.get("seat"),
                   str(rec.get("outer")), str(rec.get("genid")), rec.get("attempt"))
            existing = [
                old for old in cost_ledger.read_session_costs(self.output_dir)
                if (old.get("role"), old.get("seat"),
                    str(old.get("outer")), str(old.get("genid")), old.get("attempt")) == key
            ]
            if existing:
                rec = existing[-1]
            else:
                cost_ledger.append_session_cost(self.output_dir, rec)
            self._session_costs.append(rec)
            self.log_event({"type": "cost_session",
                            **{k: rec.get(k) for k in
                               ("role", "seat", "outer", "genid", "attempt", "records",
                                "llm_calls", "tool_calls", "tool_outputs", "prompt_tokens",
                                "completion_tokens", "reasoning_tokens", "total_tokens",
                                "wallclock_s", "llm_calls_failed", "llm_retry_total",
                                "llm_time_s", "status", "error")}})
            return rec
        except Exception as e:  # noqa: BLE001 -- audit-only, never fatal
            soft_fail(f"cost_session record failed ({role}/{seat}, outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="cost_session_record_failed")
            return None

    def _task_cm_degraded(self, genid: Any) -> bool:
        """The task child's seam degradation for this generation
        (docs/19 §12.44 D3) — a PROCESS fact for the evaluator's run_summary
        and for the plan receipt's ``budget.task_cm_degraded``. Missing /
        ``{"absent": …}`` evidence is NOT degradation (None ≠ False, but the
        consumer here needs a 3-way-safe bool: only positive evidence turns
        it True)."""
        try:
            return cost_ledger.task_cm_degraded(
                cost_ledger.task_cm_summary(self.output_dir, genid))
        except Exception:  # noqa: BLE001 -- advisory diagnostic fact
            return False

    def _write_gen_cost(self, genid: Any, outer: Any) -> None:
        """``runs/<genid>/cost.json`` (A5): the generation's settled sessions —
        task child from the proxy audit, plan/evaluate from trajectories, plus
        the task child's trajectory-side cost as the reconciliation sibling.
        Evidence file only (same bucket as packet.json / patch_receipt.json);
        a write failure is surfaced, never fatal."""
        if not self.record_usage:
            return
        try:
            task = cost_ledger.task_cost_for_gen(self.output_dir, genid)
            sess = cost_ledger.gen_session_costs(self.output_dir, outer, genid)
            # Prefer the SETTLED records the loop already wrote over a
            # trajectory re-derivation: the trajectory only carries CM events
            # for the paths that sink them there, while the settled record
            # carries ``session.summary()`` from EITHER transport (in-process
            # object or the seat child's published event). Re-deriving here
            # dropped the ``cm`` node, so cost.json read exactly like a run
            # with no seam at all.
            for key, role, seat in (("planner_plan", "planner", "plan"),
                                    ("evaluator_evaluate", "evaluator", "evaluate")):
                settled = next(
                    (r for r in self._session_costs
                     if r.get("role") == role and r.get("seat") == seat
                     and str(r.get("genid")) == str(genid)), None)
                if settled is not None:
                    sess[key] = settled
            task_traj = cost_ledger.task_trajectory_cost(self.output_dir, outer, genid)
            task_cm = cost_ledger.task_cm_summary(self.output_dir, genid)
            payload: Dict[str, Any] = {
                "genid": str(genid), "outer": outer,
                "task": ({"cost_tokens": task[0], "cost_wallclock_s": task[1],
                          "source": "proxy_audit"} if task is not None else None),
                # Task child's seam audit (docs/10 §11.5): ingested sidecar
                # events. None is now ALWAYS explained: the runner emits
                # cm_events_ingest_empty / the child emits
                # cm_session_degraded, so a bare null here would mean the
                # cost record was written before the ingest ran (a bug).
                "task_cm": (task_cm if task_cm is not None else
                            {"absent": True,
                             "reason": "no role=task cm events ingested for "
                                       "this generation (see cm_events_ingest_empty "
                                       "/ cm_session_degraded events)"}),
                "task_trajectory": ({"total_tokens": task_traj.get("total_tokens"),
                                     "wallclock_s": task_traj.get("wallclock_s"),
                                     "llm_calls": task_traj.get("llm_calls"),
                                     "tool_calls": task_traj.get("tool_calls"),
                                     "source": "trajectory"} if task_traj else None),
                "planner_plan": cost_ledger.compact(sess.get("planner_plan")),
                "evaluator_evaluate": cost_ledger.compact(sess.get("evaluator_evaluate")),
            }
            d = paths.runs_dir(self.output_dir, genid)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "cost.json"), "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as e:  # noqa: BLE001 -- evidence file, never fatal
            soft_fail(f"cost.json write failed for genid {genid}: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="cost_json_write_failed", genid=str(genid))

    def _cost_statement_plan(self, parent: Any, outer: Any, genid: Any,
                             history_genids: List[Any],
                             task_budgets: Optional[Dict[str, Any]] = None,
                             own_budget: Any = None) -> str:
        """Framework-rendered cost statement for the planner's plan session
        (B2). Advisory: a render failure degrades to an empty statement and is
        surfaced, never fatal. ``task_budgets``/``own_budget`` are the C-phase
        effective reserved keys (docs/10 §10): what the task child's session
        will be governed by + the planner's own session budget."""
        if not self.record_usage:
            return ""
        try:
            parent_cost = (cost_ledger.task_cost_for_gen(self.output_dir, parent.genid)
                           if str(parent.genid) != "initial" else None)
            bulk = cost_ledger.task_costs_for_gens(
                self.output_dir, [g for g in history_genids if g != genid])
            history = [{"genid": g, "cost_tokens": bulk[str(g)][0]}
                       for g in history_genids if str(g) in bulk]
            return cost_ledger.render_plan_statement(
                parent_genid=parent.genid,
                parent_task_cost=parent_cost,
                history_costs=history,
                own_last=cost_ledger.latest_session_cost(self.output_dir, "planner", "plan"),
                token_budget=self.token_budget_per_gen,
                task_budgets=task_budgets, own_budget=own_budget)
        except Exception as e:  # noqa: BLE001 -- advisory, never fatal
            soft_fail(f"plan cost statement build failed: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="cost_statement_build_failed", seat="plan")
            return ""

    def _cost_statement_eval(self, genid: Any,
                             task_cost: Optional[tuple] = None,
                             own_budget: Any = None) -> str:
        if not self.record_usage:
            return ""
        try:
            return cost_ledger.render_evaluate_statement(
                genid=genid, task_cost=task_cost,
                own_last=cost_ledger.latest_session_cost(
                    self.output_dir, "evaluator", "evaluate", exclude_genid=genid),
                own_budget=own_budget,
                token_budget=self.token_budget_per_gen)
        except Exception as e:  # noqa: BLE001 -- advisory, never fatal
            soft_fail(f"evaluate cost statement build failed: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="cost_statement_build_failed", seat="evaluate")
            return ""

    def _cost_statement_self(self, role: str, outer: Any) -> str:
        if not self.record_usage:
            return ""
        try:
            # cost×score per-round alignment: map every generation already
            # settled this outer to its measured score, so the statement can
            # pair each round's spend with its result (n/a when unpublished).
            scores_by_genid = {}
            for node in self.task_tree.nodes.values():
                score = getattr(node.value, "score", None)
                if score is not None:
                    scores_by_genid[str(node.genid)] = score
            return cost_ledger.render_self_statement(
                role=role, outer=outer,
                own_sessions=cost_ledger.self_session_costs(self.output_dir, outer, role),
                own_last=cost_ledger.latest_session_cost(self.output_dir, role, "self_improve"),
                scores_by_genid=scores_by_genid)
        except Exception as e:  # noqa: BLE001 -- advisory, never fatal
            soft_fail(f"self-improve cost statement build failed ({role}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="cost_statement_build_failed", seat="self_improve")
            return ""

    def _cost_statement_accepted(self, fn: Any, name: str = "cost_statement") -> bool:
        """Signature probe: older role source (a resumed checkpoint's code
        tree) may predate the ``cost_statement`` kwarg — the statement is then
        silently absent for that session (audited, never a TypeError).

        A ``**kwargs``-accepting callable (the IPC role proxy in driver mode)
        is treated as accepting the kwarg too: the proxy forwards it to the
        child, where the worker filters kwargs against the REAL method
        signature before calling — so old child code still never sees it."""
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        if name in params:
            return True
        return any(p.kind is inspect.Parameter.VAR_KEYWORD
                   for p in params.values())

    def _accepts_kwarg(self, fn: Any, name: str) -> bool:
        return self._cost_statement_accepted(fn, name)

    def _effective_cost_keys(self, role: str,
                             fallbacks: Optional[Dict[str, Any]] = None
                             ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Effective reserved cost keys for a role session (docs/10 §10, phase C).

        Reads the role's OWN design (归位规则: whose keys live in whose design)
        through the frozen cost-key table — the single clamp authority. Advisory:
        any failure degrades to the fallbacks/defaults (never fatal).
        """
        try:
            from gan.design.store import DesignStore
            store = DesignStore(paths.design_root(self.output_dir))
            cfg = store.load(role)
        except Exception as e:  # noqa: BLE001 -- advisory
            soft_fail(f"cost-key design read failed ({role}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="cost_keys_apply_failed", role=role)
            cfg = {}
        return cost_keys.effective_all(role, cfg, fallbacks=fallbacks)

    def _emit_cost_keys_applied(self, role: str, seat: str, genid: Any,
                                keys: Dict[str, Any],
                                clamps: List[Dict[str, Any]],
                                caps: Optional[Dict[str, Any]] = None) -> None:
        """C-phase audit fact (docs/10 §10.3 判据 1): which reserved keys are
        IN FORCE for this session, and which design requests were clamped.

        ``caps`` (evaluate seat only) carries the phase tool-call caps actually
        passed to the role next to the numbers they were declared with, so a
        truncated phase always traces to one value + its origin (docs/20 §9).
        """
        event: Dict[str, Any] = {"type": "cost_keys_applied", "role": role,
                                 "seat": seat, "genid": str(genid),
                                 "keys": dict(keys or {}),
                                 "clamped": list(clamps or [])}
        if caps is not None:
            event["evaluate_caps"] = dict(caps)
        self.log_event(event)

    def _cm_workspace_root(self, role: str, seat: Optional[str] = None,
                           instance: Optional[str] = None,
                           outer: Any = None) -> Optional[str]:
        """The role's live workspace ``src`` root for ONE seat (or None).

        SEAT-KEYED (CM-07): the granted workspace directory is
        ``workspaces/<role>/<instance>__<seat>`` — ``role_process._prepare_paths``
        creates it and ``role_broker.launch`` grants it. The pre-fix resolver
        probed ``workspaces/<role>/outer_<O>``, which no seat ever writes, so
        workspace-first resolution could NEVER hit and every named module
        silently came from the committed tree.

        ``seat is None`` keeps the LEGACY node shape (``outer_<O>``) for
        direct-construction callers and unit tests that build a loop without a
        seat; every production call site passes a seat. The evaluate seat has
        no workspace at all (``frozen.SEAT_WRITE`` is empty and
        ``role_broker`` binds no workspace for it), so probing would only
        create an ungranted directory.
        """
        from gan.framework import cm_wiring
        if self.broker is None:
            return None
        node = None
        if seat is not None and instance:
            if (role, seat) in cm_wiring.NO_WORKSPACE_SEATS:
                return None
            node = cm_wiring.workspace_node(instance, seat)
        elif seat is None and outer is not None:
            node = f"outer_{outer}"
        if not node:
            return None
        try:
            return self.broker.src_dir(role, node)
        except Exception:  # noqa: BLE001 -- advisory; committed fallback applies
            return None

    def _resolve_cm_module(self, role: str, stem: Any, outer: Any = None,
                           *, seat: Optional[str] = None,
                           instance: Optional[str] = None) -> Optional[str]:
        """Resolve a design-named CM module
        (``cost.cm_policy`` / ``cost.cm_assembly``) to a loadable path —
        WORKSPACE-FIRST (the role's live self-edit surface for this seat),
        committed tree second, the same rule ``list_components`` and the deep
        tools scan with. Resolved ONCE at session build; the session runs
        that version all session long (no mid-session hot reload). No
        sort-order discovery: the named slot is the only form for in-process
        roles — an unnamed or unresolvable claim degrades LOUDLY (the caller
        emits ``cm_module_unresolved``).

        The stem is VALIDATED before it is joined into a path
        (``cm_wiring.stem_problem``): a design value such as ``../x`` must not
        become a filesystem probe. Shared implementation with the seat child
        (``cm_wiring.resolve_stem``) so the parent's resolution and the child's
        can never disagree about the ORDER, only about the namespace."""
        from gan.framework import cm_wiring
        if cm_wiring.stem_problem(stem) is not None:
            return None
        inst = instance if instance is not None else (
            f"outer_{outer}" if outer is not None else None)
        workspace_root = self._cm_workspace_root(role, seat, inst, outer)
        path, _tried = cm_wiring.resolve_stem(
            role, stem, committed_root=self._roles_root(),
            workspace_root=workspace_root)
        return path

    def _build_cm_session(self, role: str, keys: Optional[Dict[str, Any]],
                          outer: Any = None, *, seat: Optional[str] = None,
                          instance: Optional[str] = None,
                          genid: Any = None) -> Any:
        """Per-session context-management session (docs/10 §11 D11): built from
        this role's ALREADY-CLAMPED effective ``cm_*`` keys; events ride the
        framework event stream (role-attributed). Advisory: any failure
        degrades to no seam (pre-D behaviour), never fatal.

        The design may NAME agent-owned CM modules —
        resolved workspace-first at build time and handed to the session, so
        the execution contract (load gate, per-turn budget, wedge breaker,
        loud fallback) applies unchanged in-process. A named module that
        cannot be resolved is a LOUD claim-vs-tree gap
        (``cm_module_unresolved``): an assembly claim degrades to the
        baseline preset; ``cm_mode=custom`` without a resolvable policy
        degrades to the slice preset — the keys' ``cm_mode`` is rewritten
        too, so the degrade says what it actually runs (rewriting only a
        local variable would leave the session building ``custom`` and
        failing on the missing policy every turn).

        Resolution/normalization live in ``cm_wiring.resolve_named`` — the
        SAME function the seat child runs (``build_from_descriptor``), so the
        parent's in-process session and the child's session can never disagree
        about order or degrade semantics, only about the namespace they probe.
        ``seat``/``instance`` are optional for direct-construction callers
        (``seat=None`` = legacy ``outer_<O>`` workspace node)."""
        if keys is None:
            return None
        try:
            from gan.framework.cm import build_session
            from gan.framework import cm_wiring
            cm_keys = {k: v for k, v in keys.items()
                       if isinstance(k, str) and k.startswith("cm_")}
            inst = instance if instance is not None else (
                f"outer_{outer}" if outer is not None else None)
            resolved = cm_wiring.resolve_named(
                role, cm_keys, committed_root=self._roles_root(),
                workspace_root=self._cm_workspace_root(role, seat, inst, outer))
            for prob in resolved["problems"]:
                kind = prob.get("kind")
                if kind == "assembly":
                    msg = (f"cm_assembly={prob.get('stem')!r} unresolved for "
                           f"{role} ({prob.get('reason')}); the baseline "
                           "preset runs instead")
                else:
                    msg = (f"cm_mode=custom without a resolvable policy for "
                           f"{role} (stem={prob.get('stem')!r}, "
                           f"{prob.get('reason')}); degrading to the slice "
                           "preset for this session")
                soft_fail(msg, event_path=paths.events_path(self.output_dir),
                          event_type="cm_module_unresolved", role=role,
                          kind=kind, stem=prob.get("stem"),
                          reason=prob.get("reason"),
                          tried=list(prob.get("tried") or []))
            if any(p.get("kind") == "policy" for p in resolved["problems"]):
                # The degrade CLAIMS the slice preset — the keys must say it
                # too, or apply_keys would still build a custom session whose
                # every turn fails on the missing policy.
                cm_keys = dict(cm_keys)
                cm_keys["cm_mode"] = "slice"
            session = build_session(cm_keys,
                                    policy_path=resolved["policy_path"],
                                    assembly_path=resolved["assembly_path"])
            session.emit = (lambda r: (lambda e: self.log_event(
                {**e, "role": r})))(role)
            return session
        except Exception as e:  # noqa: BLE001 -- advisory
            soft_fail(f"cm session build failed ({role}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="cm_session_failed", role=role,
                      # §12.47.7: this type covers THREE distinct build
                      # sub-cases; without `where` they were one shape.
                      where="session_build")
            return None

    def _traj_materialization_files(self, genids: Any, outer: Any = None,
                                    session_role: Optional[str] = None,
                                    session_outers: Any = None,
                                    seat: Optional[str] = None
                                    ) -> List[Tuple[str, str]]:
        """The seat's visible trajectory files as ``(label, path)`` pairs —
        the SAME set the read tools serve. Task generations ride the seat's
        ``trajectory_genids``; the self seat adds its OWN per-generation
        session files over the DECLARED own-session universe
        (``session_outers``: this outer + the previous outer, L65 ruling).
        Labels come from ``trajectory.session_label`` — the one place the
        label rule lives (genid-qualified for the current outer, outer-
        prefixed for extras) so the materialized address space and the read
        tool's fallback agree. Advisory: missing files are skipped by the
        materialization primitive."""
        out: List[Tuple[str, str]] = []
        seen = set()

        def _add(path: str, genid: Any) -> None:
            if not path or not os.path.isfile(path):
                return
            label = f"{genid}/{os.path.basename(path)}"
            if label not in seen:
                seen.add(label)
                out.append((label, path))

        for g in (genids or []):
            _add(trajectory._session_file(self.output_dir, g, "task"), g)
        if session_role and outer is not None:
            # SEAT-AWARE (docs/19 §12.11): the self seat reads its own
            # OUTER-level files, plan/evaluate read their per-generation ones;
            # the resolver owns both shapes, so no path is rebuilt here.
            for label, path in trajectory.session_universe(
                    self.output_dir, session_role, outer,
                    extra_outers=session_outers, seat=seat):
                if label not in seen:
                    seen.add(label)
                    out.append((label, path))
        return out

    def _materialize_traj(self, cm_session: Any, genids: Any, outer: Any = None,
                          session_role: Optional[str] = None,
                          session_outers: Any = None,
                          seat: Optional[str] = None) -> None:
        """Snapshot the seat's visible trajectories into its CM session (one
        scan; the read tools' index face and the ctx faces then share the
        same address space). Advisory: a failure leaves the session without
        materialization (the tools self-build) and SPEAKS; ``passthrough``
        sessions skip the scan entirely (identity view)."""
        if cm_session is None:
            return
        try:
            files = self._traj_materialization_files(genids, outer=outer,
                                                     session_role=session_role,
                                                     session_outers=session_outers,
                                                     seat=seat)
            if files:
                cm_session.materialize_traj(files)
        except Exception as e:  # noqa: BLE001 -- advisory, must speak
            # the audit write itself must never turn an advisory failure
            # fatal: if the event path is unreachable, the raise stops here
            try:
                soft_fail(f"traj materialization failed: {e}",
                          event_path=paths.events_path(self.output_dir),
                          event_type="cm_traj_materialize_failed")
            except Exception:  # noqa: BLE001 -- audit sink unavailable
                pass

    # -- seat CM session: object (in-process) or descriptor (cross-process) --
    def _install_platform_feedback(self, role_obj, role, seat, *, genid=None):
        """One installation seam for main, fixed-root and self-improve seats."""
        from gan.framework import execution_contract, attempt_ledger
        payload = {"seat": seat}
        if self.cfg.get("observability.execution_contract", True) and self.domains:
            domain_cfg = getattr(self.task_runner, "domain_cfg", None)
            if domain_cfg is None:
                domain_cfg = resolve_domain(load_registry(), self.domains[0])
            payload["contract"] = execution_contract.build(self.domains[0], domain_cfg)
        # C/D ablations must not regain withheld text through a second channel.
        text_off = any(self._ab(key) for key in (
            "feedback_numeric_only", "feedback_benchmark_score_only", "feedback_no_diff_summary"))
        text_off = text_off or self.ablation.get("trajectory_visibility") in ("current", "none")
        fixed_root = str(getattr(role_obj, "instance", "")).endswith("_eval")
        if (seat in ("plan", "self_improve") and not text_off and not fixed_root
                and self.cfg.get("observability.attempt_memory", True)):
            try:
                keys = [i.get("issue_key") for i in
                        (getattr(self, "_parent_feedback", None) or {}).get("issues", [])]
                payload["attempts"] = attempt_ledger.recent(
                    self.output_dir, issue_keys=keys if seat == "plan" else None)
                if role == "evaluator":
                    # Self-improvement may see its own judgements and observed
                    # facts, never the planner's argumentation/proposed diff.
                    for entry in payload["attempts"]:
                        entry.pop("planner_claims", None)
                        entry.pop("implementation_excerpt", None)
                        entry["evidence"] = {k: v for k, v in entry.get("evidence", {}).items()
                                             if k != "plan"}
            except Exception as exc:
                self.log_event({"type": "attempt_memory_unavailable", "seat": seat,
                                "error": str(exc)[:300]})
        role_obj.framework_feedback = payload
        self.log_event({"type": "platform_feedback_installed", "role": role,
                        "seat": seat, "genid": genid,
                        "contract_hash": payload.get("contract", {}).get("contract_hash"),
                        "attempt_genids": [r["genid"] for r in payload.get("attempts", [])]})

    def _audit_task_mechanisms(self, child, outer, genid, parent_config=None):
        if not self.cfg.get("observability.mechanism_audit", True):
            return
        from gan.framework import mechanism_audit
        try:
            report = mechanism_audit.audit_node(
                self._task_root(), child.meta,
                paths.session_traj_file(self.output_dir, outer, genid, "task"))
        except Exception as exc:
            report = {"version": 1, "status": "unavailable", "reason": str(exc)[:300]}
        # Source markers and config delivery are independent evidence channels:
        # absent git source must not suppress shallow-config observations.
        from gan.framework import config_audit
        try:
            config_report = config_audit.audit(
                child.meta, paths.session_traj_file(self.output_dir, outer, genid, "task"),
                parent_config=parent_config)
            target = os.path.join(paths.runs_dir(self.output_dir, genid), "config_observations.json")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target + ".tmp", "w", encoding="utf-8") as stream:
                json.dump(config_report, stream, ensure_ascii=False, indent=2)
            os.replace(target + ".tmp", target)
            report["config_observations"] = config_audit.summary(config_report)
            report["config_observations"]["evidence_path"] = target
        except Exception as exc:
            report["config_observations"] = {"status": "unavailable", "reason": str(exc)[:300]}
            self.log_event({"type": "config_audit_unavailable", "genid": genid, "error": str(exc)[:300]})
        child.meta["mechanism_observations"] = report
        try:
            target = os.path.join(paths.runs_dir(self.output_dir, genid),
                                  "mechanism_observations.json")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target + ".tmp", "w", encoding="utf-8") as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2)
            os.replace(target + ".tmp", target)
        except Exception as exc:
            self.log_event({"type": "mechanism_audit_write_failed", "genid": genid,
                            "error": str(exc)[:300]})
        self.log_event({"type": "mechanism_observation", "genid": genid,
                        "status": report.get("status", "recorded"),
                        "config_checks": report.get("config_observations", {}).get("checks_total"),
                        "config_coverage": report.get("config_observations", {}).get("coverage"),
                        "input_records": report.get("input_records"),
                        "unobserved": [r["marker"] for r in report.get("markers", [])
                                       if r["status"] == "mechanism_unobserved"]})

    def _record_attempt_memory(self, child, parent, plan, parent_feedback, outer,
                               *, ctx=None, outcome="task_run_complete"):
        if not self.cfg.get("observability.attempt_memory", True):
            return
        from gan.framework import attempt_ledger
        try:
            entry = attempt_ledger.record(
                self.output_dir, writer=self.ledger_writer, genid=child.genid,
                outer=outer, parent=parent, child=child, plan=plan,
                issues=(parent_feedback or {}).get("issues", []),
                verdicts=getattr(ctx, "fix_verdicts", []),
                contract=(getattr(self.planner, "framework_feedback", None) or {}).get("contract"),
                outcome=outcome)
            self.log_event({"type": "attempt_memory_recorded", "genid": child.genid,
                            "outcome": outcome, "implementation_hash": entry["implementation_hash"]})
        except Exception as exc:
            self.log_event({"type": "attempt_memory_write_failed", "genid": child.genid,
                            "error": str(exc)[:300]})

    def _seat_cm_install(self, role_obj: Any, role: str,
                         keys: Optional[Dict[str, Any]], *, seat: str,
                         outer: Any = None, genid: Any = None,
                         traj_genids: Any = None,
                         session_role: Optional[str] = None,
                         session_outers: Any = None) -> None:
        """Put THIS seat's context-management session in place.

        Two shapes, one decision (``role_obj.cm_crossing``):

        * in-process — build the ``CMSession`` object and materialize the seat's
          trajectories into it (the pre-wiring behaviour, unchanged);
        * cross-process (``RoleProcess``) — a ``CMSession`` cannot cross the IPC
          boundary (the seam is consumed mid-conversation in the child), so the
          parent stamps a JSON DESCRIPTOR (clamped keys + named stems + the
          trajectory files the child can actually open) and the child builds the
          session in its own namespace. Before this existed the loop assigned
          ``role_obj.cm_session`` onto the PROXY, where no child could see it:
          every planner/evaluator seat ran without a seam (CM-01).

        ``keys is None`` (no design keys) keeps today's "no seam" semantics in
        both shapes. Advisory end to end: a failure leaves the seat seam-free
        and SPEAKS — it never fails the generation.
        """
        self._install_platform_feedback(role_obj, role, seat, genid=genid)
        from gan.framework import cm_wiring
        instance = getattr(role_obj, "instance", None)
        try:
            role_obj.session_cm_mode = (keys or {}).get("cm_mode")
        except Exception:  # noqa: BLE001 -- advisory stamp
            pass
        try:
            latched = self._cm_latch_consume(role, seat, keys, outer,
                                             kind="assembly",
                                             instance=instance)
            latched_pol = self._cm_latch_consume(role, seat, keys, outer,
                                                 kind="policy",
                                                 instance=instance)
        except Exception:  # noqa: BLE001 -- advisory: never fail the seat
            latched = False
            latched_pol = False
        if getattr(role_obj, "cm_crossing", False):
            try:
                files = self._traj_materialization_files(
                    traj_genids, outer=outer, session_role=session_role,
                    session_outers=session_outers, seat=seat)
                kept, skipped = cm_wiring.child_visible_traj(
                    files, output_dir=self.output_dir, role=role,
                    instance=instance, seat=seat, outer=outer)
                if skipped:
                    # Visibility is the PARENT's decision: a trajectory this
                    # seat may read in the loop is not necessarily one its
                    # sandbox can open (the seat binds only its own tree).
                    # Dropping it silently would make "not visible" and "not
                    # readable" indistinguishable in the audit.
                    #
                    # docs/19 §12.70: ONE of those shapes is expected by
                    # construction — a p/e seat has no task-trajectory mount at
                    # all (§12.48), so every ``<genid>/task.jsonl`` is skipped
                    # in EVERY session of EVERY run and the console line became
                    # constant noise that dilutes real warnings. The event is
                    # still written either way (nothing hidden); only the
                    # console line is spared, and ONLY when every label matches
                    # that known shape. Any other label keeps the warning, so an
                    # unexpected path can never be masked by this gate.
                    _expected_only = all(
                        _TASK_TRAJ_LABEL_RE.match(str(lbl)) for lbl in skipped)
                    soft_fail(
                        f"{len(skipped)} trajectory file(s) outside the "
                        f"{role}/{seat} seat bind are not materialized: "
                        f"{skipped[:4]}",
                        event_path=paths.events_path(self.output_dir),
                        event_type="cm_traj_skipped", role=role, seat=seat,
                        labels=list(skipped)[:20],
                        reason=("no_task_trajectory_mount" if _expected_only
                                else "unexpected_path"),
                        console=not _expected_only)
                role_obj.cm_descriptor = cm_wiring.descriptor(
                    role, keys, seat=seat, instance=instance, genid=genid,
                    session_cm_mode=(keys or {}).get("cm_mode"),
                    traj_files=kept, assembly_disabled=latched,
                    policy_disabled=latched_pol)
            except Exception as e:  # noqa: BLE001 -- advisory, must SPEAK
                try:
                    role_obj.cm_descriptor = None
                except Exception:  # noqa: BLE001 -- proxy attribute refused
                    pass
                soft_fail(f"cm descriptor build failed ({role}/{seat}): {e}",
                          event_path=paths.events_path(self.output_dir),
                          event_type="cm_session_failed", role=role, seat=seat,
                          where="descriptor_build")
            return
        role_obj.cm_session = self._build_cm_session(
            role, keys, outer=outer, seat=seat, instance=instance, genid=genid)
        if latched and role_obj.cm_session is not None:
            try:
                role_obj.cm_session.assembly_disabled = True
            except Exception:  # noqa: BLE001 -- advisory stamp
                pass
        if latched_pol and role_obj.cm_session is not None:
            try:
                role_obj.cm_session.policy_disabled = True
            except Exception:  # noqa: BLE001 -- advisory stamp
                pass
        self._materialize_traj(role_obj.cm_session, traj_genids, outer=outer,
                               session_role=session_role,
                               session_outers=session_outers, seat=seat)

    # -- seat scopes: the fixed-root evaluation is its OWN seat ----------------
    @staticmethod
    def _cm_seat_scope(instance: Any) -> str:
        """Latch/report scope for ONE seat instance.

        The outer's seats are "main"; the fixed-root evaluation's throwaway
        planner is an INSTANCE-SUFFIXED seat (``outer_<N>_eval``) with its own
        workspace and trajectory tree (docs/19 §12.45), so it gets "eval".
        Anything else (direct construction, no instance) is "main"."""
        return "eval" if str(instance or "").endswith("_eval") else "main"

    def _cm_report_for(self, store: Dict[Tuple[str, str, str], Dict[str, Any]],
                       role: str) -> Optional[Dict[str, Any]]:
        """The failure report a role's self-improve should read.

        Keyed by (role, seat, scope) — docs/19 §12.60-O. An entry is stamped
        with the seat that WROTE it, and the self-improve session repairs
        against the module configuration that seat ran, so the self_improve
        seat's own failure (when there is one) wins; the plan seat is the next
        preference (it is what actually runs the module every outer), then any
        other seat of the role (deterministic: sorted by seat name).

        Before O the key was (role, scope), so the plan seat and the
        self_improve seat of the same role overwrote each other and the reader
        could not tell which seat the failure came from."""
        for seat in ("self_improve", "plan", "evaluate"):
            rep = store.get((role, seat, "main"))
            if rep:
                return rep
        for (r, _seat, _scope), rep in sorted(store.items()):
            if r == role:
                return rep
        return None

    def _issue_hygiene(self, outer_genids: List[Any]) -> Dict[str, Any]:
        """Reporting hygiene over this outer's resolved rounds (docs/20 §6.6).

        Two DIFFERENT signals are kept apart on purpose:

        * ``retracted`` -- the evaluator withdrew its own report before delivery
          (admission; biased DOWN: staying silent is cheaper than withdrawing);
        * ``disputed``  -- the planner rejected the finding as untrue (an
          accusation from an interested party; biased UP).

        They are mutually exclusive by construction (a retracted issue is filtered
        out before the planner ever sees it), so they are reported as two rates and
        NEVER summed into one "false-positive rate". ``out_of_scope`` is a
        responsibility claim, not a validity claim, so it stays a separate counter
        and is excluded from both rates. ``judged_unfixed`` / ``unjudged`` are the
        VERDICT axis and are likewise not reporting defects.

        Denominator = ``eval.json``'s FULL issue list (retracted items included).
        Only rounds whose planner round already happened are counted; the rest are
        reported as ``pending_rounds`` so the partition stays exact.
        """
        buckets = {"retracted": 0, "disputed": 0, "declined": 0,
                   "deferred": 0, "absorbed": 0, "ignored": 0}
        verdicts = {"judged_fixed": 0, "judged_unfixed": 0, "unjudged": 0}
        by_key: Dict[str, Dict[str, int]] = {}
        reported = 0
        pending = 0
        window: List[str] = []
        for idx, g in enumerate(outer_genids or []):
            issues = self._read_eval_issues(g)
            if not issues:
                continue
            # The answering round is the FIRST node of this outer whose parent is
            # `g` -- not necessarily the next slot: selection can branch, so the
            # planner round that answers `g` may appear later than `idx + 1`.
            child = None
            for cand_id in outer_genids:
                if str(cand_id) == str(g):
                    continue
                cand = self.task_tree.get(cand_id)
                if cand is not None and str(getattr(cand, "parent_genid", "")) == str(g):
                    child = cand
                    break
            if child is None:
                pending += 1
                continue
            window.append(str(g))
            responses: Dict[str, Dict[str, Any]] = {}
            for rec in (child.meta or {}).get("records") or []:
                if isinstance(rec, dict) and rec.get("op") == "respond_issue":
                    iid = str(rec.get("issue_id") or "")
                    if iid and iid not in responses:
                        responses[iid] = rec
            vmap = {str(v.get("issue_id")): v
                    for v in self._read_fix_verdicts(child.genid)}
            for it in issues:
                reported += 1
                key = str(it.get("issue_key") or "other.new")
                row = by_key.setdefault(key, {"reported": 0, **{k: 0 for k in buckets}})
                row["reported"] += 1
                if it.get("retracted"):
                    buckets["retracted"] += 1
                    row["retracted"] += 1
                    continue
                iid = str(it.get("issue_id") or "")
                resp = responses.get(iid)
                kind = str((resp or {}).get("response_kind") or "")
                accepted = bool((resp or {}).get("accepted")) if resp is not None else False
                # STANCE FIRST (measured 2026-11-12): the planner emits
                # ``accepted=true`` alongside ``out_of_scope`` -- the boolean is
                # its blanket default while the stance is the specific claim. The
                # stance names what it actually did, so it decides the bucket;
                # ``accepted`` is only the fallback when no stance arrived.
                if resp is None:
                    bucket = "ignored"
                elif kind == "disputed":
                    bucket = "disputed"
                elif kind == "out_of_scope":
                    bucket = "declined"
                elif kind == "deferred":
                    bucket = "deferred"
                elif kind in ("acted", "acted_differently"):
                    bucket = "absorbed"
                elif accepted:
                    bucket = "absorbed"
                else:
                    bucket = "ignored"
                buckets[bucket] += 1
                row[bucket] += 1
                # Verdict axis: a valid-but-unfixed issue is NOT a reporting
                # defect, so it is counted separately (never in `buckets`).
                v = vmap.get(iid)
                if v is None:
                    verdicts["unjudged"] += 1
                elif bool(v.get("fixed")):
                    verdicts["judged_fixed"] += 1
                else:
                    verdicts["judged_unfixed"] += 1
        rates: Dict[str, Optional[float]] = {"retract": None, "dispute": None}
        if reported:
            rates["retract"] = round(buckets["retracted"] / reported, 3)
            rates["dispute"] = round(buckets["disputed"] / reported, 3)
        return {"window": {"rounds": len(window), "genids": window,
                           "pending_rounds": pending},
                "reported": reported, "buckets": buckets, "verdicts": verdicts,
                "rates": rates, "by_key": by_key}

    def _fill_self_improve_payloads(self, outer: Any,
                                    recent_eval: Dict[str, Any],
                                    recent_plan: Dict[str, Any],
                                    outer_genids: Optional[List[Any]] = None) -> None:
        """Fill both self-improve payloads for THIS outer.

        Two fact classes, two gates (docs/19 §12.51, F6):

        * the cost material (``costs`` + ``cost_statement`` + its injection
          event) is a USAGE record and stays behind ``cost.record_usage``;
        * the CM module FAILURE reports (``cm_assembly``/``cm_policy``) are
          DIAGNOSTIC facts — the agent's own module is latched/disabled and
          this payload is the ONLY surface that can explain why (events.jsonl
          is not an agent surface). They therefore ride REGARDLESS of that
          switch.

        Before this split both sat inside one ``if self.record_usage:`` block,
        so turning usage recording off silently removed the failure report
        too — the module stayed disabled with no readable explanation. The
        cost block still runs FIRST so the default (usage on) prompt keeps its
        historical key order byte-identical.
        """
        if self.record_usage:
            for role, payload in (("evaluator", recent_eval),
                                  ("planner", recent_plan)):
                try:
                    own = [cost_ledger.compact(r)
                           for r in cost_ledger.self_session_costs(
                               self.output_dir, outer, role)]
                    payload["costs"] = {"own_sessions": [r for r in own if r]}
                    payload["cost_statement"] = self._cost_statement_self(
                        role, outer)
                    # Injection fact (B2, self seat): same bytes audit the
                    # plan/evaluate statements get (docs/10 §11.5 gap fix).
                    if payload["cost_statement"]:
                        self.log_event({"type": "cost_statement",
                                        "seat": "self_improve", "role": role,
                                        "bytes": len(payload["cost_statement"])})
                except Exception as e:  # noqa: BLE001 -- advisory, never fatal
                    soft_fail(f"self cost payload failed ({role}): {e}",
                              event_path=paths.events_path(self.output_dir),
                              event_type="cost_statement_build_failed",
                              seat="self_improve")
        for role, payload in (("evaluator", recent_eval),
                              ("planner", recent_plan)):
            try:
                # Docs/19 §12.45 + §12.60-O: reports are (role, seat, scope)
                # keyed — the self_improve/plan seat's MAIN-scope failure is
                # what self-improve repairs; the eval round's report is only a
                # fallback.
                cm_assembly_rep = self._cm_report_for(self._cm_assembly_report,
                                                      role)
                if cm_assembly_rep:
                    payload["cm_assembly"] = cm_assembly_rep
                cm_policy_rep = self._cm_report_for(self._cm_policy_report,
                                                    role)
                if cm_policy_rep:
                    payload["cm_policy"] = cm_policy_rep
            except Exception as e:  # noqa: BLE001 -- advisory, never fatal
                soft_fail(f"self cm report payload failed ({role}): {e}",
                          event_path=paths.events_path(self.output_dir),
                          event_type="cm_report_payload_failed",
                          seat="self_improve")
        # Reporting hygiene (docs/20 §6.6): the evaluator's OWN accuracy facts.
        # Deliberately NOT part of any fitness term -- once "false reports" move
        # a score, the optimal policy becomes "retract nothing, report less",
        # which would replace a visible self-correction with silence.
        if outer_genids:
            try:
                hyg = self._issue_hygiene(outer_genids)
                recent_eval["issue_hygiene"] = hyg
                self.log_event({"type": "issue_hygiene", "outer": outer,
                                "reported": hyg["reported"],
                                "buckets": hyg["buckets"],
                                "verdicts": hyg["verdicts"],
                                "rates": hyg["rates"],
                                "window": hyg["window"]})
            except Exception as e:  # noqa: BLE001 -- advisory, never fatal
                soft_fail(f"issue hygiene build failed (outer {outer}): {e}",
                          event_path=paths.events_path(self.output_dir),
                          event_type="issue_hygiene_failed", outer=outer)

    def _cm_latch_fingerprint(self, role: str, seat: str,
                              keys: Optional[Dict[str, Any]],
                              outer: Any = None,
                              kind: str = "assembly",
                              *, instance: Optional[str] = None) -> str:
        """Fingerprint of what an agent-owned CM module CONFIGURATION would
        deliver (kind = "assembly" | "policy").

        Effective ``cm_*`` keys + the bytes of the module that would be
        resolved (seat-suffixed workspace first, then committed). Both the
        design keys and the module are agent-editable; a change in either
        means "a different attempt is worth one try", so the latch releases.

        The ``instance`` decides WHICH live workspace is watched (docs/19
        §12.45): a seat resolves ``workspaces/<role>/<instance>__<seat>/src``
        (``cm_wiring.workspace_node``), so the fixed-root evaluation's
        ``outer_<N>_eval`` seat has a workspace the main seat never touches.
        Fingerprinting the main path for it made an eval-workspace fix
        invisible to the eval latch (the F4 blind spot, docs/19 §12.45.2).
        ``instance=None`` keeps the legacy ``outer_<O>__<seat>`` +
        ``outer_<O>`` candidates for direct-construction callers."""
        import hashlib
        import json as _json
        from gan.framework import cm_wiring
        try:
            cm_keys = {k: v for k, v in (keys or {}).items()
                       if isinstance(k, str) and k.startswith("cm_")}
            settings = _json.dumps(cm_keys, sort_keys=True, default=str)
            stem = cm_keys.get("cm_assembly" if kind == "assembly"
                               else "cm_policy")
            blobs = []
            workspace_roots: List[str] = []
            try:
                if self.output_dir and role and seat and (instance or outer is not None):
                    if instance:
                        # The tree the session ACTUALLY resolves from: the
                        # seat-keyed workspace of THIS instance (the same node
                        # _prepare_paths / role_broker create).
                        workspace_roots.append(os.path.join(
                            self.output_dir, "workspaces", role,
                            f"{instance}__{seat}", "src"))
                    else:
                        # workspace-first then committed: BOTH are
                        # agent-editable, so a change in either must release
                        # the latch. The live workspace is SEAT-SUFFIXED
                        # (``outer_<O>__<seat>/src``); the legacy unsuffixed
                        # layout stays as a fallback so an old run's latch
                        # still releases.
                        workspace_roots.append(os.path.join(
                            self.output_dir, "workspaces", role,
                            "outer_%s__%s" % (outer, seat), "src"))
                        workspace_roots.append(os.path.join(
                            self.output_dir, "workspaces", role,
                            "outer_%s" % outer, "src"))
            except Exception:  # noqa: BLE001 -- advisory
                workspace_roots = []
            paths: List[str] = []
            seen: set = set()
            for ws_root in workspace_roots:
                for path in cm_wiring.candidate_paths(
                        role,
                        stem if isinstance(stem, str) and stem.strip() else None,
                        # N5e: watch the tree the session ACTUALLY resolves
                        # from (_roles_root — the roles repo in split
                        # layout), not the task tree: in split layout the
                        # role modules do not exist under code_root, so the
                        # committed candidate silently vanished and
                        # committed edits could never release the latch.
                        committed_root=self._roles_root(),
                        workspace_root=ws_root) or []:
                    if path not in seen:
                        seen.add(path)
                        paths.append(path)
            for path in paths or []:
                try:
                    with open(path, "rb") as fh:
                        blobs.append(hashlib.sha256(fh.read()).hexdigest())
                except OSError:
                    continue
            return hashlib.sha256(
                (settings + "|" + "|".join(blobs)).encode("utf-8")).hexdigest()[:32]
        except Exception:  # noqa: BLE001 -- advisory: no latch on doubt
            return ""

    def _cm_latch_consume(self, role: str, seat: str,
                          keys: Optional[Dict[str, Any]],
                          outer: Any = None,
                          kind: str = "assembly",
                          *, instance: Optional[str] = None) -> bool:
        """True when this seat must start with the named module DISABLED
        (kind = "assembly" | "policy"; docs/19 §12.17).

        ``instance`` selects the (role, seat, scope) latch slot AND the live
        workspace the fingerprint watches, so the main seat and the fixed-root
        evaluation's ``outer_<N>_eval`` seat never release each other."""
        stem_key = "cm_assembly" if kind == "assembly" else "cm_policy"
        scope = self._cm_seat_scope(instance)
        slot = self._cm_agent_latch.get((role, seat, scope), {})
        latch = slot.get(kind)
        if not latch:
            return False
        if not (keys or {}).get(stem_key):
            return False
        fingerprint = self._cm_latch_fingerprint(role, seat, keys, outer, kind,
                                                 instance=instance)
        if fingerprint and fingerprint == latch.get("fp"):
            return True
        # the configuration changed -> the module deserves one fresh try
        slot.pop(kind, None)
        if not slot:
            self._cm_agent_latch.pop((role, seat, scope), None)
        soft_fail(f"cm {kind} latch released ({role}/{seat}/{scope}): the "
                  f"configuration changed",
                  event_path=paths.events_path(self.output_dir),
                  event_type=f"cm_{kind}_released", role=role, seat=seat,
                  scope=scope, stem=latch.get("stem"))
        return False

    def _cm_latch_record(self, role: str, seat: str,
                         keys: Optional[Dict[str, Any]],
                         summary: Optional[Dict[str, Any]],
                         outer: Any = None,
                         kind: str = "assembly",
                         *, instance: Optional[str] = None) -> None:
        """Latch a seat whose agent-owned module (kind) failed at least once
        this call, and keep the actionable report for the next self-improve
        session.

        The report/latch are scoped by ``instance`` (docs/19 §12.45): the eval
        round's failure is stored under its OWN scope, so the MAIN seat's
        report is not overwritten by a seat it never ran on."""
        report_key = "assembly_report" if kind == "assembly" else "policy_report"
        stem_key = "cm_assembly" if kind == "assembly" else "cm_policy"
        fail_key = "assembly_failures" if kind == "assembly" else "policy_failures"
        report_store = (self._cm_assembly_report if kind == "assembly"
                        else self._cm_policy_report)
        scope = self._cm_seat_scope(instance)
        report = (summary or {}).get(report_key)
        if report:
            # O (§12.60): seat is part of the KEY, not just a stamped field —
            # the plan seat and the self_improve seat of one role each run a
            # DIFFERENT session (different design keys are possible) and must
            # not overwrite each other's failure report.
            report_store[(role, seat, scope)] = {
                **report, "seat": seat, "scope": scope,
                "latched": kind in self._cm_agent_latch.get(
                    (role, seat, scope), {}),
            }
        if not summary or not summary.get(fail_key):
            return
        if not (keys or {}).get(stem_key):
            return
        slot = self._cm_agent_latch.setdefault((role, seat, scope), {})
        if kind in slot:
            return
        entry = {"fp": self._cm_latch_fingerprint(role, seat, keys, outer, kind,
                                                  instance=instance),
                 "stem": keys.get(stem_key),
                 "reason": str(report.get("last_error") or "")[:160],
                 "phase": report.get("phase"), "where": report.get("where")}
        if not entry["fp"]:
            return
        slot[kind] = entry
        soft_fail(f"cm {kind} latched for {role}/{seat}/{scope} "
                  f"({entry['stem']}: {entry['reason']}) — it will not be "
                  f"re-attempted until its configuration changes",
                  event_path=paths.events_path(self.output_dir),
                  event_type=f"cm_{kind}_latched", role=role, seat=seat,
                  scope=scope,
                  **{k: entry[k] for k in ("stem", "reason", "phase", "where")})

    def _seat_cm_summary(self, role_obj: Any, *,
                         role: Optional[str] = None, seat: Optional[str] = None,
                         keys: Optional[Dict[str, Any]] = None,
                         outer: Any = None
                         ) -> Optional[Dict[str, Any]]:
        """The settled CM summary for ONE seat call, transport-agnostic.

        in-process reads the session object; a cross-process seat published
        ``cm_session_summary`` on the event channel and the proxy stashed it.
        ONE summary shape either way (``CMSession.summary``) — the cost record
        and the receipt must not depend on which transport ran.

        When ``role``/``seat``/``keys`` are supplied it ALSO maintains the
        failure LATCH (docs/19 §12.14): one failed attempt keeps the module
        off until its configuration changes. The latch/report slot is keyed by
        the role object's ``instance`` (main vs the eval round's own seat)."""
        from gan.framework import cm_wiring
        summary = cm_wiring.summary_of(role_obj)
        if role and seat:
            instance = getattr(role_obj, "instance", None)
            try:
                self._cm_latch_record(role, seat, keys, summary, outer,
                                      kind="assembly", instance=instance)
                self._cm_latch_record(role, seat, keys, summary, outer,
                                      kind="policy", instance=instance)
            except Exception:  # noqa: BLE001 -- advisory bookkeeping
                pass
        return summary

    def _seat_cm_clear(self, role_obj: Any) -> None:
        """Drop BOTH shapes after the call (no stamp leak across seats).

        ``last_cm_summary`` goes too: a settled summary must never be
        re-attributed to the NEXT seat call (the proxy also clears it before
        every call, this is the second lock on the same door)."""
        for attr in ("cm_session", "cm_descriptor", "last_cm_summary"):
            try:
                setattr(role_obj, attr, None)
            except Exception:  # noqa: BLE001 -- advisory
                pass

    def _plan_seat_cm_open(self, role_obj: Any, *, outer: Any, genid: Any,
                           traj_genids: Any) -> Dict[str, Any]:
        """The ONE seat wiring for a planner ``plan()`` session — MAIN and the
        fixed-root evaluation's throwaway planner alike (docs/19 §12.45).

        Clamps the planner's OWN design cost keys (single authority), stamps
        the per-session token soft stop + ``session_cm_mode``, installs the CM
        session/descriptor, and records ``cost_keys_applied``. Every step is
        advisory: a wiring failure degrades to "no seam" and SPEAKS — it never
        fails the seat call. Returns the effective keys (the caller threads
        ``patch_retry_k`` / ``max_tool_calls`` from them, so the eval seat
        honours the same design keys the main seat does).
        """
        plan_ck: Dict[str, Any] = {}
        plan_clamps: List[Dict[str, Any]] = []
        try:
            plan_ck, plan_clamps = self._effective_cost_keys("planner", {
                "plan_max_tool_calls": self.plan_max_tool_calls,
                "patch_retry_k": self.patch_retry_k,
                "plan_token_budget": None,
            })
        except Exception as e:  # noqa: BLE001 -- advisory: no seam on doubt
            soft_fail(f"cost-key clamp failed (planner/plan): {e}")
        try:
            role_obj.session_token_budget = plan_ck.get("plan_token_budget")
            # slice 前端档位归座 (docs/10 §11.5): the PLAN session's
            # read_trajectory presentation follows the planner's own design
            # cm_mode (stamped onto the AccessContext by the role) — visible
            # sets are untouched. The eval seat runs the SAME design, so it
            # must not silently present as passthrough.
            role_obj.session_cm_mode = plan_ck.get("cm_mode")
        except Exception as e:  # noqa: BLE001 -- advisory stamp
            soft_fail(f"session cost stamp failed (planner/eval: token "
                      f"budget / cm_mode): {e}")
        self._seat_cm_install(role_obj, "planner", plan_ck, seat="plan",
                              outer=outer, genid=genid,
                              traj_genids=traj_genids)
        try:
            self._emit_cost_keys_applied("planner", "plan", genid,
                                         plan_ck, plan_clamps)
        except Exception as e:  # noqa: BLE001 -- audit emit is advisory
            soft_fail(f"cost_keys_applied emit failed (planner/plan): {e}")
        return plan_ck

    def _plan_seat_cm_close(self, role_obj: Any, *, outer: Any,
                            keys: Optional[Dict[str, Any]]
                            ) -> Optional[Dict[str, Any]]:
        """Settled summary + stamp clear for a planner ``plan()`` session.

        MUST run on success AND failure (N5d): a failed session's
        proxy-stashed summary is dropped by the clear otherwise, so its CM
        failure would never reach the latch/report. Returns the summary.
        """
        summary = None
        try:
            if keys is not None:
                summary = self._seat_cm_summary(role_obj, role="planner",
                                                seat="plan", keys=keys,
                                                outer=outer)
        finally:
            self._seat_cm_clear(role_obj)
            for attr in ("session_token_budget", "session_cm_mode"):
                try:
                    setattr(role_obj, attr, None)
                except Exception:  # noqa: BLE001 -- advisory
                    pass
        return summary

    # ---------------------------------------------------------------- retries
    # A TRANSIENT gateway failure used to cost a whole GENERATION. `genid` is
    # taken (`_gen_counter += 1`) BEFORE the plan session runs, so
    # `_archive_invalid("planner_failed")` + `continue` moves on to a NEW genid
    # and the failed one is burnt: measured 2026-11-26, `challenge_verify_1126b`
    # lost gen 2 to five back-to-back 502s at 14:42-15:02 (the gateway hangs
    # 92-183s and THEN 502s, so the 300s retry window admitted only two
    # attempts). Retrying the SAME session is strictly cheaper than re-running
    # the round and keeps the genid, so the lineage is unaffected.
    #
    # The exception TYPE cannot cross the role-process boundary: every remote
    # error arrives as `RoleProcessError("role worker <Name>: <message>")`
    # (role_process._remote_exception), so the marker has to be matched in the
    # TEXT. Deliberately narrow -- retrying a real bug would just burn money.
    TRANSIENT_ROLE_ERROR_MARKERS = (
        "TransientUpstreamError",       # agent/llm.py's own transient class
        "upstream proxy failure",       # llm_proxy's SYNTHETIC 502
        "APIConnectionError", "APITimeoutError",
        "InternalServerError", "ServiceUnavailableError", "RateLimitError",
        "Connection error", "connection reset", "timed out", "timeout",
    )

    @classmethod
    def _is_transient_role_error(cls, exc: BaseException) -> bool:
        text = f"{type(exc).__name__}: {exc}"
        low = text.lower()
        return any(m.lower() in low for m in cls.TRANSIENT_ROLE_ERROR_MARKERS)

    def _run_plan_session(self, *, call_kwargs: Dict[str, Any], disable_plan: bool,
                          parent_cfg: Dict[str, Any], parent: Any,
                          parents: List[Any], genid: Any, outer: int, inner: int,
                          plan_ck: Dict[str, Any], planner_attr: Any) -> Optional[Dict[str, Any]]:
        """Run the plan session, retrying a TRANSIENT failure on the SAME genid.

        Returns the plan result, or ``None`` when the round must be skipped (the
        invalid node + checkpoint are already written). Bothered to be a helper
        so the retry logic is unit-testable without a live loop.
        """
        from gan.framework import code_repo
        attempt = 0
        while True:
            try:
                if disable_plan:
                    # A1: skip the planner -- task runs on the parent (seed)
                    # config; evaluator still judges. Downstream consumers all
                    # tolerate an empty plan_result.
                    self.log_event({"type": "ablation_skip_plan", "genid": str(genid)})
                    return self._empty_plan_result(parent_cfg)
                return planner_attr.plan(**call_kwargs) or {}
            except code_repo.RepoIntegrityError:
                raise  # undefined code tree: never degrade to planner_failed
            except Exception as e:  # noqa: BLE001 -- classified below
                attempt += 1
                if attempt <= self.planner_retry_k and self._is_transient_role_error(e):
                    self.log_event({
                        "type": "planner_retry", "outer": outer, "inner": inner,
                        "genid": str(genid), "attempt": attempt,
                        "max_attempts": self.planner_retry_k + 1,
                        "error": f"{type(e).__name__}: {e}"[:300],
                    })
                    continue
                # N5d: a FAILED session must feed the latch the same way a
                # successful one does -- a recoverable failure has the
                # proxy-stashed summary, and it is dropped by the clear unless
                # read first (the ONE close helper does it).
                summary = self._plan_seat_cm_close(planner_attr, outer=outer, keys=plan_ck)
                if attempt > 1:
                    self.log_event({
                        "type": "planner_retry_exhausted", "outer": outer,
                        "inner": inner, "genid": str(genid), "attempts": attempt,
                        "error": f"{type(e).__name__}: {e}"[:300],
                    })
                self._archive_invalid("planner_failed", parent, parents, genid,
                                      str(e), outer=outer, inner=inner)
                # E (2026-11-27): the failed session's spend is REAL. Record it
                # (with whatever the pre-crash trajectory already holds) and
                # write the generation's cost.json -- an invalid round used to
                # leave no cost trace at all.
                self._record_session_cost("planner", "plan", outer, genid,
                                          cm_summary=summary, failed=True, error=e)
                self._write_gen_cost(genid, outer)
                self._save_checkpoint("inner", outer, inner)
                return None

    def _run_evaluate_session(self, *, call_kwargs: Dict[str, Any], child: Any,
                              genid: Any, outer: int, inner: int,
                              eval_ck: Dict[str, Any]) -> Optional[Any]:
        """Evaluate session with the same transient retry as the plan seat.

        The child node already exists here (the task round has run and been
        paid for), so retrying the JUDGE is the cheapest possible recovery --
        losing the generation would throw away the task tokens too.
        """
        from gan.framework import code_repo
        payload = dict(getattr(self.evaluator, "framework_feedback", None) or {})
        # This field is rendered by the frozen base role only AFTER reveal.
        payload["mechanism_observations"] = child.meta.get("mechanism_observations")
        self.evaluator.framework_feedback = payload
        attempt = 0
        while True:
            try:
                return self.evaluator.evaluate(**call_kwargs)
            except code_repo.RepoIntegrityError:
                raise  # undefined code tree: never degrade to evaluator_failed
            except Exception as e:  # noqa: BLE001 -- classified below
                attempt += 1
                if attempt <= self.planner_retry_k and self._is_transient_role_error(e):
                    self.log_event({
                        "type": "evaluator_retry", "outer": outer, "inner": inner,
                        "genid": str(genid), "attempt": attempt,
                        "max_attempts": self.planner_retry_k + 1,
                        "error": f"{type(e).__name__}: {e}"[:300],
                    })
                    continue
                self._seat_cm_summary(self.evaluator, role="evaluator",
                                      seat="evaluate", keys=eval_ck, outer=outer)
                self._seat_cm_clear(self.evaluator)  # no stamp leak
                child.valid_parent = False
                child.meta["invalid"] = True
                child.meta["invalid_reason"] = "evaluator_failed"
                child.meta["invalid_detail"] = str(e)[:500]
                if attempt > 1:
                    self.log_event({
                        "type": "evaluator_retry_exhausted", "outer": outer,
                        "inner": inner, "genid": str(genid), "attempts": attempt,
                        "error": f"{type(e).__name__}: {e}"[:300],
                    })
                # Same invalid tail as _archive_invalid -- one shared helper so
                # both paths (and their scores row) can never drift apart.
                self._finalize_invalid_node(child, "evaluator_failed", str(e),
                                            outer, inner)
                # E (2026-11-27): the judge's spend AND the task round's spend
                # are real money -- write them instead of dropping the round's
                # cost trace entirely.
                self._record_session_cost("evaluator", "evaluate", outer, genid,
                                          failed=True, error=e)
                self._write_gen_cost(genid, outer)
                self._save_checkpoint("inner", outer, inner)
                return None

    def _task_budget_keys(self, parent: Any) -> Optional[Dict[str, Any]]:
        """Effective TASK-side reserved keys of the design the child will
        inherit (the selected parent's config) — the plan statement's
        "本代预算生效值" section (docs/10 §4). Ceiling applied."""
        try:
            cfg = self._parent_config(parent)
            effective, _clamps = cost_keys.effective_all(
                "task", cfg, ceiling_token_budget=self.token_budget_per_gen)
            out = {k: v for k, v in effective.items() if v is not None}
            return out or None
        except Exception:  # noqa: BLE001 -- advisory
            return None

    def _finalize_invalid_node(self, node: Node, reason: str, detail: str,
                               outer: Optional[int], inner: Optional[int]) -> None:
        """Shared tail of EVERY invalid-child path: archive the
        node, clean the work dir, persist the invalid record, log loudly -- and
        append a scores row so the generation is visible to score consumers.
        Authority evidence stays in ``runs/<genid>/``; the row (score None,
        score_status "invalid") only asserts that the generation existed and
        produced no measurable score."""
        node.valid_parent = False
        node.status = "invalid"
        node.value.score = None
        node.value.score_status = "invalid"
        node.meta["invalid"] = True
        node.meta["invalid_reason"] = reason
        node.meta["invalid_detail"] = detail[:500]
        if outer is not None:
            node.meta["outer_id"] = outer
        self._challenge_release(node.genid)
        self.task_tree.add_node(node)
        prune.safe_rmtree(
            paths.work_dir(self.output_dir, node.genid),
            label=f"work dir cleanup (invalid genid {node.genid})",
            event_path=paths.events_path(self.output_dir))
        self._write_invalid(node.genid, reason, detail, outer, inner)
        self.log_event({"type": "inner_invalid", "genid": node.genid,
                        "outer": outer, "inner": inner,
                        "reason": reason, "detail": detail[:300]})
        self._append_score(node)

    def _archive_invalid(
        self, reason: str, parent: Optional[Node], parents: List[Node], genid: Any,
        detail: str = "", outer: Optional[int] = None, inner: Optional[int] = None,
    ) -> Node:
        meta = {"invalid": True, "invalid_reason": reason, "invalid_detail": detail[:500]}
        if outer is not None:
            meta["outer_id"] = outer
        node = Node(
            genid=genid,
            parent_genid=(parent.genid if parent is not None else None),
            parents=[p.genid for p in (parents or [])] or ([parent.genid] if parent is not None else []),
            valid_parent=False,
            status="invalid",
            value=NodeValue(score=None, score_status="invalid"),
            meta=meta,
        )
        self._finalize_invalid_node(node, reason, detail, outer, inner)
        return node

    def _write_invalid(self, genid: Any, reason: str, detail: str = "",
                       outer: Optional[int] = None, inner: Optional[int] = None) -> None:
        """Persist a minimal record so a missing ``runs/<genid>`` is explainable."""
        try:
            d = paths.runs_dir(self.output_dir, genid)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "invalid.json"), "w", encoding="utf-8") as f:
                json.dump({"genid": str(genid), "reason": reason, "detail": detail[:1000],
                           "outer": outer, "inner": inner}, f, ensure_ascii=False, indent=2)
        except Exception as e:
            soft_fail(f"invalid.json write failed for genid {genid}: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="invalid_record_write_failed",
                      genid=str(genid), reason=reason)

    # -- checkpoints -------------------------------------------------------
    def _state_dict(self, outer: int, inner: int) -> Dict[str, Any]:
        return {
            "gen_counter": self._gen_counter,
            # parent_feedback / parent_digest / parent_receipt are NOT
            # checkpointed -- they are rebuilt from parent.meta at the next
            # selection; the per-round record lives on the tree.
            "digests": self._digests,
            # Per-role self receipts ride the checkpoint (consumed by the next
            # outer's self_improve; cannot be rebuilt from the tree).
            "self_receipts": dict(self._self_receipts),
            "outer_versions": dict(self._outer_versions),
            "candidate_parent_outer": getattr(self, "_candidate_parent_outer", None),
            "candidate_ready_outer": getattr(self, "_candidate_ready_outer", None),
            "advantages": self._advantages,
            "prev_predicted": self._prev_predicted,
            "prev_benchmark": self._prev_benchmark,
            "role_commits": dict(self._role_commits),
            "selected_history": {str(k): v for k, v in self._selected_history.items()},
            "attempt": self._attempt,
            "outer": outer,
            "inner": inner,
        }

    def _load_state(self, state: Dict[str, Any]) -> None:
        self._gen_counter = int(state.get("gen_counter", self._gen_counter))
        # Legacy ``last_feedback`` / ``last_digest`` state keys are deliberately
        # ignored (the mirrors are rebuilt from parent.meta at the next
        # selection).
        self._digests = list(state.get("digests") or [])
        self._self_receipts = dict(state.get("self_receipts") or {})
        self._outer_versions = dict(state.get("outer_versions") or {})
        self._candidate_parent_outer = state.get("candidate_parent_outer")
        self._candidate_ready_outer = state.get("candidate_ready_outer")
        self._advantages = list(state.get("advantages") or [])
        self._prev_predicted = state.get("prev_predicted")
        self._prev_benchmark = state.get("prev_benchmark")
        self._role_commits = dict(state.get("role_commits") or {})
        self._selected_history = {int(k): int(v)
                                  for k, v in (state.get("selected_history") or {}).items()}

    def _save_checkpoint(self, boundary: str, outer: int, inner: int) -> None:
        if not self.enable_checkpoint:
            return
        code = None
        if self.code_root:
            from gan.framework import code_repo
            # A git-layer failure must NOT be recorded as "no code layer" —
            # the resume path would then silently skip code-state restoration and
            # run on an undefined baseline. Let RepoIntegrityError abort the run.
            code = {"commit": code_repo.current_commit(self._task_root())}
            if self.roots.layout == "split":
                # Three-commit record (docs/12 §11): task HEAD + roles HEAD + the
                # per-role last self-improve commits (planner/evaluator share the
                # roles repo, so the HEAD fallback covers a role that never
                # self-improved this outer).
                roles_head = code_repo.current_commit(self._roles_root())
                code["roles_commit"] = roles_head
                code["planner_commit"] = self._role_commits.get("planner") or roles_head
                code["evaluator_commit"] = self._role_commits.get("evaluator") or roles_head
        ckpt.save_checkpoint(
            self.output_dir,
            boundary=boundary,
            state=self._state_dict(outer, inner),
            trees=ckpt.capture_trees(self.task_tree, self.planner_tree, self.evaluator_tree),
            designs=ckpt.snapshot_designs(self.output_dir, ["planner", "evaluator"]),
            index=(outer if boundary == "outer" else None),
            code=code,
            writer=self.ledger_writer,
        )

    # -- supernode (docs/13 §2.3) -----------------------------------------
    def _anchor_points(self, genid: Any) -> Optional[float]:
        """Points earned on the run-persistent anchor core, or ``None``.

        R4: ``benchmark.mean`` re-draws its question set every generation
        (``derive_sample_seed``), so comparing two generations on it compares two
        different exams -- at 30 questions the standard error is ~0.16, i.e. a
        "no improvement" verdict on it is mostly question-set noise. The anchor
        core is the only part of the sample held identical across generations,
        so its points total is a cross-generation comparable signal. IMO proof
        labels retain their granularity (incorrect=0, partial=1, almost=6,
        correct=7) instead of collapsing every non-correct answer to zero.

        An anchor the generation did not answer counts as WRONG (a missing answer
        is a miss, not an incomparable observation); ``None`` means there is
        nothing to compare at all (no anchor core, or no report).
        """
        if not self.anchor_ids:
            return None
        per_q = self._read_per_question(genid)
        if not per_q:
            return None
        return float(sum(per_q.get(q, 0.0) for q in self.anchor_ids))

    def _anchor_stats(self, genid: Any) -> tuple:
        """``(correct, answered)`` on the anchor core, for PARENT SELECTION.

        Deliberately different from :meth:`_anchor_correct`: that one asks "did
        this generation move on the fixed exam?" and scores a missing anchor as a
        MISS (a generation that answered nothing did not improve). Selection asks
        "which node is best?", where a missing answer is not evidence at all --
        counting it as a miss would systematically demote every truncated or
        partially-covered generation. So ``answered`` counts observed rows only,
        and ``_wilson_lcb`` refuses ``answered == 0`` outright.

        The node stamp is written once per generation (``anchor_correct`` /
        ``anchor_n`` in ``Node.meta``) so selecting a parent never re-reads
        ``report.json`` per candidate, and a resumed run keeps ONE definition.
        """
        if not self.anchor_ids:
            return None, 0
        node = self.task_tree.get(genid)
        if node is not None:
            c = node.meta.get("anchor_correct")
            n = node.meta.get("anchor_n")
            if (isinstance(c, (int, float)) and not isinstance(c, bool)
                    and isinstance(n, int) and not isinstance(n, bool) and n > 0):
                return float(c), int(n)
        per_q = self._read_per_question(genid)
        if not per_q:
            return None, 0
        answered = [q for q in self.anchor_ids if q in per_q]
        if not answered:
            return None, 0
        return float(sum(per_q[q] for q in answered)), len(answered)

    def _backfill_anchor_stamps(self) -> int:
        """Stamp ``anchor_correct``/``anchor_n`` on restored nodes (resume).

        The LCB selector reads ``Node.meta`` ONLY (by design: one read per
        generation, not one per candidate). A tree restored from a checkpoint --
        or written before the stamp existed -- carries no anchor evidence in
        meta even though ``runs/<genid>/report.json`` is right there, so without
        this backfill a resumed run would silently treat every earlier generation
        as "not measured" and pick among the new ones only. Persisted through
        ``tree.update`` so the evidence is durable (a second resume is a no-op).
        """
        if not self.anchor_ids:
            return 0
        stamped = 0
        for node in list(self.task_tree.nodes.values()):
            if node.meta.get("anchor_n"):
                continue
            if node.value.score_status not in _MEASURED:
                continue
            c, n = self._anchor_stats(node.genid)
            if n <= 0:
                continue
            node.meta["anchor_correct"] = int(c or 0)
            node.meta["anchor_n"] = int(n)
            self.task_tree.update(node.genid, meta=node.meta)
            stamped += 1
        return stamped

    # -- challenge lifecycle (docs/21) -------------------------------------
    @staticmethod
    def _challenge_anchor_k(domain_cfg: Dict[str, Any], num_samples: int) -> int:
        """How many of a generation's episodes are the FROZEN anchor core.

        Episode domains do NOT use ``sampling.anchor_k`` (that is a QUESTION
        count, default 10): the episode core is declared per domain as
        ``anchor_episodes_per_task`` with ``auto`` = ``min(n, max(1, n // 2))`` --
        the same rule ``task_execution.ensure_sampling_seed`` applies. Reading the
        question number here made the budget check refuse healthy runs
        (measured: anchor_k(10) + max_k(2) > num_samples(10)).
        """
        n = max(0, int(num_samples or 0))
        if (domain_cfg or {}).get("episode_tasks"):
            declared = (domain_cfg or {}).get("anchor_episodes_per_task", "auto")
            if str(declared).strip().lower() in ("", "auto"):
                return min(n, max(1, n // 2))
            try:
                return max(0, int(declared))
            except (TypeError, ValueError):
                return min(n, max(1, n // 2))
        return 0

    def _challenge_domain_cfg(self) -> Dict[str, Any]:
        """This run's domain registry entry (the ``challenge_space`` lives there)."""
        try:
            return resolve_domain(load_registry(), self.challenge_domain) or {}
        except Exception:  # noqa: BLE001 -- unresolved domain = no challenge config
            return {}

    def _challenge_lines(self, domain_cfg: Optional[Dict[str, Any]] = None
                         ) -> Dict[str, float]:
        """The declared per-episode defect lines for this domain (``{}`` if none)."""
        cfg = domain_cfg if domain_cfg is not None else self._challenge_domain_cfg()
        contract = (cfg or {}).get("output_contract") or {}
        try:
            return dict(defect_lines_mod.declared(contract))
        except RuntimeError as exc:
            self.log_event({"type": "challenge_defect_lines_invalid", "error": str(exc)})
            return {}

    def _challenge_report(self, genid: Any) -> Dict[str, Any]:
        """The generation's own report.json (episode rows live here)."""
        try:
            p = os.path.join(paths.runs_dir(self.output_dir, genid), "report.json")
            if not os.path.isfile(p):
                return {}
            with open(p, "r", encoding="utf-8") as f:
                rep = json.load(f)
            return rep if isinstance(rep, dict) else {}
        except Exception:  # noqa: BLE001 -- absent evidence is not a crash
            return {}

    def _challenge_data(self) -> Dict[str, Any]:
        """Load (once) the run's blind challenge ledger."""
        if self._challenge_cache is None:
            self._challenge_cache = _challenge_ledger_mod.load(
                self.output_dir, self.challenge_domain)
        return self._challenge_cache

    def _challenge_save(self) -> None:
        _challenge_ledger_mod.save(self.output_dir, self._challenge_cache or
                                   _challenge_ledger_mod.empty(self.challenge_domain),
                                   self.ledger_writer, self.challenge_domain)

    def _challenge_authoring_round(self, genid: Any, proposals: int,
                                   admitted: int, *, judge: bool = True) -> None:
        """Record whether this round's authoring was COMPLIANT (docs/21 §16).

        A RULE, not a score. "There was something citable and you authored
        nothing" is a compliance failure; making it a fitness penalty would pay
        the evaluator for authoring something -- anything -- which is the failure
        mode the closed vocabularies exist to prevent. So it is an event plus two
        counters (``rounds`` / ``missed``) persisted on the ledger, and the count
        is mirrored to the author's next session so it can see its own record.

        The citable table is read from the broker mirror because that is exactly
        what the author was SHOWN before it wrote: judging compliance against a
        table recomputed afterwards would let a mid-round difference create a
        violation nobody could have avoided.
        """
        try:
            shown = ((getattr(self.broker, "challenge", None) or {}).get("citable") or {})
            shown = (shown.get(str(genid)) or shown) if isinstance(shown, dict) else {}
            families = sum(len(v) for v in shown.values() if isinstance(v, dict)) \
                if shown else 0
            ledger = self._challenge_data()
            book = ledger.get("authoring")
            if not isinstance(book, dict):
                book = {}
            book["rounds"] = int(book.get("rounds") or 0) + 1
            reason = ""
            if judge and families and admitted <= 0:
                reason = ("no_proposal_despite_citable" if proposals <= 0
                          else "no_admitted_proposal")
                book["missed"] = int(book.get("missed") or 0) + 1
                book["last_reason"] = reason
                book["last_genid"] = str(genid)
            book["last_citable_families"] = int(families)
            book["last_proposals"] = int(proposals)
            book["last_admitted"] = int(admitted)
            ledger["authoring"] = book
            self._challenge_save()
            if reason:
                self.log_event({"type": "challenge_authoring_missed",
                                "genid": str(genid), "reason": reason,
                                "citable_families": int(families),
                                "proposals": int(proposals),
                                "admitted": int(admitted),
                                "missed_total": int(book["missed"]),
                                "rounds_total": int(book["rounds"])})
        except Exception as e:  # noqa: BLE001 -- compliance bookkeeping is advisory
            self.log_event({"type": "challenge_authoring_book_failed",
                            "genid": str(genid),
                            "error": f"{type(e).__name__}: {e}"[:300]})

    def _challenge_resolve_issue(self, proposal: Dict[str, Any], genid: Any,
                                 defect_class: str,
                                 issue_by_id: Dict[str, Dict[str, Any]]
                                 ) -> Tuple[Optional[str], str]:
        """Resolve a proposal's cited issue: ``(issue_id, issue_key)`` or refuse.

        Returns ``("", "")`` for an UNLINKED proposal (accepted, counted) and
        ``(None, "")`` when the proposal must be skipped: the citation names no
        issue of this round, or the issue's ``issue_key`` is not the defect class
        being challenged. Refusing beats accepting a link that points at a
        different finding -- that would make the join rate look real while the
        pairs are wrong.

        Handles are compared generation-agnostically: the tool sees the author's
        bare ``i-1`` and ``_qualify_issue_ids`` has already rewritten the issues
        to ``g<genid>/i-1`` by the time this runs.
        """
        def bare(value: Any) -> str:
            text = str(value or "").strip()
            head, sep, tail = text.partition("/")
            return tail if (sep and head.startswith("g")) else text

        raw = str(proposal.get("issue_id") or "").strip()
        wanted = bare(raw)
        if not wanted:
            self.log_event({"type": "challenge_unlinked", "genid": str(genid),
                            "defect_class": defect_class,
                            "family": str(proposal.get("family") or ""),
                            "reason": "no issue cited by the author"})
            return "", ""
        target = issue_by_id.get(raw)
        if target is None and raw == wanted:
            for qid, it in issue_by_id.items():
                if bare(qid) == wanted:
                    target = it
                    break
        if target is None:
            self.log_event({"type": "challenge_rejected", "genid": str(genid),
                            "defect_class": defect_class,
                            "family": str(proposal.get("family") or ""),
                            "reason": f"unknown_issue_id:{raw}"[:400]})
            return None, ""
        key = str(target.get("issue_key") or "").strip()
        if key != defect_class:
            self.log_event({"type": "challenge_rejected", "genid": str(genid),
                            "defect_class": defect_class,
                            "family": str(proposal.get("family") or ""),
                            "reason": (f"issue_key_mismatch: issue {raw} was reported "
                                       f"as '{key}'")[:400]})
            return None, ""
        return str(target.get("issue_id") or raw).strip(), key

    def _challenge_lock_from_eval(self, ctx: Any, genid: Any,
                                  outer: int) -> List[str]:
        """Lock the evaluator's proposals for this generation (blind, bounded).

        Runs AFTER the evaluate session (so the proposals are complete) and
        BEFORE the score is used for anything downstream: the ledger's blind lock
        is the structural guarantee that a challenge cannot be written with the
        answer visible. Every refusal is recorded as ``challenge_rejected`` with
        its reason -- "the evaluator proposed 3 and 2 were admitted" must be
        auditable, not inferred from an empty ledger.
        """
        if not self.challenge_enabled or not self._challenge_cfg_state.get("authorable"):
            return []
        proposals = [dict(c) for c in (getattr(ctx, "challenges", None) or [])
                     if isinstance(c, dict)]
        if not proposals:
            # Still a ROUND: the author was shown a citable table and produced
            # nothing. Recorded before the early return (docs/21 §16).
            self._challenge_authoring_round(genid, 0, 0)
            return []
        rows = list(_challenge_episode_rows(self._challenge_report(genid)).values())
        if not rows:
            # NO usable report = this generation's evidence does not exist, so no
            # family can be citable and no question can be adjudicated. Say THAT,
            # not "the family is not in the report": the two readings cost an hour
            # each to tell apart in the field (2026-11-19: every episode aborted on
            # an upstream 429, the harness raised, the report never landed, and the
            # refusal blamed the evaluator's perfectly valid family choice).
            self.log_event({
                "type": "challenge_rejected", "genid": str(genid),
                "reason": ("generation_report_unavailable: the round produced no "
                           "report rows, so no family can be evidenced"),
                "proposals": len(proposals),
            })
            # No report = the published table was empty too, so this is a ROUND
            # with nothing citable: counted, never blamed on the author.
            self._challenge_authoring_round(genid, len(proposals), 0, judge=False)
            return []
        cfg = self._challenge_domain_cfg()
        admitted: List[Dict[str, Any]] = []
        qids: List[str] = []
        pairs: List[Dict[str, Any]] = []
        author_criteria: List[str] = []
        # ISSUE ↔ CHALLENGE JOIN (docs/21 §19). The tool already checked the
        # citation against the issues reported this round; it is re-checked HERE
        # because the loop owns the ledger, the tool is agent-reachable code, and
        # a proposal can arrive from a replayed/older child. The join is SOFT: an
        # empty ``issue_id`` is legal and merely counted (a hard requirement was
        # measured to refuse the only proposal a 3-outer run produced).
        issue_by_id: Dict[str, Dict[str, Any]] = {}
        for it in (getattr(ctx, "issues", None) or []):
            if isinstance(it, dict) and str(it.get("issue_id") or "").strip():
                issue_by_id[str(it["issue_id"]).strip()] = it
        try:
            ledger = self._challenge_data()
            evaluator_version = self._design_hash("evaluator") or "unknown"
            seen_instances = [row for row in (ledger.get("challenges") or {}).values()
                              if isinstance(row, dict)]
            previous = {
                (row.get("defect_class"), row.get("family")): row
                for row in seen_instances
                if str(row.get("producer_node")) == str(genid) and row.get("outer") == outer
                and row.get("producer_evaluator_version") == evaluator_version
            }
            used_seeds, used_prints = [], []
            from utils.episode_seed import split_episode_id
            seed_path = paths.ckpt_dir(self.output_dir)
            with open(os.path.join(seed_path, "sample_seed.json"), encoding="utf-8") as stream:
                seed_info = json.load(stream)
            fixed_ids = (list(seed_info.get("anchor_ids") or [])
                         + list(seed_info.get("eval_episode_ids") or []))
            used_seeds.extend(split_episode_id(eid)[1] for eid in fixed_ids)
            for other in seen_instances:
                for side in ("train", "eval"):
                    instance = (other.get("instances") or {}).get(side) or {}
                    if instance.get("seed") is not None:
                        used_seeds.append(int(instance["seed"]))
                    if instance.get("grid_sha1"):
                        used_prints.append(str(instance["grid_sha1"]))
            base_seed = int(seed_info["base_seed"]) + int(genid)
            lines = self._challenge_lines(cfg)
            for proposal in proposals:
                defect_class = str(proposal.get("defect_class") or "")
                link_id, link_key = self._challenge_resolve_issue(
                    proposal, genid, defect_class, issue_by_id)
                if link_id is None:      # dangling or mismatched citation
                    continue
                proposal["issue_id"] = link_id
                proposal["issue_key"] = link_key
                citable = _challenge_questions.citable_families(
                    self.challenge_domain, defect_class, rows,
                    (cfg.get("output_contract") or {}))
                try:
                    row = _challenge_questions.validate_admission(
                        proposal, domain=self.challenge_domain,
                        used=len(admitted), max_k=self.challenge_max_k,
                        existing=admitted, citable=citable,
                        forbidden_ids=(self.anchor_ids or []),
                    )
                except Exception as e:  # noqa: BLE001 -- A/B refusal, never fatal
                    self.log_event({"type": "challenge_rejected", "genid": str(genid),
                                    "defect_class": defect_class,
                                    "family": str(proposal.get("family") or ""),
                                    "reason": str(e)[:400]})
                    continue
                old = previous.get((defect_class, row["family"])) or {}
                pair = old.get("instances")
                qid = str(old.get("qid") or "")
                if not pair:
                    # Freeze only after both generated instances AND the old
                    # diagnosis episode can be placed in the same difficulty band.
                    for evidence in rows:
                        if (evidence.get("task") != row["family"]
                                or _balrog_primitive(self.challenge_domain, defect_class,
                                                     evidence, lines) is not True):
                            continue
                        qid = str(evidence["id"])
                        try:
                            generated = _challenge_questions.materialize_pair(
                                row, domain=self.challenge_domain, domain_cfg=cfg,
                                base_seed=base_seed, exclude_seeds=used_seeds,
                                exclude_fingerprints=used_prints, source_id=qid)
                        except _challenge_questions.ChallengeAdmissionError:
                            continue
                        pair = {key: generated[key] for key in ("source", "train", "eval", "band")}
                        break
                if not pair or not qid:
                    self.log_event({"type": "challenge_rejected", "genid": str(genid),
                                    "defect_class": defect_class, "family": row["family"],
                                    "reason": "no_comparable_source_and_instance_pair"})
                    continue
                admitted.append(row)
                qids.append(qid)
                pairs.append(pair)
                render = _challenge_adjudication.repair_obligation_for(self.challenge_domain)
                author_criteria.append(row["repair_criterion"])
                if render is not None:
                    row["repair_criterion"] = render(
                        defect_class, lines, self.challenge_progression_tol)
                for side in ("train", "eval"):
                    used_seeds.append(int(pair[side]["seed"]))
                    used_prints.append(str(pair[side]["grid_sha1"]))
            if not admitted:
                self._challenge_authoring_round(genid, len(proposals), 0)
                return []

            # Stage the entire admission. A failed materialization or a ledger
            # conflict cannot leave an unplayable LOCKED row in the live cache.
            staged = deepcopy(ledger)
            ids = _challenge_ledger_mod.lock(
                staged, domain=self.challenge_domain, outer=outer,
                producer_node=genid, evaluator_version=evaluator_version,
                challenges=admitted, allowed_families={r["family"] for r in admitted},
                max_k=self.challenge_max_k, qids=qids)
            for cid, pair, criterion in zip(ids, pairs, author_criteria):
                record = staged["challenges"][cid]
                record.setdefault("author_repair_criterion", criterion)
                if record.get("instances") != pair:
                    _challenge_ledger_mod.attach_instances(staged, challenge_id=cid, instances=pair)
            _challenge_ledger_mod.save(self.output_dir, staged, self.ledger_writer,
                                       self.challenge_domain)
            self._challenge_cache = staged
            for cid, row in zip(ids, admitted):
                self.log_event({"type": "challenge_locked", "genid": str(genid),
                                "challenge_id": cid, "defect_class": row["defect_class"],
                                "family": row["family"], "issue_id": row.get("issue_id"),
                                "issue_key": row.get("issue_key")})
            self._challenge_authoring_round(genid, len(proposals), len(admitted))
            return ids
        except Exception as e:  # noqa: BLE001 -- challenge machinery never sinks a round
            self.log_event({"type": "challenge_lock_failed", "genid": str(genid),
                            "error": f"{type(e).__name__}: {e}"[:400]})
            # A framework failure is not an authoring miss: count the round only.
            self._challenge_authoring_round(genid, len(proposals), 0, judge=False)
            return []

    def _challenge_fit_train_batch(self, rows: List[Dict[str, Any]],
                                   genid: Any) -> List[Dict[str, Any]]:
        """Keep only the challenges that can actually REPLACE a rotating slot.

        A challenge's train instance enters the generation through the anchor
        list (``task_broker`` appends ``challenge_episodes[<genid>]`` to
        ``anchor_ids``) and ``plan_episodes`` fills slots from anchors FIRST,
        truncated at ``num_samples``. That is exactly "the challenge replaces a
        rotating slot of its own family" -- and it is also why a challenge can
        only be scheduled while that family still has a rotating slot left.

        Measured 2026-11-25 (`scripts/local/probe_train_channel.py`): with
        ``num_samples=2`` a family has ONE rotating slot, so TWO challenges in
        that family silently lost the second one -- ``plan_episodes`` truncated
        it away, ``_challenge_consume`` then logged ``challenge_train_not_scheduled``
        and the author's ``max_k`` slot sat unusable until a release. Silent
        truncation is the defect; the fix is to schedule only what fits and SAY
        which ones were deferred, so a spent slot is always explainable.
        """
        n = int(getattr(self.task_runner, "num_samples", 0) or 0)
        if n <= 0:
            # No batch size in scope (offline / loop-only construction): there is
            # no capacity to claim, and the startup budget check already recorded
            # that fact. Never invent a seat count.
            return rows
        try:
            cfg = self._challenge_domain_cfg()
        except Exception:  # noqa: BLE001 -- an unreadable domain keeps the old path
            return rows
        seats = max(0, n - self._challenge_anchor_k(cfg, n))
        tasks = {str(t) for t in ((cfg or {}).get("episode_tasks") or [])}
        used: Dict[str, int] = {}
        kept: List[Dict[str, Any]] = []
        for row in rows:
            family = str(row.get("family") or "")
            reason = None
            if tasks and family not in tasks:
                reason = "family_not_in_episode_plan"
            elif used.get(family, 0) >= seats:
                reason = "no_rotating_slot_left"
            if reason is not None:
                self.log_event({"type": "challenge_train_deferred",
                                "genid": str(genid),
                                "challenge_id": str(row.get("challenge_id") or ""),
                                "family": family, "reason": reason,
                                "seats_per_family": seats})
                continue
            used[family] = used.get(family, 0) + 1
            kept.append(row)
        return kept

    def _challenge_available(self, parent: Any, genid: Any) -> List[Dict[str, Any]]:
        """Challenges the parent produced and this child must answer.

        Reserves them for ``genid`` (one child only) and registers the TRAIN
        instance into the run seed file so the broker appends it to this
        generation's episode plan. Returns the id-free projection the planner
        sees: no instance, no seed, no level.
        """
        if not self.challenge_enabled or not self._challenge_cfg_state.get("authorable"):
            return []
        try:
            ledger = self._challenge_data()
            rows = _challenge_ledger_mod.available_for_parent(
                ledger, parent_node=getattr(parent, "genid", parent),
                # A RESUMED generation must get its own reservation back: a run
                # killed between reserve and consume would otherwise strand the
                # challenge in `reserved` forever (see available_for_parent).
                child_node=genid)
            rows = [row for row in rows if all(
                ((row.get("instances") or {}).get(side) or {}).get("episode_id")
                for side in ("train", "eval"))]
            if not rows:
                return []
            rows = self._challenge_fit_train_batch(rows, genid)
            if not rows:
                return []
            rows = _challenge_ledger_mod.reserve_for_child(
                ledger, parent_node=getattr(parent, "genid", parent), child_node=genid,
                challenge_ids=[row["challenge_id"] for row in rows])
            self._challenge_save()
        except Exception as e:  # noqa: BLE001 -- never block a plan on the ledger
            self.log_event({"type": "challenge_available_failed", "genid": str(genid),
                            "error": f"{type(e).__name__}: {e}"[:400]})
            return []
        train_ids = []
        out: List[Dict[str, Any]] = []
        for row in rows:
            inst = (row.get("instances") or {}).get("train") or {}
            if inst.get("episode_id"):
                train_ids.append(str(inst["episode_id"]))
            out.append({
                "challenge_id": str(row.get("challenge_id") or ""),
                "defect_class": str(row.get("defect_class") or ""),
                "family": str(row.get("family") or ""),
                "repair_criterion": str(row.get("repair_criterion") or ""),
                "evidence_ref": str(row.get("evidence_ref") or ""),
            })
        if train_ids:
            try:
                tx.register_challenge_episodes(self.output_dir, genid, train_ids)
                self.log_event({"type": "challenge_episodes_registered",
                                "genid": str(genid), "count": len(train_ids),
                                "challenge_ids": [r["challenge_id"] for r in out]})
            except Exception as e:  # noqa: BLE001 -- refused registration = no question
                self._challenge_release(genid)
                self.log_event({"type": "challenge_episodes_unregistered",
                                "genid": str(genid), "error_type": type(e).__name__})
                return []
        return out

    def _challenge_release(self, genid: Any) -> None:
        """Free challenges reserved for a generation that died before planning.

        A reservation means "this generation is going to be asked", not "asked"
        (D4: only CONSUME closes a challenge). Measured 2026-11-19: gen 1 died in
        its planner session on an upstream proxy error, and without this the
        challenge stayed reserved to a node that never existed -- unusable by any
        other child and its ``max_k`` slot spent for nothing. The next child now
        reserves and consumes the SAME materialized question.
        """
        if not self.challenge_enabled or not self._challenge_cfg_state.get("authorable"):
            return
        try:
            n = _challenge_ledger_mod.release_for_child(
                self._challenge_data(), child_node=genid)
            if n:
                self._challenge_save()
                self.log_event({"type": "challenge_released", "genid": str(genid),
                                "count": n})
        except Exception as e:  # noqa: BLE001 -- never block the invalid path
            self.log_event({"type": "challenge_release_failed", "genid": str(genid),
                            "error": f"{type(e).__name__}: {e}"[:300]})

    def _challenge_consume(self, parent: Any, child: Node,
                           challenges: List[Dict[str, Any]]) -> List[str]:
        """Consume once the frozen train episode appears in the actual harness plan."""
        if not challenges or not self._authored_challenges_enabled():
            return []
        ledger = self._challenge_data()
        try:
            with open(os.path.join(paths.runs_dir(self.output_dir, child.genid),
                                   "episode_plan.json"), encoding="utf-8") as stream:
                plan = json.load(stream)
            planned = [str(item["id"]) for item in plan["episodes"]
                       if isinstance(item, dict) and item.get("id")]
        except (OSError, ValueError, TypeError, KeyError):
            planned = []
        ids = []
        for item in challenges:
            cid = item["challenge_id"]
            row = ledger["challenges"][cid]
            eid = row["instances"]["train"]["episode_id"]
            if planned.count(str(eid)) == 1:
                ids.append(cid)
            else:
                self.log_event({"type": "challenge_train_not_scheduled",
                                "genid": str(child.genid), "challenge_id": cid})
        if ids:
            _challenge_ledger_mod.consume_for_child(
                ledger, parent_node=parent.genid, child_node=child.genid,
                planner_version=self._design_hash("planner") or "unknown",
                challenge_ids=ids)
            self._challenge_save()
            self.log_event({"type": "challenge_consumed", "genid": str(child.genid),
                            "challenge_ids": ids})
        self._challenge_release(child.genid)
        return ids

    def _audit_authored_challenge_change(self, challenges, plan_result):
        """Check submitted edits before running them; return only a public reason."""
        if not challenges:
            return None
        records = self._challenge_data()["challenges"]
        ids = []
        for item in challenges:
            row = records[item["challenge_id"]]
            ids.append(row.get("qid") or "")
            ids.extend(row["instances"][side]["episode_id"] for side in ("train", "eval"))
        audit = _challenge_ledger_mod.audit_hardcoding(
            ids, patch=plan_result.get("patch"), config=plan_result.get("config"))
        return audit.get("reason") if audit.get("hard_gate") else None

    def _challenge_settle(self, parent: Any, child: Node, outer: int) -> None:
        """Adjudicate the challenges this generation was asked to answer.

        The parent side comes from the OLD episode the parent actually played
        (``qid``), the child side from the fresh ``instances.train`` episode --
        no extra episode is ever run for this (decision D2 scheme b).
        """
        if not self.challenge_enabled or not self._challenge_cfg_state.get("authorable"):
            return
        adjudicate = _challenge_adjudication.adjudicator_for(self.challenge_domain)
        if adjudicate is None:
            return
        ledger = self._challenge_data()
        rows = self._consumed_episode_challenges(parent, child)
        if not rows:
            return
        parent_rows = _challenge_episode_rows(self._challenge_report(parent.genid))
        child_rows = _challenge_episode_rows(self._challenge_report(child.genid))
        lines = self._challenge_lines()
        checker_path = inspect.getsourcefile(adjudicate)
        with open(checker_path, "rb") as stream:
            checker_sha = hashlib.sha256(stream.read()).hexdigest()
        for row in rows:
            if row.get("adjudication") is not None:
                continue  # A resumed generation cannot rewrite settled truth.
            cid = row["challenge_id"]
            pair = row.get("instances") or {}
            source, train = pair.get("source") or {}, pair.get("train") or {}
            source_id, train_id = row.get("qid"), train.get("episode_id")
            parent_row, child_row = parent_rows.get(source_id), child_rows.get(train_id)
            parent_ev, child_ev = _challenge_evidence(parent_row), _challenge_evidence(child_row)
            band = pair.get("band") or {}
            comparable = (
                source.get("episode_id") == source_id
                and all(instance.get("family") == row.get("family")
                        and instance.get("solved") is True
                        and bool(instance.get("grid_sha1"))
                        and type(instance.get("num_dists")) is int
                        and type(instance.get("optimal_steps")) is int
                        and type(band.get("low")) is int and type(band.get("high")) is int
                        and band["low"] <= instance["optimal_steps"] <= band["high"]
                        for instance in (source, train))
                and source.get("num_dists") == train.get("num_dists")
                and source_id != train_id
                and source.get("grid_sha1") != train.get("grid_sha1"))
            reason = None
            if not comparable:
                reason = "source_and_train_difficulty_unverified"
            elif (not parent_ev or not child_ev
                  or parent_row.get("task") != row.get("family")
                  or child_row.get("task") != row.get("family")):
                reason = "missing_or_unusable_episode_evidence"
            try:
                if reason is None:
                    result = _challenge_adjudication.validate_result(adjudicate(
                        {**row, "defect_lines": lines, "parent_row": parent_row,
                         "child_row": child_row,
                         "progression_tol": self.challenge_progression_tol},
                        parent_ev, child_ev))
            except Exception:  # one malformed result must not leave the batch unsettled
                reason = "mechanical_adjudication_failed"
            if reason is not None:
                result = {"state": _challenge_adjudication.UNDECIDABLE, "reason": reason}
            result.update({
                "adjudicator": "balrog_mechanical_v1",
                "checker_sha256": checker_sha,
                "evidence": {
                    "parent_genid": str(parent.genid), "child_genid": str(child.genid),
                    "parent_episode_id": source_id, "child_episode_id": train_id,
                    "defect_lines": lines, "progression_tol": self.challenge_progression_tol,
                    "source_train_comparable": comparable,
                    "parent_row_sha256": hashlib.sha256(json.dumps(
                        parent_row, sort_keys=True).encode()).hexdigest(),
                    "child_row_sha256": hashlib.sha256(json.dumps(
                        child_row, sort_keys=True).encode()).hexdigest(),
                },
            })
            _challenge_ledger_mod.settle(ledger, challenge_id=cid, adjudication=result)
            self.log_event({"type": "challenge_settled", "genid": str(child.genid),
                            "outer": outer, "challenge_id": cid, "state": result["state"],
                            "reason": result["reason"]})
        self._challenge_save()

    def _consumed_episode_challenges(self, parent: Node, candidate: Node) -> List[Dict[str, Any]]:
        return [row for row in (self._challenge_data().get("challenges") or {}).values()
                if isinstance(row, dict) and row.get("status") == "consumed"
                and str(row.get("producer_node")) == str(parent.genid)
                and str(row.get("consumed_child_node")) == str(candidate.genid)]

    def _episode_validation_run(self, node: Node, outer: int, scope: str,
                                **runner_kwargs) -> Optional[Node]:
        """Run a persisted task snapshot in a private evaluation scope."""
        from gan.framework import code_repo
        meta = node.meta or {}
        base = meta.get("task_code_commit") or meta.get("code_commit")
        root = self._task_root()
        config = meta.get("config_dict")
        if str(node.genid) == "initial":
            manifest = code_repo.read_manifest(self.output_dir)
            base = base or ((manifest.get("task") or {}).get("commit")
                            if manifest.get("layout") == "split" else manifest.get("commit"))
            config = self._parent_config(node)
        if not base or not root or not isinstance(config, dict):
            self.log_event({"type": "challenge_eval_snapshot_missing", "outer": outer,
                            "scope": scope, "genid": str(node.genid)})
            return None
        main_head = code_repo.current_commit(root)
        try:
            evaluated = self.eval_runner(
                plan=self._empty_plan_result(config),
                parent=node, genid=scope, base=base, **runner_kwargs)
            if evaluated is not None and evaluated.meta.get("run_dir"):
                try:
                    trajectory.collect(evaluated.meta["run_dir"], f"gan_{scope}",
                                       self.output_dir, f"{outer}_eval", scope)
                except Exception as exc:
                    self.log_event({"type": "challenge_eval_trajectory_failed", "scope": scope,
                                    "error_type": type(exc).__name__})
            return evaluated
        finally:
            code_repo.checkout(root, main_head)
            self._rebuild_composed_view()
            if not self.keep_workdirs:
                prune.safe_rmtree(paths.work_dir(self.output_dir, scope),
                                  label=f"challenge evaluation cleanup ({scope})",
                                  event_path=paths.events_path(self.output_dir))

    def _challenge_val_round(self, outer: int, candidate: Optional[Node] = None) -> None:
        """Check the selected candidate on its own hidden siblings, separately from core val."""
        # Clear even on skipped/failed rounds: last outer's observations must
        # never be attributed to the current self-improvement sessions.
        self._challenge_val_last = {}
        if not self._authored_challenges_enabled() or candidate is None:
            return
        from gan.framework.supernode import load_supernode, update_supernode
        if self.eval_runner is None or self.eval_runner is self.task_runner:
            return
        parent = self.task_tree.get(candidate.parent_genid)
        if parent is None:
            return
        rows = self._consumed_episode_challenges(parent, candidate)
        if not rows:
            self.log_event({"type": "challenge_val_skipped", "outer": outer,
                            "reason": "candidate_has_no_consumed_challenge",
                            "candidate_genid": str(candidate.genid)})
            return

        hidden = {row["challenge_id"]: (row.get("instances") or {}).get("eval") or {}
                  for row in rows}
        ids = [item["episode_id"] for item in hidden.values() if item.get("episode_id")]
        scope = _challenge_val_scope(outer)
        evaluated = None
        if ids:
            try:
                pinned = tx.register_challenge_val_episodes(
                    self.output_dir, scope, ids, per_task=1,
                    fallback_ids=self.eval_runner.fixed_episode_ids)
                from utils.episode_seed import anchor_seeds_by_task
                per_task = max(map(len, anchor_seeds_by_task(pinned).values()))
                evaluated = self._episode_validation_run(
                    candidate, outer, scope,
                    fixed_episode_override={"episode_ids": pinned, "per_task": per_task})
            except Exception as exc:
                self.log_event({"type": "challenge_val_round_failed", "outer": outer,
                                "scope": scope, "error_type": type(exc).__name__})
        episodes = _challenge_episode_rows(self._challenge_report(scope)) if evaluated else {}
        lines = self._challenge_lines()
        column = {}
        for row in rows:
            cid = row["challenge_id"]
            ep = episodes.get(hidden[cid].get("episode_id"))
            present = (_balrog_primitive(self.challenge_domain, row["defect_class"], ep, lines)
                       if ep is not None and ep.get("task") == row.get("family") else None)
            column[cid] = self._challenge_val_entry(row, ep, present)
            column[cid]["candidate_genid"] = str(candidate.genid)
            column[cid]["parent_genid"] = str(parent.genid)
        self._challenge_val_last = dict(column)
        self.log_event({"type": "challenge_val_ready", "outer": outer, "scope": scope,
                        "candidate_genid": str(candidate.genid), "challenges": len(column),
                        "generalized": sum(v["generalized"] is True for v in column.values()),
                        "generalized_blocked": sum(
                            1 for v in column.values()
                            if v.get("generalized_reason") == "train_not_supported"),
                        "undecidable": sum(v["generalized"] is None for v in column.values()),
                        "eval_defect_absent": sum(
                            1 for v in column.values()
                            if v.get("eval_defect_absent") is True)})
        sn = load_supernode(self.output_dir, outer)
        if sn:
            sn.setdefault("benchmark", {})["challenge_val"] = column
            update_supernode(self.output_dir, outer, sn, writer=self.ledger_writer)

    def _attach_challenge_val_feedback(self, outer: int, recent_eval: Dict[str, Any],
                                       recent_plan: Dict[str, Any]) -> None:
        """Route aggregate cval observations into BOTH self-improve prompts.

        Never fatal: this runs in the outer flow AFTER the supernode has been
        written, so a failure here would void a round whose decision artifacts
        are already durable -- the one thing a reporting path must not do
        (AGENTS.md: "a clean-up path must never be able to fail a round").
        """
        if not self.cfg.get("challenge.val_feedback", True):
            return
        try:
            from gan.framework.challenge_feedback import summarize
            feedback = summarize(self._challenge_val_last)
        except Exception as e:  # noqa: BLE001 -- feedback is advisory, never a gate
            self.log_event({"type": "challenge_val_feedback_failed", "outer": outer,
                            "error": f"{type(e).__name__}: {e}"[:300]})
            return
        if feedback:
            recent_eval["challenge_val_feedback"] = deepcopy(feedback)
            recent_plan["challenge_val_feedback"] = deepcopy(feedback)
            self.log_event({"type": "challenge_val_feedback_ready", "outer": outer,
                            "n_challenges": feedback["n_challenges"],
                            "recipients": ["planner", "evaluator"]})

    def _challenge_val_entry(self, row: Dict[str, Any], ep: Optional[Dict[str, Any]],
                             present: Optional[bool]) -> Dict[str, Any]:
        """One cval column entry — pure, so the gating below is testable.

        GENERALIZATION IS CONDITIONAL ON THE TRAIN VERDICT (2026-11-24). It used
        to be `not present` on the eval instance ALONE, which reported
        "generalized" while the train side was UNDECIDABLE -- measured on
        a0_o3i3n2 outer 2: the parent row and the train instance were BOTH
        `aborted`, so nothing was ever adjudicated, yet the sibling instance
        merely stopped CYCLING (putnext's dominant failure is step-exhaustion,
        84%) and the column read `generalized: 1`. "The defect predicate is
        False" is not "the defect is fixed": with no supported train verdict
        there is nothing to generalize FROM.

        Three outcomes; the raw eval-side fact is always kept beside them
        (`eval_defect_absent`), so "not claimable" never hides what the sibling
        actually looked like.
        """
        adjudication = row.get("adjudication")
        train_state = (adjudication.get("state")
                       if isinstance(adjudication, dict) else None)
        if train_state != _challenge_adjudication.VERIFIED_REPAIR:
            generalized, why = None, "train_not_supported"
        elif present is None:
            generalized, why = None, "eval_undecidable"
        else:
            generalized, why = (not present), ""
        return {
            "defect_class": row.get("defect_class"),
            "family": row.get("family"),
            "defect_present": present,
            "progression": (ep or {}).get("progression"),
            "aborted": bool((ep or {}).get("aborted")),
            "train_state": train_state,
            "generalized": generalized,
            "generalized_reason": why,
            "eval_defect_absent": (None if present is None else not present),
        }

    def _challenge_stats(self) -> Dict[str, Any]:
        """Cumulative challenge metrics -- OBSERVABILITY + the ONE wired term.

        Docs/21 §16 (2026-11-21). Before this, NOTHING called this method: the
        three terms were computed nowhere, written nowhere, and the evaluator's
        prompt still promised consequences for them. Now the supernode carries the
        numbers, and exactly ONE of them moves fitness -- ``claim_accuracy``,
        blended into ``verdict_stability`` by
        ``challenge_metrics.blend_verdict_stability``.

        Deliberately NOT wired (see that module's docstring): ``actionability``
        (its denominator is the planner's response) and ``challenge_calibration``
        (``F_e`` already pays for ``calibration_error`` at weight 0.6).

        Authoring COMPLIANCE rides here too, as a rule rather than a score: a
        generation whose published citable table was non-empty but which got no
        admitted challenge is recorded as ``challenge_authoring_missed``.
        """
        if not self.challenge_enabled or not self._challenge_cfg_state.get("authorable"):
            return {}
        try:
            ledger = self._challenge_data()
            rows = [r for r in (ledger.get("challenges") or {}).values()
                    if isinstance(r, dict)]
            metrics = _challenge_metrics.compute(rows)
            gate = _challenge_metrics.activation_status(metrics, **self.challenge_metrics_cfg)
            metrics["gate"] = gate
            metrics["authoring"] = dict(ledger.get("authoring") or {})
            # Kept for the audit trail only: this is the IMO three-term
            # combination and NOTHING consumes its score (docs/21 §16).
            metrics["fitness_legacy"] = _challenge_metrics.fitness_terms(
                metrics, active=gate["active"], weights=self.challenge_weights)
            return metrics
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"[:300]}

    def _read_per_question(self, genid: Any) -> Dict[str, float]:
        """Read per-question points, with a 0/1 fallback for old reports."""
        try:
            p = os.path.join(paths.runs_dir(self.output_dir, genid), "report.json")
            if not os.path.isfile(p):
                return {}
            with open(p, "r", encoding="utf-8") as f:
                rep = json.load(f)
            out: Dict[str, float] = {}
            for qid, points in (rep.get("question_points") or {}).items():
                try:
                    out[str(qid)] = float(points)
                except (TypeError, ValueError):
                    out[str(qid)] = 0.0
            for qid in rep.get("question_ids_passed") or []:
                out.setdefault(str(qid), 1.0)
            for qid in rep.get("question_ids_failed") or []:
                out.setdefault(str(qid), 0.0)
            return out
        except Exception:  # noqa: BLE001 -- advisory
            return {}

    def _read_mae(self, genid: Any) -> Optional[float]:
        """Normalized MAE from report.json (imo_grading etc.); None elsewhere."""
        try:
            p = os.path.join(paths.runs_dir(self.output_dir, genid), "report.json")
            if not os.path.isfile(p):
                return None
            with open(p, "r", encoding="utf-8") as f:
                rep = json.load(f)
            mae = rep.get("normalized_mean_absolute_error")
            return float(mae) if mae is not None else None
        except Exception:  # noqa: BLE001 -- advisory
            return None

    def _design_snapshot(self, role: str) -> Optional[Dict[str, Any]]:
        """The role's effective design config at this moment (docs/14 §3.1)."""
        try:
            from gan.design.store import DesignStore
            return DesignStore(paths.design_root(self.output_dir)).load(role)
        except Exception:  # noqa: BLE001 -- advisory
            return None

    def _read_eval_record(self, genid: Any) -> Dict[str, Any]:
        """The round's ``eval.json`` (evaluator-side facts), or ``{}``."""
        try:
            p = os.path.join(paths.runs_dir(self.output_dir, genid), "eval.json")
            if not os.path.isfile(p):
                return {}
            with open(p, "r", encoding="utf-8") as f:
                rec = json.load(f)
            return rec if isinstance(rec, dict) else {}
        except Exception:  # noqa: BLE001 -- advisory
            return {}

    def _read_fix_verdicts(self, genid: Any) -> List[Dict[str, Any]]:
        """fix_verdicts from eval.json (the evaluator's judge_fix outcomes)."""
        rec = self._read_eval_record(genid)
        return [v for v in rec.get("fix_verdicts") or [] if isinstance(v, dict)]

    def _read_eval_issues(self, genid: Any) -> List[Dict[str, Any]]:
        """The round's FULL issue list from eval.json (retracted items included).

        ``meta["feedback"]["issues"]`` is the DELIVERED list and is filtered, so
        it can never be the denominator of a reporting-hygiene statistic -- a
        self-retraction would silently shrink both the numerator and the divisor.
        """
        rec = self._read_eval_record(genid)
        return [it for it in rec.get("issues") or [] if isinstance(it, dict)]

    def _authored_challenges_enabled(self) -> bool:
        return bool(getattr(self, "challenge_enabled", False)
                    and getattr(self, "_challenge_cfg_state", {}).get("authorable"))

    def _proof_challenges_enabled(self) -> bool:
        """Select the existing qid replay path, separate from authored episodes."""
        domains = getattr(self, "domains", ["imo_proof"])
        return bool(domains and domains[0] == "imo_proof")

    def _available_parent_challenges(self, parent: Any) -> List[Dict[str, Any]]:
        """Project unconsumed IMO challenges for the next planner session."""
        if not getattr(self, "challenge_enabled", False) or not self._proof_challenges_enabled() or parent is None:
            return []
        from gan.framework import challenge_ledger
        rows = challenge_ledger.available_for_parent(
            challenge_ledger.load(self.output_dir), parent_node=parent.genid)
        fields = ("challenge_id", "qid", "defect_type", "claim",
                  "evidence_ref", "repair_criterion")
        return [{key: row.get(key) for key in fields} for row in rows]

    def _public_challenge_results(self, genids: Iterable[Any]) -> List[Dict[str, Any]]:
        """Sanitized settled results; never projects private grader evidence."""
        if not getattr(self, "challenge_enabled", False):
            return []
        from gan.framework import challenge_ledger
        wanted = {str(genid) for genid in genids}
        authored = self._authored_challenges_enabled()
        fields = (("challenge_id", "defect_class", "family") if authored else
                  ("challenge_id", "qid", "defect_type", "claim", "defect_class", "family"))
        results = []
        for row in (challenge_ledger.load(
                self.output_dir, getattr(self, "challenge_domain", "imo_proof"))
                    .get("challenges", {}).values()):
            if (not isinstance(row, dict)
                    or str(row.get("consumed_child_node")) not in wanted):
                continue
            adjudication = row.get("adjudication")
            if not isinstance(adjudication, dict):
                continue
            results.append({
                **{key: row.get(key) for key in fields},
                "state": adjudication.get("state"),
                "reason": (None if authored and adjudication.get("adjudicator") != "balrog_mechanical_v1"
                           else adjudication.get("reason")),
                "actionable": adjudication.get("actionable"),
            })
        return results

    def _consume_parent_challenges(self, parent: Any, child: Any) -> List[str]:
        """Bind and consume a parent's challenges on a successful direct child.

        TWO modes, two EVIDENCE rules -- and the gate used to admit only one:

          * ``imo_proof`` (``_proof_challenges_enabled``) replays a *qid*, so the
            child's materialized ``sample_challenge_ids`` is the proof that it
            really answered the parent's challenge;
          * every AUTHORED-challenge domain (balrog: an *episode*), where there is
            no qid channel at all: ``TaskRunner`` leaves ``sample_info`` EMPTY on
            the train path (only the pinned-eval and polyglot/imo branches fill
            it), so ``sample_challenge_ids`` is always ``[]`` and the qid rule
            would refuse every correct round. The evidence there is the frozen
            ``runs/<genid>/episode_plan.json``, which is exactly what
            ``_challenge_consume`` already checks.

        Why this matters (measured 2026-11-27, run ``challenge_verify_1126b``):
        the gate was ``_proof_challenges_enabled()`` ONLY, i.e. this whole method
        was UNREACHABLE on balrog. A challenge locked off gen 0's evaluation was
        registered into gen 1's plan and genuinely PLAYED
        (``open#1278750149``, progression 0.0), then left ``reserved`` forever ->
        ``challenge_val_skipped: candidate_has_no_consumed_challenge`` -> the cval
        round, the adjudication and the whole authored-challenge line went inert.
        The failure is SILENT for the same reason: nothing logged a refusal.
        """
        if not getattr(self, "challenge_enabled", False) or parent is None:
            return []
        from gan.framework import challenge_ledger
        if self._authored_challenges_enabled() and not self._proof_challenges_enabled():
            # Episode domains: reuse the ONE membership rule (episode_plan.json)
            # instead of inventing a second one, and let it fail soft -- a round
            # whose plan cannot be read RELEASES the reservation rather than
            # voiding the generation.
            data = self._challenge_data()
            rows = challenge_ledger.available_for_parent(
                data, parent_node=parent.genid,
                # A generation must get its OWN reservation back: the row is
                # already ``reserved`` for this child (reserved at the parent's
                # lock time, before the child even planned).
                child_node=child.genid)
            rows = [row for row in rows if all(
                ((row.get("instances") or {}).get(side) or {}).get("episode_id")
                for side in ("train", "eval"))]
            if not rows:
                return []
            return self._challenge_consume(parent, child, rows)
        if not self._proof_challenges_enabled():
            return []
        data = challenge_ledger.load(self.output_dir)
        producer_rows = challenge_ledger.available_for_parent(
            data, parent_node=parent.genid, child_node=child.genid)
        if not producer_rows:
            return []
        expected_qids = {str(row.get("qid")) for row in producer_rows}
        actual_qids = {str(qid) for qid in (child.meta.get("sample_challenge_ids") or [])}
        missing_qids = sorted(expected_qids - actual_qids)
        if missing_qids:
            raise challenge_ledger.ChallengeError(
                "child train sample omitted parent challenge qid(s): "
                + ", ".join(missing_qids))
        rows = challenge_ledger.reserve_for_child(
            data, parent_node=parent.genid, child_node=child.genid,
            challenge_ids=[row.get("challenge_id") for row in producer_rows])
        if not rows:
            return []
        challenge_ledger.save(self.output_dir, data, self.ledger_writer)
        rows = challenge_ledger.consume_for_child(
            data, parent_node=parent.genid, child_node=child.genid,
            planner_version=self._frozen_role_version("planner"),
            challenge_ids=[row.get("challenge_id") for row in producer_rows])
        challenge_ledger.save(self.output_dir, data, self.ledger_writer)
        return [str(row.get("challenge_id")) for row in rows]

    def _lock_node_challenges(self, child: Any, ctx: Any, outer: int) -> List[str]:
        """Lock evaluator proposals after the blind/reveal session completes."""
        if not getattr(self, "challenge_enabled", False) or not self._proof_challenges_enabled():
            return []
        from gan.framework import challenge_ledger
        data = challenge_ledger.load(self.output_dir)
        ids = challenge_ledger.lock(
            data,
            outer=outer,
            parent_node=child.genid,
            evaluator_version=self._frozen_role_version("evaluator"),
            challenges=list(getattr(ctx, "challenges", []) or []),
            allowed_qids=list(child.meta.get("sampled_ids") or []),
            max_k=self.challenge_max_k,
        )
        challenge_ledger.save(self.output_dir, data, self.ledger_writer)
        return [str(value) for value in ids]

    def _proof_challenge_evidence(self, node: Any, qid: Any) -> Dict[str, Any]:
        archived_report = os.path.join(
            paths.runs_dir(self.output_dir, node.genid), "report.json")
        report_path = (archived_report if os.path.isfile(archived_report)
                       else node.meta.get("report_path"))
        points = self._read_per_question(node.genid).get(str(qid))
        qid_evaluated = points is not None
        return {
            "qid": str(qid),
            "points": points,
            # Coverage/status are normally generation-wide.  Challenge
            # adjudication must use the challenged qid's own evidence so an
            # unrelated missing proof cannot make this edge undecidable.
            "qid_coverage": 1.0 if qid_evaluated else 0.0,
            "qid_score_status": "ok" if qid_evaluated else "missing",
            "coverage": node.value.coverage,
            "score_status": node.value.score_status,
            "imputed": bool(node.meta.get("imputed")),
            "report_path": report_path,
        }

    def _record_challenge_response_audit(
            self, child: Any, parent: Any, challenges: List[Dict[str, Any]],
            plan_result: Dict[str, Any], parent_cfg: Dict[str, Any]) -> None:
        """Record planner stance separately from independently judged repair."""
        expected = [str(row.get("challenge_id")) for row in challenges]
        by_id: Dict[str, Dict[str, Any]] = {}
        for row in plan_result.get("challenge_responses") or []:
            if isinstance(row, dict):
                cid = str(row.get("challenge_id") or "")
                if cid and cid not in by_id:
                    by_id[cid] = row
        child_cfg = plan_result.get("config")
        try:
            config_changed = json.dumps(
                child_cfg if isinstance(child_cfg, dict) else {},
                ensure_ascii=False, sort_keys=True, default=str) != json.dumps(
                parent_cfg if isinstance(parent_cfg, dict) else {},
                ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            config_changed = child_cfg != parent_cfg
        observed_action = bool(child.meta.get("patch_applied")) or config_changed
        acted_kinds = {"acted", "acted_differently"}
        rows: List[Dict[str, Any]] = []
        claimed_acted = observed = consistent = received = 0
        for cid in expected:
            response = by_id.get(cid)
            kind = str(response.get("response_kind")) if response else None
            has_response = kind is not None
            claimed = kind in acted_kinds
            matches = (claimed == observed_action) if has_response else False
            claimed_acted += int(claimed)
            observed += int(observed_action)
            consistent += int(matches)
            received += int(has_response)
            rows.append({
                "challenge_id": cid,
                "claimed_response_kind": kind,
                "response_received": has_response,
                "observed_action": observed_action,
                "response_consistent": matches,
            })
        total = len(expected)
        audit = {
            "challenge_count": total,
            "response_received_count": received,
            "claimed_acted_rate": (claimed_acted / total) if total else None,
            "observed_action_rate": (observed / total) if total else None,
            "response_consistency_rate": (consistent / total) if total else None,
            "response_retry_attempted": bool(plan_result.get("challenge_response_retry")),
            "challenge_response_deficit": (
                received < total if self._authored_challenges_enabled()
                else bool(total >= 5 and observed_action is False)),
            "rows": rows,
        }
        child.meta["challenge_response_audit"] = audit
        self.log_event({"type": "challenge_response_audit", "genid": str(child.genid),
                        **{key: value for key, value in audit.items() if key != "rows"}})

    def _settle_parent_challenges(self, parent: Any, child: Any) -> List[Dict[str, Any]]:
        """Persist conservative parent/child challenge adjudications."""
        if not getattr(self, "challenge_enabled", False) or not self._proof_challenges_enabled() or parent is None:
            return []
        from gan.framework import challenge_adjudication, challenge_ledger
        data = challenge_ledger.load(self.output_dir)
        rows = [row for row in data.get("challenges", {}).values()
                if isinstance(row, dict)
                and str(row.get("consumed_child_node")) == str(child.genid)]
        verdicts: Dict[str, Dict[str, Any]] = {}
        is_imo_proof = bool(self.domains) and self.domains[0] == "imo_proof"
        if rows and is_imo_proof:
            try:
                verdicts = self.task_runner.adjudicate_proof_challenges(
                    parent, child, rows, outer=int((child.meta or {}).get("outer_id")))
            except Exception as exc:  # noqa: BLE001 -- becomes UNDECIDABLE
                soft_fail(
                    f"fixed challenge adjudicator failed for child {child.genid}: {exc}",
                    event_path=paths.events_path(self.output_dir),
                    event_type="challenge_adjudicator_failed",
                    genid=str(child.genid),
                )
        settled: List[Dict[str, Any]] = []
        for row in rows:
            qid = str(row.get("qid"))
            parent_evidence = self._proof_challenge_evidence(parent, qid)
            child_evidence = self._proof_challenge_evidence(child, qid)
            verdict = verdicts.get(str(row.get("challenge_id")))
            if verdict is not None:
                parent_evidence["challenge_verdict"] = verdict
                child_evidence["challenge_verdict"] = verdict
            if is_imo_proof:
                from domains.imo import challenge_adjudication as domain_adjudication
                result = domain_adjudication.adjudicate(
                    row, parent_evidence, child_evidence)
            else:
                result = challenge_adjudication.adjudicate(
                    row, parent_evidence, child_evidence,
                    evidence_ref=(f"runs/{parent.genid}/report.json -> "
                                  f"runs/{child.genid}/report.json"),
                )
            challenge_ledger.settle(
                data, challenge_id=row.get("challenge_id"), adjudication=result)
            settled.append({
                "challenge_id": str(row.get("challenge_id")),
                "qid": qid,
                "state": result["state"],
                "reason": result["reason"],
                "modification_scope": result.get("modification_scope"),
            })
        if rows:
            challenge_ledger.save(self.output_dir, data, self.ledger_writer)
        return settled

    def _challenge_metrics_for_outer(self, outer: int,
                                     outer_genids: List[Any]) -> Dict[str, Any]:
        """Compute pilot challenge metrics for challenges consumed this outer."""
        if not self.challenge_enabled or not self._proof_challenges_enabled():
            return {}
        from gan.framework import challenge_adjudication, challenge_ledger, challenge_metrics
        data = challenge_ledger.load(self.output_dir)
        genids = {str(g) for g in outer_genids}
        rows: List[Dict[str, Any]] = []
        gains: Dict[str, float] = {}
        for row in (data.get("challenges", {}).values() or []):
            if not isinstance(row, dict) or row.get("status") != challenge_ledger.STATUS_CONSUMED:
                continue
            child_id = str(row.get("consumed_child_node") or "")
            child = self.task_tree.get(child_id)
            child_outer = str((child.meta or {}).get("outer_id")) if child else ""
            if child_id not in genids and child_outer != str(outer):
                continue
            rows.append(row)
            result = row.get("adjudication") or {}
            if result.get("state") in {
                    challenge_adjudication.VERIFIED_REPAIR,
                    challenge_adjudication.VERIFIED_UNRESOLVED}:
                parent = self.task_tree.get(str(row.get("producer_node")))
                if parent is not None and child is not None:
                    parent_points = self._read_per_question(parent.genid).get(str(row.get("qid")))
                    child_points = self._read_per_question(child.genid).get(str(row.get("qid")))
                    if parent_points is not None and child_points is not None:
                        gains[str(row.get("challenge_id"))] = (
                            float(child_points) - float(parent_points)) / 7.0
        return challenge_metrics.compute(rows, gains)

    def _record_supernode(self, outer: int, outer_genids: List[Any]) -> None:
        """Aggregate + persist the per-outer supernode (advisory sink)."""
        try:
            from gan.framework import code_repo
            from gan.framework.supernode import record_supernode
            task_commit = None
            roles_head = None
            if self.code_root:
                task_commit = code_repo.current_commit(self._task_root())
                if self.roots.layout == "split":
                    roles_head = code_repo.current_commit(self._roles_root())

            # Pin the task artifact that belongs with this supernode. Planner
            # and evaluator designs were already frozen at outer entry; task
            # designs live on the task-tree nodes, so keep the last node whose
            # committed task code matches the outer's task-repo HEAD.
            task_node = None
            for _genid in reversed(outer_genids):
                _node = self.task_tree.get(_genid)
                if _node is None:
                    continue
                _meta = _node.meta or {}
                if (task_commit is not None
                        and str(_meta.get("task_code_commit") or "") == str(task_commit)):
                    task_node = _node
                    break
            task_genid = str(task_node.genid) if task_node is not None else None
            task_design = ((task_node.meta or {}).get("config_dict")
                           if task_node is not None else None)
            if not isinstance(task_design, dict):
                task_design = None
            task_design_hash = None
            if task_design is not None:
                task_design_hash = hashlib.sha256(json.dumps(
                    task_design, sort_keys=True, ensure_ascii=False,
                    default=str).encode("utf-8")).hexdigest()

            scores: List[float] = []
            per_question: Dict[str, List[float]] = {}
            evaluated_coverage = None
            sample_completion = None
            op_dist: Dict[str, int] = {}
            response_kind: Dict[str, int] = {}
            response_audits: List[Dict[str, Any]] = []
            issues: List[Dict[str, Any]] = []
            predicted: List[float] = []
            actual: List[float] = []
            mae: Optional[float] = None
            for g in outer_genids:
                node = self.task_tree.get(g)
                if node is None:
                    continue
                if node.value.score is not None and node.value.score_status in _MEASURED:
                    scores.append(node.value.score)
                if node.value.evaluated_coverage is not None:
                    evaluated_coverage = node.value.evaluated_coverage
                if node.value.sample_completion is not None:
                    sample_completion = node.value.sample_completion
                for qid, v in self._read_per_question(g).items():
                    per_question.setdefault(qid, []).append(v)
                rec = (node.meta or {}).get("receipt") or {}
                for o in (rec.get("design") or {}).get("ops") or []:
                    if isinstance(o, dict) and o.get("op"):
                        op = str(o["op"])
                        op_dist[op] = op_dist.get(op, 0) + 1
                for r in (node.meta or {}).get("records") or []:
                    if isinstance(r, dict) and r.get("op") == "respond_issue" and r.get("response_kind"):
                        rk = str(r["response_kind"])
                        response_kind[rk] = response_kind.get(rk, 0) + 1
                audit = (node.meta or {}).get("challenge_response_audit")
                if isinstance(audit, dict):
                    response_audits.append(audit)
                fb = (node.meta or {}).get("feedback") or {}
                issues.extend(fb.get("issues") or [])
                m = self._read_mae(g)
                if m is not None:
                    mae = m
                p = node.meta.get("predicted_score")
                a = node.meta.get("benchmark_score")
                if p is not None and a is not None:
                    predicted.append(float(p))
                    actual.append(float(a))

            severity: Dict[str, int] = {}
            for it in issues:
                if isinstance(it, dict):
                    sv = str(it.get("severity", "unknown"))
                    severity[sv] = severity.get(sv, 0) + 1
            bias = None
            calibration_error = None
            if predicted and actual:
                bias = {"predicted": float(statistics.mean(predicted)),
                        "actual": float(statistics.mean(actual))}
                calibration_error = float(statistics.mean(
                    [abs(p - a) for p, a in zip(predicted, actual)]))
            # verdict_stability (2026-10 rewrite): PER-ISSUE truth, accumulated
            # by ``_update_issue_ledger`` earlier in this boundary and sourced
            # from the mechanical checkers in gan/framework/issue_checks.py.
            #
            # The previous definition compared this outer's WHOLE verdict vector
            # against ONE shared bit ("did the mean score rise above the
            # parent's?"). It scored an honest evaluator 0.0 on A1: with the
            # planner disabled nothing can be fixed, so 19/20 "not fixed" claims
            # were CORRECT, yet the score rose anyway (the task agent improved
            # itself) and every ``false`` counted as a miss. It also scored
            # verdicts against a claim the evaluator never made.
            #
            # ``None`` when nothing was mechanically verifiable this outer ->
            # neutral in F_e (term skipped, never a below-average hit-rate).
            try:
                from gan.framework import issue_ledger as _il
                tr = _il.outer_verdict_stats(self.output_dir, outer)
                verdict_stability = tr["verdict_stability"]
            except Exception:  # noqa: BLE001 -- advisory
                tr = {"verified": 0, "hits": 0, "unsupported": 0, "judged": 0}
                verdict_stability = None
            challenge_stats = self._challenge_metrics_for_outer(outer, outer_genids)
            response_total = sum(int(a.get("challenge_count") or 0)
                                 for a in response_audits)
            response_metrics = {
                "challenge_count": response_total,
                "claimed_acted_rate": (
                    sum(float(a.get("claimed_acted_rate") or 0.0)
                        * int(a.get("challenge_count") or 0)
                        for a in response_audits) / response_total
                    if response_total else None),
                "observed_action_rate": (
                    sum(float(a.get("observed_action_rate") or 0.0)
                        * int(a.get("challenge_count") or 0)
                        for a in response_audits) / response_total
                    if response_total else None),
                "response_consistency_rate": (
                    sum(float(a.get("response_consistency_rate") or 0.0)
                        * int(a.get("challenge_count") or 0)
                        for a in response_audits) / response_total
                    if response_total else None),
                "response_retry_count": sum(
                    bool(a.get("response_retry_attempted")) for a in response_audits),
                "challenge_response_deficit_count": sum(
                    bool(a.get("challenge_response_deficit")) for a in response_audits),
            }

            # CHALLENGE WIRING (docs/21 §16). Two facts, one meaning:
            #
            #   * ``challenge`` -- the numbers, OBSERVED for the first time (until
            #     now `_challenge_stats` had no caller at all, so the three terms
            #     existed only in a docstring while the evaluator's prompt still
            #     threatened consequences for them);
            #   * ``verdict_stability_effective`` -- the ONE thing that moves
            #     fitness: ``claim_accuracy`` blended into the per-issue truth with
            #     a sample-size anneal. It is IDENTICAL to ``verdict_stability``
            #     whenever the blend does not apply, so this run's fitness matches
            #     a pre-§16 run exactly when the challenge evidence is thin.
            #
            # ``fitness_e`` prefers the effective value and falls back, so old
            # supernodes (no key) keep their old meaning.
            challenge_block: Dict[str, Any] = {}
            vs_effective = verdict_stability
            try:
                if self.challenge_enabled and self._challenge_cfg_state.get("authorable"):
                    cstats = self._challenge_stats()
                    if cstats and not cstats.get("error"):
                        blend = _challenge_metrics.blend_verdict_stability(
                            verdict_stability, metrics=cstats,
                            **self.challenge_fitness_cfg)
                        vs_effective = blend["value"]
                        book = cstats.get("authoring") or {}
                        challenge_block = {
                            "supported": cstats.get("supported_challenges"),
                            "undecidable": cstats.get("undecidable_challenges"),
                            # the three terms: FIRST is wired (blended), the other
                            # two are diagnostics by decision (see the module
                            # docstring for why they must not be scored)
                            "claim_accuracy": cstats.get("claim_accuracy"),
                            "actionability": cstats.get("actionability_rate"),
                            "calibration": cstats.get("challenge_calibration"),
                            # diagnostic that answers "did the planner learn a
                            # method": share of transferable-strategy verdicts
                            "transferable_share": cstats.get("transferable_share"),
                            "modification_scopes": cstats.get("modification_scopes"),
                            "state_counts": cstats.get("state_counts"),
                            "outer_count": cstats.get("outer_count"),
                            # issue ↔ challenge join (docs/21 §19): the number
                            # that says whether authoring is grounded in the
                            # diagnosis, plus the per-issue-key breakdown that
                            # would let this term be merged with the issue channel
                            "linked": cstats.get("linked_challenges"),
                            "unlinked": cstats.get("unlinked_challenges"),
                            "join_rate": cstats.get("join_rate"),
                            "by_issue_key": cstats.get("by_issue_key"),
                            # compliance (a RULE, never a score)
                            "authoring_rounds": book.get("rounds"),
                            "authoring_missed": book.get("missed"),
                            "authoring_last_reason": book.get("last_reason"),
                            "blend": blend,
                        }
            except Exception as e:  # noqa: BLE001 -- never sink the supernode
                challenge_block = {"error": f"{type(e).__name__}: {e}"[:300]}

            epayload = {
                "issues_per_task": (len(issues) / len(outer_genids)) if outer_genids else None,
                "severity": severity,
                "bias": bias,
                "calibration_error": calibration_error,
                "verdict_stability": verdict_stability,
                # Diagnostic basis + counters: a supernode recorded before
                # this rewrite carries the OLD definition (whole-outer
                # verdict vector vs one shared bit) and cannot be recomputed,
                # so offline analysis needs to tell them apart. Not consumed
                # by fitness.
                "verdict_stability_basis": "issue_key_checks",
                "verdict_verified": tr["verified"],
                "verdict_hits": tr["hits"],
                "verdict_unsupported": tr["unsupported"],
                # equal to verdict_stability unless the challenge blend applies
                "verdict_stability_effective": vs_effective,
                "challenge": challenge_block,
            }

            if self._proof_challenges_enabled() and challenge_stats:
                epayload["challenge"] = {
                    key: challenge_stats.get(key)
                    for key in ("state_counts", "supported_challenges",
                                "undecidable_challenges", "challenge_precision_raw",
                                "challenge_precision_smoothed", "evaluator_adversarial_score",
                                "point_gain_count")
                }

            payload = {
                "outer": outer,
                "parent_outer": getattr(self, "_candidate_parent_outer", None),
                "code_layout": getattr(self.roots, "layout", "single"),
                "planner_design_hash": (self._outer_versions.get("planner_design_hash")
                                         or self._design_hash("planner")),
                "evaluator_design_hash": (self._outer_versions.get("evaluator_design_hash")
                                           or self._design_hash("evaluator")),
                "planner_version_id": self._frozen_role_version("planner"),
                "evaluator_version_id": self._frozen_role_version("evaluator"),
                "code_commits": {
                    "task": task_commit,
                    # The ROLE-REPO head this supernode was recorded with
                    # (split layout only; None in single, where role code shares
                    # the task tree). This is outer-select's CHECKOUT TARGET: a
                    # selected outer restores the design AND this commit
                    # together, so it is a self-consistent (design, role code)
                    # pair instead of "old design + newest code"
                    # (docs/20 §8.6). In the live flow it coincides with the
                    # frozen identity below: role self-improve commits land
                    # AFTER `_record_supernode`.
                    "roles": roles_head,
                    # Outer-start role-code identity -- the SAME source as
                    # `planner_version_id` / `evaluator_version_id` above (the
                    # roles HEAD the whole outer ran with). In single layout
                    # `_roles_root()` falls back to the task root, so this stays
                    # a usable HEAD where the per-role `_role_commits` tips can
                    # be None before the first self-improve; the design-only
                    # compatibility gate (`outer_select.role_code_compatibility`,
                    # dormant whenever apply_candidate switches the code) reads
                    # these keys. The per-role self-improve tips are recorded
                    # separately in the checkpoint (`code.planner_commit` /
                    # `code.evaluator_commit`).
                    "planner": (self._outer_versions.get("planner_commit")
                                 or roles_head),
                    "evaluator": (self._outer_versions.get("evaluator_commit")
                                   or roles_head),
                },
                "task_genid": task_genid,
                "task_design_hash": task_design_hash,
                "task_version_id": (
                    f"{task_design_hash}@{task_commit}"
                    if task_design_hash and task_commit else
                    str(task_design_hash or task_commit or "unknown")),
                "root_genid": str(outer_genids[0]) if outer_genids else None,
                "subtree": [str(g) for g in outer_genids],
                # All three role designs are needed to identify a complete
                # system snapshot. Older supernodes had only planner/evaluator
                # designs and remain readable, but cannot be auto-selected as
                # a final-test incumbent.
                "designs": {
                    "task": task_design,
                    "planner": self._design_snapshot("planner"),
                    "evaluator": self._design_snapshot("evaluator"),
                },
                "benchmark": {
                    "per_question": {q: list(v) for q, v in per_question.items()},
                    "mean": float(statistics.mean(scores)) if scores else None,
                    "std": float(statistics.pstdev(scores)) if len(scores) > 1 else 0.0,
                    "evaluated_coverage": evaluated_coverage,
                    "sample_completion": sample_completion,
                    "n_valid": len(scores),
                    "mae": mae,
                    # Fixed-root evaluation (docs/14 §5.5). ``mean`` above stays
                    # the MAIN-LINE train score -- its question set changes every
                    # generation, so it is a diagnostic, not a comparable level.
                    # ``val_mean`` is the score on the run-persistent held-out
                    # evaluation set, identical for every supernode -> that is
                    # what ``fitness_p`` compares and what the selection orders by.
                    "val_mean": None,
                    "planner_root_val_mean": None,
                    "val_std": None,
                    "val_n_valid": 0,
                    # Honest FACT, not configuration intent: only a dedicated
                    # evaluation runner (fixed question set) makes this a val
                    # measurement. With the main-line fallback nothing has been
                    # measured yet, so the field stays None.
                    "val_subset": (getattr(self.eval_runner, "subset", None)
                                   if self.eval_runner is not self.task_runner
                                   else None),
                    "val_anchor_ids": [],
                    "eval_baseline": None,   # filled by evaluate_on_root (B4)
                    "reevaluated": False,    # -> true after evaluate_on_root (B4)
                    # IMO challenge protocol: paired task validation is filled
                    # at the outer boundary after the candidate is selected.
                    "task_val_mean": None,
                    "task_parent_val_mean": None,
                    "task_val_delta": None,
                    "task_val_n_valid": 0,
                    "task_val_question_n": 0,
                    "task_val_candidate_genid": None,
                    "task_val_parent_genid": None,
                    "task_val_noop_deltas": [],
                    "task_val_noop_abs_q75": None,
                },
                "planner_stats": {
                    "op_dist": op_dist,
                    "response_kind": response_kind,
                    "challenge": {
                        key: challenge_stats.get(key)
                        for key in ("state_counts", "supported_challenges",
                                    "undecidable_challenges", "repair_rate_raw",
                                    "repair_rate_smoothed",
                                    "planner_adversarial_score",
                                    "mean_anchor_point_gain", "point_gain_count")
                    } if challenge_stats else {},
                    "challenge_response": response_metrics,
                },
                "evaluator_stats": epayload,
            }
            record_supernode(self.output_dir, outer, payload, writer=self.ledger_writer)
            self.log_event({"type": "supernode_recorded", "outer": outer,
                            "subtree": payload["subtree"],
                            "n_valid": payload["benchmark"]["n_valid"]})
        except Exception as e:  # noqa: BLE001 -- advisory sink, never fatal
            soft_fail(f"supernode record failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="supernode_record_failed", outer=outer)

    # -- outer-level selection (docs/14) -----------------------------------
    def _archive_obj(self) -> Any:
        if self._archive is None:
            from gan.framework.archive import MomeArchive
            self._archive = MomeArchive(
                self.output_dir,
                reference_window=self.reference_window,
                max_elites_per_cell=self.max_elites_per_cell,
                x_ops=self.buckets[0],
                y_edges=self.buckets[1],
            )
        return self._archive

    def _select_outer_parent(self, outer: int) -> None:
        """Outer-level parent selection (docs/14 §5.1 step 1); no-op when disabled.

        Restores the selected supernode as a PAIR (docs/20 §8.6): the design
        snapshot AND the role-code commit it was recorded with
        (``code_commits.roles``). Design-only restore used to pair an older
        design with the newest role code, which the heal can only see as
        "component missing" — a behavioral change is invisible to it.

        Single layout has no independent role repo (role code shares the task
        tree), so the code half degrades to the old design-only behaviour and
        says so (``outer_parent_roles_missing``).
        """
        if not self.outer_select_enabled:
            return
        arch = self._archive_obj()
        if len(arch.reference) < self.cold_start_min:
            return  # cold start: complete chain
        exclude = {oid for oid, last in self._selected_history.items()
                   if last >= outer - self.cooldown_window}
        roles_root = self._roles_root()
        split = getattr(self.roots, "layout", "single") == "split"
        state: Dict[str, Any] = {}

        def apply_candidate(sn: Any, parent_outer: Any) -> bool:
            """Check the candidate's role commit out; False = candidate unusable."""
            sha = ((sn or {}).get("code_commits") or {}).get("roles")
            if not sha or not roles_root or not split:
                self.log_event({"type": "outer_parent_roles_missing", "outer": outer,
                                "parent_outer": parent_outer,
                                "layout": getattr(self.roots, "layout", "single")})
                return True  # design-only: a legal but degraded restore
            from gan.framework import code_repo
            prev_head = code_repo.current_commit(roles_root)
            prev_commits = dict(self._role_commits)
            if prev_head == sha:
                state.update(prev_head=prev_head, prev_commits=prev_commits,
                             restored=False)
                return True
            try:
                code_repo.checkout(roles_root, sha)
            except code_repo.RepoIntegrityError:
                raise  # undefined tree: abort the run, never retry a candidate
            except Exception as e:  # noqa: BLE001 -- missing commit = candidate issue
                self.log_event({"type": "outer_parent_roles_failed", "outer": outer,
                                "parent_outer": parent_outer, "commit": sha,
                                "error": f"{type(e).__name__}: {e}"[:200]})
                return False
            self._rebuild_composed_view()
            # The per-role tips were recorded against the OLD head; point them at
            # the commit the run now actually sits on (the checkpoint records
            # `_role_commits.get(role) or roles_head`, so a stale value would
            # name a tip that is not HEAD).
            for role in ("planner", "evaluator"):
                self._role_commits[role] = sha
            state.update(prev_head=prev_head, prev_commits=prev_commits,
                         restored=True)
            self.log_event({"type": "outer_parent_roles_restored", "outer": outer,
                            "parent_outer": parent_outer, "from": prev_head,
                            "to": sha})
            return True

        def rollback_candidate() -> None:
            if not state.get("restored"):
                return
            from gan.framework import code_repo
            try:
                code_repo.checkout(roles_root, state["prev_head"])
                self._rebuild_composed_view()
            except Exception as e:  # noqa: BLE001 -- must not mask the verdict
                soft_fail(f"role-code rollback failed (outer {outer}): {e}",
                          event_path=paths.events_path(self.output_dir),
                          event_type="outer_parent_roles_rollback_failed", outer=outer)
            self._role_commits.clear()
            self._role_commits.update(state.get("prev_commits") or {})
            self.log_event({"type": "outer_parent_roles_rolled_back", "outer": outer,
                            "to": state["prev_head"]})

        try:
            from gan.framework.outer_select import select_and_restore
            evaluator_fitness: Dict[int, float] = {}
            if self.challenge_fitness_enabled:
                from gan.framework import challenge_ledger, challenge_metrics
                from gan.framework import fitness as F
                from gan.framework.supernode import load_supernode
                rows = list((challenge_ledger.load(self.output_dir)
                             .get("challenges", {}).values()) or [])
                activation = challenge_metrics.activation_status(
                    rows, min_supported=self.challenge_fitness_min_supported,
                    min_determinate_rate=self.challenge_fitness_min_determinate_rate)
                if activation.get("active"):
                    def version_metrics(sn: Dict[str, Any]) -> Dict[str, Any]:
                        version = str(sn.get("evaluator_version_id")
                                      or sn.get("evaluator_design_hash") or "")
                        return challenge_metrics.compute([
                            row for row in rows if isinstance(row, dict)
                            and str(row.get("producer_evaluator_version") or "") == version
                        ])

                    ref_metrics = [version_metrics(ref) for oid in arch.reference
                                   if (ref := load_supernode(self.output_dir, oid))]
                    ref_adv = [float(value) for metrics in ref_metrics
                               if isinstance((value := metrics.get(
                                   "evaluator_adversarial_score")), (int, float))]
                    ref_precision = [float(value) for metrics in ref_metrics
                                     if isinstance((value := metrics.get(
                                         "challenge_precision_smoothed")), (int, float))]
                    for entry in arch.elite_entries():
                        oid = int(entry["outer"])
                        candidate = load_supernode(self.output_dir, oid)
                        if not candidate:
                            continue
                        metrics = version_metrics(candidate)
                        adv = metrics.get("evaluator_adversarial_score")
                        precision = metrics.get("challenge_precision_smoothed")
                        base = entry.get("fitness_e_base")
                        if not isinstance(base, (int, float)):
                            base = entry.get("fitness_e")
                        if not isinstance(base, (int, float)):
                            continue
                        evaluator_fitness[oid] = float(base)
                        if isinstance(adv, (int, float)):
                            evaluator_fitness[oid] += self.challenge_lambda_e * F.z_ref(
                                float(adv), ref_adv)
                        if isinstance(precision, (int, float)):
                            evaluator_fitness[oid] += self.challenge_lambda_precision * F.z_ref(
                                float(precision), ref_precision)
                self.log_event({"type": "challenge_fitness_selection", "outer": outer,
                                "activation": activation,
                                "dynamic_evaluator_candidates": len(evaluator_fitness)})
            sn, report = select_and_restore(
                self.output_dir, arch, roles_root, self.ledger_writer,
                self._outer_select_rng, tournament_k=self.tournament_k,
                max_tries=self.restore_max_tries,
                tool_overlap_threshold=self.heal_tool_overlap,
                exclude=exclude,
                apply_candidate=apply_candidate,
                rollback_candidate=rollback_candidate,
                evaluator_fitness=evaluator_fitness)
            if sn is None:
                self.log_event({"type": "outer_parent_none", "outer": outer,
                                "reason": report.get("reason")})
                return
            parent_outer = report.get("outer")
            self._selected_history[int(parent_outer)] = outer
            self._parent_supernode = sn
            self.log_event({"type": "outer_parent_selected", "outer": outer,
                            "parent_outer": parent_outer})
            self._verify_outer_pair(sn, parent_outer, outer, report)
        except Exception as e:  # noqa: BLE001 -- advisory, never fatal
            soft_fail(f"outer parent selection failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="outer_select_failed", outer=outer)

    def _verify_outer_pair(self, sn: Any, parent_outer: Any, outer: int,
                           report: Dict[str, Any]) -> None:
        """Prove the restored (design, role code) pair really came from ``sn``.

        The role design hash is only comparable where the heal changed NOTHING
        (``stripped`` empty): healing legitimately rewrites a design the tree
        cannot deliver, and that is not an inconsistency. Advisory: a mismatch is
        reported, never fatal.
        """
        try:
            from gan.framework import code_repo
            roles_root = self._roles_root()
            expected = ((sn or {}).get("code_commits") or {}).get("roles")
            code_ok = True
            if expected and roles_root and getattr(self.roots, "layout", "") == "split":
                code_ok = code_repo.current_commit(roles_root) == expected
            design_ok = True
            by_role = {r.get("role"): r for r in (report.get("reports") or [])
                       if isinstance(r, dict)}
            for role in ("planner", "evaluator"):
                rep = by_role.get(role) or {}
                if rep.get("stripped"):
                    continue  # healed: the recorded hash no longer applies
                exp = (sn or {}).get(f"{role}_design_hash")
                if exp and self._design_hash(role) != exp:
                    design_ok = False
            if not (code_ok and design_ok):
                self.log_event({"type": "outer_parent_pair_inconsistent",
                                "outer": outer, "parent_outer": parent_outer,
                                "roles_commit": expected, "design_ok": design_ok,
                                "code_ok": code_ok})
        except Exception as e:  # noqa: BLE001 -- advisory verification
            soft_fail(f"outer pair verification failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="outer_parent_pair_unverified", outer=outer)

    def _archive_supernode(self, outer: int) -> None:
        """Hard gate -> fitness -> MOME archive (docs/14 §5.1 step 8); no-op when disabled."""
        if not self.outer_select_enabled:
            return
        try:
            from gan.framework.supernode import load_supernode, update_supernode
            from gan.framework import fitness as F
            from gan.framework import challenge_ledger, challenge_metrics
            sn = load_supernode(self.output_dir, outer)
            if not sn:
                return
            arch = self._archive_obj()
            refs = [r for o in arch.reference
                    if (r := load_supernode(self.output_dir, o)) is not None]
            authored = self._authored_challenges_enabled()
            all_challenges = (list((challenge_ledger.load(self.output_dir)
                                    .get("challenges", {}).values()) or [])
                              if self._proof_challenges_enabled() else
                              list(self._challenge_data()["challenges"].values()) if authored else [])
            activation = challenge_metrics.activation_status(
                all_challenges,
                min_supported=self.challenge_fitness_min_supported,
                min_determinate_rate=self.challenge_fitness_min_determinate_rate)
            outer_challenge = ((sn.get("planner_stats") or {}).get("challenge") or {})
            gate = challenge_metrics.challenge_gate(
                outer_challenge, gain_key=("mean_progression_gain" if authored
                                           else "mean_anchor_point_gain"))
            benchmark = sn.get("benchmark") or {}
            val_n = len(benchmark.get("val_anchor_ids") or [])
            # Balrog uses normalized progression, not the IMO 0–7 scale.
            default_delta = (0.0 if authored else
                             (2.0 / (7.0 * val_n)) if val_n > 0 else None)
            configured_delta = (float(self.challenge_val_min_delta)
                                if isinstance(self.challenge_val_min_delta, (int, float))
                                else default_delta)
            noop_q75 = benchmark.get("task_val_noop_abs_q75")
            if isinstance(noop_q75, (int, float)) and configured_delta is not None:
                configured_delta = max(configured_delta, float(noop_q75))
            generalized_repair = bool(
                gate.get("passed")
                and configured_delta is not None
                and isinstance(benchmark.get("task_val_delta"), (int, float))
                and float(benchmark["task_val_delta"]) >= configured_delta
                and (not authored or (
                    benchmark["task_val_delta"] > 0
                    and outer_challenge.get("candidate_genid") == benchmark.get("task_val_candidate_genid")
                    and outer_challenge.get("parent_genid") == benchmark.get("task_val_parent_genid"))))
            fitness_enabled = (self.challenge_fitness_enabled or
                               (authored and bool(self.cfg.get("challenge.fitness.enabled", False))))
            challenge_active = bool(fitness_enabled and activation.get("active"))
            sn["challenge_fitness"] = {
                "enabled": fitness_enabled,
                "active": challenge_active,
                "activation": activation,
                "outer_gate": gate,
                "generalized_repair": generalized_repair,
                "val_min_delta": configured_delta,
                "noop_abs_q75": noop_q75,
            }
            update_supernode(self.output_dir, outer, sn, writer=self.ledger_writer)
            fp_base = F.fitness_p(sn, refs, beta=self.beta_variance,
                                  lambda_=self.lambda_novelty,
                                  novelty_k=self.novelty_k, x_ops=self.buckets[0])
            fe_base = F.fitness_e(sn, refs, w1=self.w1_calibration,
                                  w2=self.w2_verdict_stability,
                                  lambda_=self.lambda_novelty,
                                  novelty_k=self.novelty_k, x_ops=self.buckets[0])
            fp = F.fitness_p(sn, refs, beta=self.beta_variance,
                             lambda_=self.lambda_novelty,
                             novelty_k=self.novelty_k, x_ops=self.buckets[0],
                             challenge_active=challenge_active,
                             lambda_adv=self.challenge_lambda_p,
                             generalized_repair=generalized_repair)
            # Evaluator credit belongs to the producer version. Use a current
            # ledger snapshot for Pareto insertion so F_e_adv can affect
            # archive survival, while retaining fitness_e_base unchanged;
            # outer-select recomputes the same terms from the live ledger after
            # later challenges settle.
            fe = fe_base
            if self.challenge_fitness_enabled and challenge_active and isinstance(fe_base, (int, float)):
                def version_metrics(node: Dict[str, Any]) -> Dict[str, Any]:
                    version = str(node.get("evaluator_version_id")
                                  or node.get("evaluator_design_hash") or "")
                    return challenge_metrics.compute([
                        row for row in all_challenges if isinstance(row, dict)
                        and str(row.get("producer_evaluator_version") or "") == version
                    ])

                candidate_metrics = version_metrics(sn)
                reference_metrics = [version_metrics(ref) for ref in refs]
                ref_adv = [float(value) for metrics in reference_metrics
                           if isinstance((value := metrics.get(
                               "evaluator_adversarial_score")), (int, float))]
                ref_precision = [float(value) for metrics in reference_metrics
                                 if isinstance((value := metrics.get(
                                     "challenge_precision_smoothed")), (int, float))]
                adv = candidate_metrics.get("evaluator_adversarial_score")
                precision = candidate_metrics.get("challenge_precision_smoothed")
                if isinstance(adv, (int, float)):
                    fe += self.challenge_lambda_e * F.z_ref(float(adv), ref_adv)
                if isinstance(precision, (int, float)):
                    fe += self.challenge_lambda_precision * F.z_ref(
                        float(precision), ref_precision)
            # An entry with no benchmark at all has NO comparable F_p: it would
            # never be pruned (_dominates returns False on None), would occupy a
            # per-cell capacity slot, and could win a tournament draw when its
            # cell holds only such entries. Keep it out of the archive. The same
            # holds when the entry's score was measured with a different
            # yardstick than the window (val vs main-line mean) -- that is the
            # mixed-baseline defect, so the reason distinguishes them.
            if fp is None:
                conflict = F.scale_conflict(sn, refs)
                self.log_event({
                    "type": "supernode_not_archived", "outer": outer,
                    "reason": "scale_mismatch" if conflict else "no_benchmark",
                    "detail": conflict,
                })
                return
            key = arch.upsert({
                "outer": outer,
                "fitness_p": fp,
                "fitness_e": fe,
                "fitness_p_base": fp_base,
                "fitness_e_base": fe_base,
                "design_hash": sn.get("planner_design_hash"),
                "op_dist": (sn.get("planner_stats") or {}).get("op_dist"),
                "issues_per_task": (sn.get("evaluator_stats") or {}).get("issues_per_task"),
            })
            arch.save()
            self.log_event({"type": "supernode_archived", "outer": outer,
                            "fitness_p": fp, "fitness_e": fe, "cell": key})
            self.log_event({"type": "challenge_fitness_status", "outer": outer,
                            "enabled": fitness_enabled,
                            "active": challenge_active,
                            "activation": activation,
                            "outer_gate": gate,
                            "generalized_repair": generalized_repair,
                            "val_min_delta": configured_delta})
        except Exception as e:  # noqa: BLE001 -- advisory sink, never fatal
            soft_fail(f"archive upsert failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="archive_upsert_failed", outer=outer)

    def _grant_health(self, outer: Any) -> Optional[bool]:
        """``access.grant-broken`` input: were this outer's grants readable?

        ``True``  -- at least one granted path failed the grant-time self-check,
        ``False`` -- every grant verified readable,
        ``None``  -- no grant this outer, or the audit record predates the
                     self-check (old run dirs) -> undecidable, never "fine".

        Advisory: a broker hiccup must not cost a round.
        """
        cache = getattr(self, "_grant_health_cache", None)
        if cache is None:
            cache = {}
            self._grant_health_cache = cache
        key = str(outer)
        if key in cache:
            return cache[key]
        verdict: Optional[bool] = None
        try:
            recs = self._source_access_log(outer) or []
        except Exception:  # noqa: BLE001 -- advisory
            recs = []
        checked = False
        for rec in recs:
            if not isinstance(rec, dict) or "unreadable" not in rec:
                continue
            checked = True
            if rec.get("unreadable"):
                verdict = True
                break
        if verdict is None and checked:
            verdict = False
        cache[key] = verdict
        return verdict

    def _generation_stop_facts(self, genid: Any) -> Optional[Dict[str, Any]]:
        """How this generation's task session RAN and how it ended.

        One scan of the generation's archived trajectory serves three checkers:
        the STOP RECORDS (``cost.truncation``: a budget/tool-call cap ended the
        session), the REPETITION PROFILE (``process.repeat-loop``: N
        consecutive identical calls, docs/20 §6.17) and the FINAL ANSWERS
        (``process.false-claim``: what each session claimed to have done, and
        whether it had any tool call to do it with, docs/20 §6.22). The fact
        lives in the TASK CHILD's own trajectory (``agent/llm_withtools._emit``
        writes one ``<kind>`` record per event), archived by
        ``trajectory.collect`` as ``trajectory/outer_<O>/<genid>/task.jsonl``
        with every row tagged by the question it came from (``qid``).

        Returns::

            {scanned, records, kinds, tool_calls, max_repeat, repeat_pairs,
             repeat_limit, finals, finals_capped, tool_names, files, path}

        or ``None`` when no archive exists (old run, failed collect) -- a
        missing archive is UNDECIDABLE, never "the session ended normally".

        ``finals`` = one entry per SESSION (``qid``)::

            {qid, tool_calls, tools, files, tokens, text, capped, redacted}

        where ``tools`` is that session's call counts BY NAME (so the checker
        can ask whether a WRITE-capable / EXEC-capable call happened at all),
        ``files`` are the file names that appeared in that session's call
        inputs, ``tool_names`` / ``files`` at the top are the whole generation's
        unions (authorship is a property of the shared workspace, not of one
        chat), and ``text`` is the LAST ``<kind>="output"`` text of the session
        (head+tail capped, see ``_FINAL_TEXT_*``) or ``None`` when the archive
        recorded no answer at all. All of it is EVIDENCE for the checker, never
        a verdict: which words constitute a claim, and which tool name is
        write-capable, is decided in ``gan/framework/issue_checks.py``.

        Repetition is recomputed from the rows, not read off the breaker event,
        so it is measurable on runs where the breaker was disabled. The
        fingerprint mirrors the live one in ``agent/llm_withtools``: consecutive
        ``(tool, canonical input, output)`` equal. Call/output pairing is FIFO
        per tool (parallel tool calls interleave). A REDACTED output is never
        compared: redaction replaces the whole value with one constant string,
        so comparing two of them would invent "identical results" that never
        happened.

        Advisory: unreadable/torn rows are skipped, never raised. One file per
        generation, so the scan is bounded (a few hundred lines).
        """
        cache = getattr(self, "_stop_facts_by_genid", None)
        if cache is None:
            cache = {}
            self._stop_facts_by_genid = cache
        k = str(genid)
        if k in cache:
            return cache[k]
        from gan.framework import issue_checks
        redaction_mark = getattr(trajectory, "_REDACTION_MARK", "[REDACTED:sensitive]")
        info: Optional[Dict[str, Any]] = None
        try:
            pattern = os.path.join(paths.trajectory_root(self.output_dir),
                                   "outer_*", k, "task.jsonl")
            for path in sorted(glob.glob(pattern)):
                kinds: List[str] = []
                records = 0
                tool_calls = 0
                pending: Dict[str, List[str]] = {}
                pairs: Dict[str, int] = {}
                last_fp: Optional[Tuple[str, str, str]] = None
                run = 0
                max_repeat = 0
                last_text: Dict[str, str] = {}
                tokens_by_qid: Dict[str, int] = {}
                # per session: tool NAME -> count, and the file names that
                # appeared in ANY call's input (a positive "this artifact was
                # touched" fact; the checker never reads it as a negative).
                tools_by_qid: Dict[str, Dict[str, int]] = {}
                files_by_qid: Dict[str, List[str]] = {}
                gen_files: List[str] = []
                tool_names: List[str] = []
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                rec = json.loads(line)
                            except Exception:  # noqa: BLE001 -- torn row
                                continue
                            if not isinstance(rec, dict):
                                continue
                            records += 1
                            kind = rec.get("kind")
                            qid = str(rec.get("qid") or "")
                            if kind == "tool_call":
                                tool_calls += 1
                                name = str(rec.get("tool"))
                                per = tools_by_qid.setdefault(qid, {})
                                per[name] = per.get(name, 0) + 1
                                if name not in tool_names:
                                    tool_names.append(name)
                                try:
                                    canon = json.dumps(rec.get("input"),
                                                       sort_keys=True,
                                                       ensure_ascii=False,
                                                       default=str)
                                except Exception:  # noqa: BLE001
                                    canon = repr(rec.get("input"))
                                # Same canonical JSON the repetition scan uses:
                                # the file names an action named, not its text.
                                seen = files_by_qid.setdefault(qid, [])
                                for f_name in issue_checks.FILE_RE.findall(canon):
                                    if f_name not in seen:
                                        seen.append(f_name)
                                    if f_name not in gen_files:
                                        gen_files.append(f_name)
                                pending.setdefault(name, []).append(canon)
                            elif kind == "tool_output":
                                name = str(rec.get("tool"))
                                queue = pending.get(name) or []
                                canon = queue.pop(0) if queue else None
                                output = str(rec.get("output"))
                                if canon is None or redaction_mark in output:
                                    # Unpairable / redacted: no comparable fact.
                                    last_fp, run = None, 0
                                    continue
                                fp = (name, canon, output)
                                if fp == last_fp:
                                    run += 1
                                else:
                                    last_fp, run = fp, 1
                                if run > max_repeat:
                                    max_repeat = run
                                if run >= 2:
                                    pairs[name] = max(pairs.get(name, 1), run)
                            elif kind in issue_checks.ALL_STOPS:
                                kinds.append(str(kind))
                            elif kind == "output":
                                # The session's latest answer. A later output row
                                # REPLACES the earlier one: a retried answer is
                                # what the run delivered.
                                last_text[qid] = str(rec.get("text") or "")
                                # Per-question spend (`cost.concentration`): the
                                # row's own counters, summed over the session.
                                # Absent counters stay ABSENT, never 0.
                                tok = rec.get("total_tokens")
                                if not isinstance(tok, (int, float)):
                                    p_tok = rec.get("prompt_tokens")
                                    c_tok = rec.get("completion_tokens")
                                    tok = (p_tok + c_tok
                                           if isinstance(p_tok, (int, float))
                                           and isinstance(c_tok, (int, float))
                                           else None)
                                if isinstance(tok, (int, float)):
                                    tokens_by_qid[qid] = (tokens_by_qid.get(qid, 0)
                                                          + int(tok))
                except Exception:  # noqa: BLE001 -- unreadable archive
                    continue
                # One entry per session, tool-less sessions first: they are a
                # strict subset of the ones that can still prove a bare claim
                # (a session with only read/ctx calls can too, but the loop does
                # not classify tools), and the rest can only make the checker
                # undecided -- so those are what the budget may drop.
                qids = sorted(set(last_text) | set(tools_by_qid))
                kept = ([q for q in qids if not tools_by_qid.get(q)]
                        + [q for q in qids if tools_by_qid.get(q)])
                finals: List[Dict[str, Any]] = []
                for q in kept[:_FINALS_MAX]:
                    full = last_text.get(q)
                    text, capped = full, False
                    if full is not None and len(full) > (_FINAL_TEXT_HEAD
                                                         + _FINAL_TEXT_TAIL):
                        text = (full[:_FINAL_TEXT_HEAD] + "\n[...]\n"
                                + full[-_FINAL_TEXT_TAIL:])
                        capped = True
                    finals.append({
                        "qid": q,
                        # ``tool_calls`` is the total (cheap read, and what the
                        # whole-generation repeat/cost checks use); ``tools``
                        # breaks it down by NAME so the claim checker can ask
                        # "did this session have a WRITE-capable / EXEC-capable
                        # call at all" (docs/20 §6.22).
                        "tool_calls": sum(tools_by_qid.get(q, {}).values()),
                        "tools": dict(tools_by_qid.get(q) or {}),
                        "files": list(files_by_qid.get(q) or [])[:40],
                        # Tokens this session spent (None = the archive carried
                        # no counters, e.g. an older run) -- the fact behind
                        # `cost.concentration`.
                        "tokens": (tokens_by_qid.get(q) or None),
                        "text": text,
                        "capped": capped,
                        # Line-level redaction proves only that SOME line was
                        # sensitive: absence of a claim then decides nothing.
                        "redacted": bool(full) and redaction_mark in (full or ""),
                    })
                info = {"scanned": True, "records": records, "kinds": kinds,
                        "tool_calls": tool_calls, "max_repeat": max_repeat,
                        "repeat_pairs": [{"tool": t, "count": c}
                                         for t, c in sorted(pairs.items())],
                        "repeat_limit": getattr(self, "tool_repeat_limit", None),
                        "finals": finals,
                        "finals_capped": len(kept) > _FINALS_MAX,
                        "tool_names": list(tool_names),
                        "files": list(gen_files)[:200],
                        "path": path}
                break
        except Exception:  # noqa: BLE001 -- advisory input
            info = None
        cache[k] = info
        return info

    #: reason -> the pipeline stage that voided the generation. A closed map so
    #: the evaluator never has to parse reason strings, and so a NEW invalid
    #: reason shows up as "unknown" (visible) instead of silently unclassified.
    _LOST_STAGE: Dict[str, str] = {
        "planner_failed": "planning",
        "evaluator_failed": "evaluation",
        "trajectory_archive_failed": "archive",
        "framework_infra": "admission",
        "task_runner_failed": "task_run",
        "task_runner_none": "task_run",
        "no_report": "task_run",
        "bench_missing_no_impute": "task_run",
    }

    def _lost_generations(self, outer: Any) -> Dict[str, Any]:
        """This outer's generations the FRAMEWORK voided before evaluation.

        The evaluator's visible set is ``current + parent``, so when a generation
        in between was voided it sees a HOLE in the numbering with no way to
        learn why: the record lives in ``runs/<genid>/invalid.json`` and in
        ``inner_invalid`` events, both human-side. That silence is what invites
        "the framework/artifacts are broken" guesses (the ``harness.infra``
        catch-all). This hands the framework's own bookkeeping over as a FACT.

        Content is closed vocabulary only -- ``genid`` + ``stage`` + ``reason``
        (up to 8, with the real total): NO ``invalid_detail`` (exception text can
        carry run/dataset paths), NO scores (a voided generation has none). It is
        a DISCOVERABILITY aid, not a verdict: no checker reads it, and it is not
        an excuse for a defect in the generation being evaluated.

        Selection is by ``meta.invalid`` / ``meta.invalid_reason``, NOT by
        ``status == "invalid"``: 2026-10 runs carry the reason on
        ``status="alive"`` nodes (the finalizer predates the field), and those
        are exactly the generations this field exists to explain. ``outer``
        filters when the node recorded it; a legacy node without ``outer_id``
        counts only when it produced no evaluation.
        """
        items: List[Dict[str, Any]] = []
        total = 0
        try:
            nodes = list(getattr(self.task_tree, "nodes", {}).values())
        except Exception:  # noqa: BLE001 -- advisory
            return {}
        for node in nodes:
            meta = getattr(node, "meta", None) or {}
            reason = meta.get("invalid_reason")
            if not (meta.get("invalid") or reason):
                continue
            owner_outer = meta.get("outer_id")
            if owner_outer is not None:
                if outer is not None and str(owner_outer) != str(outer):
                    continue
            else:
                # Legacy shape: no outer stamp. Only a generation that produced
                # NO evaluation is a lost one (a scored node is never "lost").
                try:
                    if node.value is not None and node.value.score is not None:
                        continue
                except Exception:  # noqa: BLE001
                    continue
            total += 1
            r = str(reason or "unknown")
            items.append({"genid": str(getattr(node, "genid", "")),
                          "stage": self._LOST_STAGE.get(r, "unknown"),
                          "reason": r})
        if not total:
            return {}
        # Deterministic order (numeric genid first): the prompt block must not
        # reshuffle between identical runs, and a cap must drop the LAST rows,
        # not an arbitrary set.
        items.sort(key=lambda it: (0, int(it["genid"]))
                   if it["genid"].lstrip("-").isdigit()
                   else (1, it["genid"]))
        return {"total": total, "items": items[:8],
                "note": ("voided by the framework BEFORE evaluation: no "
                         "trajectory, no gradeable output, NOT evidence about "
                         "the task agent")}

    def _issue_facts_cached(self, genid: Any) -> Optional[Dict[str, Any]]:
        """Measurable facts of one generation, cached for this outer boundary."""
        cache = getattr(self, "_issue_facts_by_genid", None)
        if cache is None:
            cache = {}
            self._issue_facts_by_genid = cache
        k = str(genid)
        if k in cache:
            return cache[k]
        from gan.framework import issue_checks
        node = None
        try:
            node = self.task_tree.get(genid)
        except Exception:  # noqa: BLE001 -- a missing node is a legitimate gap
            node = None
        facts = issue_checks.generation_facts(node) if node is not None else None
        if facts is not None:
            # Loop-level facts (not node facts): the outer's grant health and
            # the child trajectory's scan (stop records for cost.truncation /
            # process.repeat-loop, finals+tools+files for process.false-claim,
            # per-question tokens for cost.concentration).
            #
            # ``token_budget_per_gen`` is NO LONGER injected: its only consumer
            # was the deleted absolute-spend checker (docs/20 §6.23), and a fact
            # with no reader is exactly how a criterion drifts back in.
            facts["stop"] = self._generation_stop_facts(genid)
            outer = None
            try:
                outer = (node.meta or {}).get("outer_id")
            except Exception:  # noqa: BLE001 -- missing meta is a legitimate gap
                outer = None
            if outer is not None:
                facts["grant_unreadable"] = self._grant_health(outer)
            facts["trajectory_rows"] = self._trajectory_row_count(k)
            facts["steps_total"] = self._report_steps_total(k)
        cache[k] = facts
        return facts

    def _trajectory_row_count(self, genid: Any) -> Optional[int]:
        """Rows in the generation's archived task transcript (None when absent).

        `process.missing-record` divides this by the report's step count, so the
        number must be the ARCHIVED rows -- what the evaluator can actually read
        -- not what the run intended to write. Any outer directory is accepted
        (the archive path carries the outer, and a resumed run may have written
        it under an earlier one).
        """
        try:
            pattern = os.path.join(paths.trajectory_root(self.output_dir),
                                   "outer_*", str(genid), "task.jsonl")
            hits = sorted(glob.glob(pattern))
            if not hits:
                return None
            with open(hits[-1], "r", encoding="utf-8") as f:
                return sum(1 for ln in f if ln.strip())
        except Exception:  # noqa: BLE001 -- absent evidence is not a crash
            return None

    def _report_steps_total(self, genid: Any) -> Optional[int]:
        """``steps_total`` from the generation's archived report (None if absent)."""
        try:
            rep = self._challenge_report(genid)   # same runs/<genid>/report.json
            value = rep.get("steps_total")
            return int(value) if isinstance(value, (int, float)) else None
        except Exception:  # noqa: BLE001
            return None

    def _update_issue_ledger(self, outer: int, outer_genids: List[Any]) -> None:
        """Fold this outer's issue evidence into ``ckpt/issues/ledger.json``.

        The JOIN lives here because the loop is the only place that owns the
        tree: an issue is RAISED on the node whose evaluator reported it, while
        the verdict and the stance about that issue arrive on its CHILD
        (``judge_fix`` judges the parent's issues, ``respond_issue`` answers
        them). Resolving ``issue_id`` -> ``issue_key`` therefore needs parent and
        child together, which no role session has.

        Advisory sink: a malformed observation, an unreadable tree or a broken
        ledger must never cost a round.
        """
        if not self.issue_ledger_enabled:
            return
        try:
            from gan.framework import issue_ledger
            from gan.framework import issue_checks
            obs: List[Dict[str, Any]] = []
            facts_cache: Dict[str, Dict[str, Any]] = {}
            for g in outer_genids:
                node = self.task_tree.get(g)
                if node is None:
                    continue
                meta = node.meta or {}
                for it in ((meta.get("feedback") or {}).get("issues") or []):
                    if isinstance(it, dict) and it.get("issue_key"):
                        obs.append({"key": str(it["issue_key"]), "kind": "raised",
                                    "genid": str(g),
                                    "issue_id": it.get("issue_id")})
                # Self-admitted false reports (docs/20 §6). Read from eval.json,
                # NOT from meta["feedback"]: a retracted issue was filtered out of
                # the delivered list on purpose, and its withdrawal is exactly the
                # fact this counter exists to keep.
                for it in self._read_eval_issues(g):
                    if it.get("retracted") and it.get("issue_key"):
                        obs.append({"key": str(it["issue_key"]),
                                    "kind": "retracted", "genid": str(g),
                                    "issue_id": it.get("issue_id")})
                pmap: Dict[str, str] = {}
                parent = None
                if node.parent_genid not in (None, ""):
                    try:
                        parent = self.task_tree.get(node.parent_genid)
                    except Exception:  # noqa: BLE001 -- missing parent is fine
                        parent = None
                if parent is not None:
                    for it in (((parent.meta or {}).get("feedback") or {})
                               .get("issues") or []):
                        if not isinstance(it, dict):
                            continue
                        iid, key = it.get("issue_id"), it.get("issue_key")
                        if iid and key:
                            pmap[str(iid)] = str(key)
                            # A bare `i-N` from the model resolves to the same key.
                            pmap.setdefault(str(iid).rsplit("/", 1)[-1], str(key))
                if not pmap:
                    continue
                parent_facts = (self._issue_facts_cached(parent.genid)
                                if parent is not None else None)
                child_facts = self._issue_facts_cached(g)
                for v in self._read_fix_verdicts(g):
                    key = pmap.get(str((v or {}).get("issue_id") or ""))
                    if not key:
                        continue
                    claimed = bool(v.get("fixed"))
                    # Mechanical truth for THIS pair (parent state -> child
                    # state). ``None`` = not verifiable (no checker for the key,
                    # either side unknown); ``unsupported`` = the defect was
                    # already absent in the parent, i.e. the finding was not real.
                    truth, before, after, unsupported = issue_checks.pair_truth(
                        key, parent_facts, child_facts,
                        getattr(self, "issue_check_params", None))
                    # WHY an undecided pair was undecided: the trail must be able
                    # to tell "no checker exists" from "the evidence was not
                    # readable" (a tiered checker like process.false-claim makes
                    # those two very different facts). Advisory -- never a verdict.
                    note = ""
                    if not isinstance(truth, bool):
                        try:
                            note = issue_checks.pair_note(
                                key, parent_facts, child_facts,
                                getattr(self, "issue_check_params", None))
                        except Exception:  # noqa: BLE001 -- audit text only
                            note = ""
                    obs.append({"key": key,
                                "kind": ("judged_fixed" if claimed
                                         else "judged_unfixed"),
                                "claimed": claimed, "truth": truth,
                                "unsupported": unsupported,
                                "state_before": before, "state_after": after,
                                "detail": note,
                                "genid": str(g),
                                # The QUALIFIED per-round handle (g<genid>/i-N):
                                # the audit trail can join a row back to eval.json
                                # / the delivered issue without re-deriving it.
                                "issue_id": v.get("issue_id")})
                for rec in (meta.get("records") or []):
                    if isinstance(rec, dict) and rec.get("op") == "respond_issue":
                        key = pmap.get(str(rec.get("issue_id") or ""))
                        if key:
                            obs.append({"key": key, "kind": "stance",
                                        "stance": rec.get("response_kind"),
                                        "genid": str(g),
                                        "issue_id": rec.get("issue_id")})
            if not obs and not os.path.isfile(paths.issues_ledger_path(self.output_dir)):
                # Nothing observed yet and no ledger to update: do not create an
                # empty artifact (the ledger appears with the first real issue).
                return
            issue_ledger.apply_round(
                self.output_dir, outer=outer, observations=obs,
                writer=self.ledger_writer,
                not_actionable_stances=self.issue_not_actionable_stances)
            self.log_event({"type": "issue_ledger_updated", "outer": outer,
                            "observations": len(obs),
                            "summary": issue_ledger.summary(self.output_dir),
                            "not_actionable": issue_ledger.not_actionable_keys(
                                self.output_dir)})
        except Exception as e:  # noqa: BLE001 -- advisory sink, never fatal
            soft_fail(f"issue ledger update failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="issue_ledger_update_failed", outer=outer)

    def _resolve_eval_base(self) -> Optional[str]:
        """The fixed eval root (docs/14 §5.5): eval_base ref, else the run's initial task commit."""
        task_root = self._task_root()
        if not task_root:
            return None
        from gan.framework import code_repo
        try:
            r = code_repo.resolve_ref(task_root, self.eval_base_ref)
            if r:
                return r
        except Exception:  # noqa: BLE001 -- advisory
            pass
        try:
            m = code_repo.read_manifest(self.output_dir)
            if m.get("layout") == "split":
                initial = (m.get("task") or {}).get("commit")
            else:
                initial = m.get("commit")
            if initial:
                code_repo.ensure_branch(task_root, self.eval_base_ref, initial)
                return initial
        except Exception:  # noqa: BLE001 -- advisory
            pass
        return None

    def _evaluate_supernode(self, outer: int) -> None:
        """Fixed-root evaluation of the just-recorded supernode (docs/14 §5.5).

        Uses a SEPARATE planner instance (eval_* namespace) so evaluation never
        pollutes the main-line trajectory / cost / workspace. Requires a live
        planner session (LLM); offline smoke injects a stub. The task rounds run
        on the fixed eval base; the task tree / scores are NOT written, and the
        main-line task HEAD is restored afterwards (evaluation commits become
        orphans).

        The question set is fixed per RUN, not per round: ``self.eval_runner``
        carries an explicit id list (``fixed_question_ids``), drawn once from the
        held-out evaluation subset and identical for every supernode. Without
        that list the eval genid changes per round and ``derive_sample_seed``
        turns it into a FRESH question draw -- which is what made sibling
        supernodes incomparable (same code base, different exam).

        The result lands in ``benchmark.val_mean`` (NOT ``benchmark.mean``):
        ``mean`` remains the main-line train score, whose question set changes
        every generation. ``fitness_p`` compares ``val_mean``.
        """
        if not self.outer_select_enabled:
            return
        eval_planner: Any = None
        try:
            from gan.framework import eval_on_root as E
            from gan.framework import code_repo
            from gan.framework.supernode import load_supernode, update_supernode

            sn = load_supernode(self.output_dir, outer)
            if not sn:
                return
            # Defect-1 guard (docs/14 §5.5): the evaluation is only comparable
            # when the QUESTION SET IS FIXED. Without ``eval_anchor_ids`` -- an
            # old run dir that predates the val evaluation (the seed file is
            # skip-if-exists), or a failed anchor draw -- ``eval_runner`` falls
            # back to the main-line runner, whose per-genid seed draws a
            # DIFFERENT question set for every round. That is exactly the
            # unpaired measurement the val evaluation replaced: refuse to stamp
            # a score for it instead of publishing an incomparable number that
            # ``fitness_p`` would then PREFER over the honest main-line mean.
            #
            # EPISODE domains (balrog) freeze the equivalent fact as
            # ``fixed_episode_ids``: one "question" is one episode, so a frozen
            # (task, seed) list is the same guarantee in a different shape.
            fixed_ids = list(getattr(self.eval_runner, "fixed_question_ids", None) or [])
            fixed_episode_ids = list(
                getattr(self.eval_runner, "fixed_episode_ids", None) or [])
            if self.eval_runner is self.task_runner or not (fixed_ids or fixed_episode_ids):
                # An EMPTY eval.subset means the fixed-root evaluation is OFF
                # by configuration (--eval-subset none/off, or a domain that
                # declares no val_subset), not Defect-1 with a missing question
                # set. The driver already logged eval_subset_resolved; do not
                # emit the refusal event for a healthy eval-off run (the smoke
                # verifier treats this event as a failure, docs/19 §12.70-era
                # cleanup). A configured subset with no anchors still logs.
                if not self.eval_subset:
                    return
                self.log_event({
                    "type": "eval_question_set_missing", "outer": outer,
                    "eval_runner_is_main": self.eval_runner is self.task_runner,
                    "fixed_ids": len(fixed_ids),
                    "fixed_episode_ids": len(fixed_episode_ids),
                    "eval_subset": self.eval_subset or None,
                    "eval_anchor_k": self.eval_anchor_k,
                    "eval_episodes_per_task": int(
                        getattr(self.eval_runner, "fixed_episodes_per_task", 0) or 0),
                    "skipped_note": "no benchmark.val_mean written for this outer",
                    "hint": ("ckpt/sample_seed.json has no eval_anchor_ids / "
                             "eval_episode_ids (the loader is skip-if-exists, so a "
                             "NEW run dir is required for the val evaluation)"),
                })
                return
            eval_base = self._resolve_eval_base()
            if eval_base is None:
                self.log_event({"type": "eval_base_missing", "outer": outer})
                return

            # separate planner instance (docs/14 §5.5 isolation). The call
            # shape is decided by SIGNATURE PROBING, not ``except TypeError``:
            # the old fallback masked any TypeError raised INSIDE the factory
            # by silently re-calling it and losing the real error.
            if self.planner_factory is not None:
                try:
                    params = inspect.signature(self.planner_factory).parameters
                except (TypeError, ValueError):  # builtins / C callables
                    params = {}
                if "instance" in params:
                    eval_planner = self.planner_factory(
                        outer, f"{self._attempt}_eval", instance=f"outer_{outer}_eval")
                else:
                    eval_planner = self.planner_factory(outer, f"{self._attempt}_eval")
            if eval_planner is None:
                eval_planner = self.planner  # stub / offline fallback

            initial = self.task_tree.get("initial")

            def run_once(sample: int):
                genid = E.eval_genid(outer, sample)
                eval_cfg = (self._parent_config(initial) if initial else {})
                if self._ab("disable_planner"):
                    # A1 = "no planner at all". Planning inside the fixed-root
                    # evaluation would silently re-introduce the very mechanism
                    # the arm removes, making an A0-vs-A1 comparison under
                    # outer_select meaningless. Same empty plan as the main line.
                    plan_result = self._empty_plan_result(eval_cfg)
                else:
                    # F5 (docs/19 §12.45): the fixed-root evaluation's planner
                    # seat is a REAL planner seat, so it runs the SAME wiring
                    # the main plan seat runs (design-clamped cost keys, the
                    # session cm_mode stamp, the CM session/descriptor, the
                    # latch, `cost_keys_applied`). It used to call `.plan()`
                    # directly, which silently ran that seat without any seam
                    # and without the design's own budget/tool caps.
                    plan_ck: Optional[Dict[str, Any]] = None
                    plan_ck = self._plan_seat_cm_open(
                        eval_planner, outer=outer, genid=genid,
                        # The eval planner plans from `initial`; it never reads
                        # task trajectories (same [] the plan CALL passes).
                        traj_genids=[])
                    try:
                        plan_result = eval_planner.plan(
                            parent_summary=(self._parent_summary(initial) if initial else {}),
                            parents=[],
                            parent_feedback=None,
                            evaluator_issues=None,
                            config=eval_cfg,
                            node_id=genid,
                            broker=self.broker,
                            task_brief=self.task_brief,
                            response_contract=(self.task_runner.response_contract
                                               if self.task_runner else None),
                            trajectory_genids=[],
                            receipt=None,
                            parent_predicted_score=None,
                            parent_benchmark_score=None,
                            # the DESIGN's clamped values (main-seat parity),
                            # not the loop's global fallbacks.
                            patch_retry_k=plan_ck.get("patch_retry_k",
                                                      self.patch_retry_k),
                            max_tool_calls=plan_ck.get("plan_max_tool_calls",
                                                       self.plan_max_tool_calls),
                            tool_repeat_limit=self.tool_repeat_limit,
                        ) or {}
                    finally:
                        # N5d parity: a FAILED eval plan session still feeds
                        # its latch/report (the main seat closes on both
                        # paths). No cost_sessions row: evaluation rounds are
                        # cost-isolated by design (docs/14 §5.5) — the CM
                        # summary is only settled onto the latch/report.
                        self._plan_seat_cm_close(eval_planner, outer=outer,
                                                 keys=plan_ck)
                try:
                    child = self.eval_runner(plan=plan_result, parent=initial,
                                             genid=genid, base=eval_base)
                    if child is None:
                        # A None child used to vanish: run_eval_rounds only counts
                        # non-None scores, so the batch silently degraded to n_valid=0
                        # (``supernode_eval_degraded``) with no evidence of WHY.
                        self.log_event({"type": "eval_round_empty", "outer": outer,
                                        "sample": sample, "genid": genid,
                                        "eval_base": eval_base})
                        return None
                    if child.value.score is None:
                        self.log_event({"type": "eval_round_no_score", "outer": outer,
                                        "sample": sample, "genid": genid,
                                        "score_status": child.value.score_status})
                        return None
                    # Archive the eval round's task trajectory through the SAME
                    # pipeline as the main line (redaction + llm_calls sidecar).
                    # The eval round is not a decision generation, so an archive
                    # failure is advisory (soft_fail) — unlike the main line's
                    # hard-fail — but it must SPEAK, never vanish (field audit
                    # small_1030_095410: the fixed-root eval's only process
                    # evidence lived in the ephemeral work dir).
                    try:
                        # D1: the eval round's records live in their OWN tree —
                        # the outer label carries the instance suffix so the
                        # archive lands at trajectory/outer_<N>_eval/
                        # eval_outer<N>_s<M>/task.jsonl (+ sidecar), parseable by
                        # the same readers as the main line.
                        trajectory.collect(child.meta.get("run_dir", ""), f"gan_{genid}",
                                           self.output_dir, f"{outer}_eval", genid)
                    except Exception as e:
                        soft_fail(f"eval task trajectory archive failed for genid {genid}: {e}",
                                  event_path=paths.events_path(self.output_dir),
                                  event_type="eval_task_trajectory_archive_failed",
                                  outer=outer, genid=str(genid))
                    return child.value.score
                finally:
                    # The eval round's work dir is ephemeral exactly like the
                    # main line's: the keep_workdirs branch never covered eval
                    # genids, so work/eval_outer<N>_s<M> survived every run by
                    # luck (docs/17 §9.2/§15). Cleanup runs AFTER the archive
                    # attempt (collect reads the run_dir) and on EVERY exit --
                    # empty child, scoreless child, archive failure, and an
                    # eval_runner raise (the finally still runs). Like the main
                    # line it never raises: prune records survivors instead.
                    if not self.keep_workdirs:
                        prune.safe_rmtree(
                            paths.work_dir(self.output_dir, genid),
                            label=f"work dir cleanup (eval genid {genid})",
                            event_path=paths.events_path(self.output_dir))

            # preserve the main-line task HEAD; the rounds move it to eval tips
            task_root = self._task_root()
            main_head = None
            if task_root:
                try:
                    main_head = code_repo.current_commit(task_root)
                except Exception:  # noqa: BLE001 -- advisory
                    main_head = None

            result = E.run_eval_rounds(run_once, self.eval_samples,
                                       timeout_s=self.eval_timeout_s,
                                       on_error=lambda s, exc: self.log_event({
                                           "type": "eval_round_failed",
                                           "outer": outer, "sample": s,
                                           "error": f"{type(exc).__name__}: {exc}",
                                           "genid": E.eval_genid(outer, s)}))

            # restore the main-line task HEAD (evaluation commits become orphans).
            # A SILENT failure here leaves the main line on an eval commit and
            # silently corrupts every later generation's lineage -- it must be
            # reported, not swallowed.
            if task_root and main_head:
                try:
                    code_repo.checkout(task_root, main_head)
                    self._rebuild_composed_view()
                except Exception as e:  # noqa: BLE001 -- report, never abort
                    soft_fail(f"main-line HEAD restore failed after eval "
                              f"(outer {outer}, want {main_head}): {e}",
                              event_path=paths.events_path(self.output_dir),
                              event_type="eval_head_restore_failed", outer=outer)
            elif task_root:
                soft_fail(f"main-line HEAD unknown after eval (outer {outer}); "
                          f"cannot restore it",
                          event_path=paths.events_path(self.output_dir),
                          event_type="eval_head_restore_unavailable", outer=outer)

            # Only a batch with at least one VALID round may stamp the val score.
            # Assigning a None mean on total failure would ERASE a previous good
            # estimate -- the degradation must keep the old values.
            if result["n_valid"] > 0:
                # Deliberately NOT written into ``benchmark.mean``: that field is
                # the main-line train score and overwriting it silently replaced
                # an in-run measurement with an out-of-run one (and made the
                # pre/post-evaluation numbers incomparable).
                sn["benchmark"]["val_mean"] = result["mean"]
                sn["benchmark"]["planner_root_val_mean"] = result["mean"]
                sn["benchmark"]["val_std"] = result["std"]
                sn["benchmark"]["val_n_valid"] = result["n_valid"]
                sn["benchmark"]["val_subset"] = (
                    getattr(self.eval_runner, "subset", None)
                    or self.eval_subset or None)
                sn["benchmark"]["val_anchor_ids"] = (
                    list(getattr(self.eval_runner, "fixed_question_ids", None) or [])
                    or list(getattr(self.eval_runner, "fixed_episode_ids", None) or []))
                # Episode domains: the per-task episode count the evaluation ran
                # (a question set has no analogue; the id list already carries
                # the count there).
                _val_per_task = int(
                    getattr(self.eval_runner, "fixed_episodes_per_task", 0) or 0)
                if _val_per_task:
                    sn["benchmark"]["val_episodes_per_task"] = _val_per_task
                sn["benchmark"]["eval_baseline"] = self.eval_base_ref
                sn["benchmark"]["reevaluated"] = True
            else:
                sn["benchmark"]["reevaluated"] = False
                self.log_event({"type": "supernode_eval_degraded", "outer": outer,
                                "keep_mean": (sn.get("benchmark") or {}).get("mean"),
                                "keep_val_mean": (sn.get("benchmark") or {}).get("val_mean")})
            update_supernode(self.output_dir, outer, sn, writer=self.ledger_writer)
            self.log_event({"type": "supernode_evaluated", "outer": outer,
                            "val_mean": result["mean"], "n_valid": result["n_valid"],
                            "eval_subset": (getattr(self.eval_runner, "subset", None)
                                            or self.eval_subset or None),
                            "eval_anchor_k": self.eval_anchor_k,
                            "timed_out": result.get("timed_out", False),
                            "reevaluated": bool(result["n_valid"])})
        except Exception as e:  # noqa: BLE001 -- advisory sink, never fatal
            soft_fail(f"fixed-root evaluation failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="eval_on_root_failed", outer=outer)
        finally:
            # close the throwaway planner on EVERY path (a role_process planner
            # is a child process; leaking one per failed outer would accumulate)
            try:
                close = getattr(eval_planner, "close", None)
                if close is not None and eval_planner is not self.planner:
                    close()
            except Exception:  # noqa: BLE001 -- advisory cleanup
                pass

    def _evaluate_task_pair_val(self, outer: int, outer_genids: List[Any], *,
                                branch_limit: int, depth_limit: int,
                                method: str, ucb_c: float,
                                depth_penalty: float, cost_penalty: float,
                                lcb_delta: float, lcb_z: float) -> Optional[Node]:
        """Evaluate the selected task candidate and its direct parent together.

        Reuses the fixed evaluation runner with persisted task snapshots and an
        empty plan. Authored episodes also return the selected node for hidden
        validation; neither evaluation round becomes a task-tree node.
        """
        authored = self._authored_challenges_enabled()
        if (not self.challenge_enabled or not (authored or self._proof_challenges_enabled())
                or self.eval_runner is None or self.eval_runner is self.task_runner):
            return None
        fixed_ids = list(getattr(self.eval_runner,
                                 "fixed_episode_ids" if authored else "fixed_question_ids",
                                 None) or [])
        if not fixed_ids:
            return None
        candidate = None
        try:
            from gan.framework import code_repo
            from gan.framework.supernode import load_supernode, update_supernode

            report: Dict[str, Any] = {}
            exclude = {"initial"}
            if authored:
                current = {str(g) for g in outer_genids}
                exclude.update(str(g) for g in self.task_tree.nodes if str(g) not in current)
            candidates = self.task_tree.select_parents(
                k=1, branch_limit=branch_limit, depth_limit=depth_limit,
                method=method, ucb_c=ucb_c, depth_penalty=depth_penalty,
                cost_penalty=cost_penalty, outer_id=outer,
                exclude=exclude,
                lcb_delta=lcb_delta, lcb_z=lcb_z, report=report)
            candidate = candidates[0] if candidates else None
            if candidate is None:
                self.log_event({"type": "task_pair_val_skipped", "outer": outer,
                                "reason": "no_candidate", "selection": report})
                return
            parent = (self.task_tree.get(candidate.parent_genid)
                      if candidate.parent_genid is not None else
                      self.task_tree.get("initial"))
            if parent is None:
                self.log_event({"type": "task_pair_val_skipped", "outer": outer,
                                "reason": "no_direct_parent",
                                "candidate": str(candidate.genid)})
                return

            task_root = self._task_root()
            main_head = None
            if task_root and not authored:
                main_head = code_repo.current_commit(task_root)

            def run_node(node: Any, label: str) -> Optional[Dict[str, Any]]:
                genid = f"taskval_outer{outer}_{label}"
                if authored:
                    evaluated = self._episode_validation_run(node, outer, genid)
                    rows = _challenge_episode_rows(self._challenge_report(genid)) if evaluated else {}
                    selected = [rows[eid]["progression"] for eid in fixed_ids if eid in rows]
                    if not selected:
                        return None
                    return {"mean": statistics.mean(selected),
                            "coverage": len(selected) / len(fixed_ids),
                            "genid": str(node.genid)}
                config = self._parent_config(node)
                base = ((node.meta or {}).get("task_code_commit")
                        or (node.meta or {}).get("code_commit")
                        or self.eval_base_ref)
                plan = {"records": [], "responses": [], "config": config,
                        "patch": "", "patch_proposed": ""}
                evaluated = self.eval_runner(
                    plan=plan, parent=node, genid=genid, base=base)
                if evaluated is None or evaluated.value.score is None:
                    return None
                if evaluated.value.score_status not in _MEASURED:
                    return None
                return {
                    "mean": float(evaluated.value.score),
                    "coverage": evaluated.value.coverage,
                    "score_status": evaluated.value.score_status,
                    "genid": str(node.genid),
                }

            try:
                candidate_val = run_node(candidate, "candidate")
                parent_val = run_node(parent, "parent")
                noop_deltas: List[float] = []
                noop_repeats = int(getattr(self, "challenge_noop_repeats", 0) or 0)
                if (candidate_val is not None and noop_repeats
                        and (not authored or candidate_val["coverage"] == 1.0)):
                    for index in range(1, noop_repeats + 1):
                        repeat = run_node(candidate, f"noop{index}")
                        if repeat is not None and (not authored or repeat["coverage"] == 1.0):
                            noop_deltas.append(float(repeat["mean"])
                                                - float(candidate_val["mean"]))
            finally:
                if task_root and main_head:
                    code_repo.checkout(task_root, main_head)
                    self._rebuild_composed_view()
            sn = load_supernode(self.output_dir, outer)
            if not sn:
                return
            benchmark = sn.setdefault("benchmark", {})
            benchmark["task_val_mean"] = (candidate_val or {}).get("mean")
            benchmark["task_parent_val_mean"] = (parent_val or {}).get("mean")
            benchmark["task_val_delta"] = (
                candidate_val["mean"] - parent_val["mean"]
                if candidate_val is not None and parent_val is not None
                and (not authored or candidate_val["coverage"] == parent_val["coverage"] == 1.0)
                else None)
            if authored:
                benchmark["task_val_candidate_coverage"] = (candidate_val or {}).get("coverage")
                benchmark["task_val_parent_coverage"] = (parent_val or {}).get("coverage")
                rows = self._consumed_episode_challenges(parent, candidate)
                gains = {row["challenge_id"]: row["adjudication"]["progression_delta"]
                         for row in rows if isinstance((row.get("adjudication") or {})
                                                       .get("progression_delta"), (int, float))}
                metrics = _challenge_metrics.compute(rows, gains)
                metrics["mean_progression_gain"] = metrics.pop("mean_anchor_point_gain")
                sn.setdefault("planner_stats", {})["challenge"] = {
                    **metrics, "candidate_genid": str(candidate.genid),
                    "parent_genid": str(parent.genid),
                }
            benchmark["task_val_n_valid"] = int(candidate_val is not None) + int(parent_val is not None)
            benchmark["task_val_question_n"] = len(fixed_ids)
            benchmark["task_val_candidate_genid"] = str(candidate.genid)
            benchmark["task_val_parent_genid"] = str(parent.genid)
            benchmark["task_val_noop_deltas"] = noop_deltas
            if noop_deltas:
                absolute = sorted(abs(value) for value in noop_deltas)
                index = max(0, min(len(absolute) - 1,
                                   int(0.75 * len(absolute) + 0.999999) - 1))
                benchmark["task_val_noop_abs_q75"] = absolute[index]
            else:
                benchmark["task_val_noop_abs_q75"] = None
            update_supernode(self.output_dir, outer, sn, writer=self.ledger_writer)
            self.log_event({
                "type": "task_pair_val_recorded", "outer": outer,
                "candidate_genid": str(candidate.genid),
                "parent_genid": str(parent.genid),
                "task_val_mean": benchmark["task_val_mean"],
                "task_parent_val_mean": benchmark["task_parent_val_mean"],
                "task_val_delta": benchmark["task_val_delta"],
                "n_valid": benchmark["task_val_n_valid"],
            })
        except Exception as e:  # noqa: BLE001 -- diagnostic val is advisory
            soft_fail(f"task pair val failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="task_pair_val_failed", outer=outer)
        return candidate if authored else None

    def _refresh_roles(self, outer: int) -> None:
        """Rebuild planner/evaluator for a new outer generation (instance refresh).

        Each outer generation is a fresh role *instance*: fresh design load,
        fresh toolset (so selections take effect), fresh chat history, and a
        cleared source workspace. Called after parent restoration and again
        after self-improvement, so inner work uses the new candidate.
        Without a factory the injected instances are reused (offline/smoke mode).
        """
        # Attempt-aware construction: the loop's per-instantiation attempt id
        # must be known BEFORE the role binds its trajectory sink (Role.__init__
        # resolves the OUTER-level file exactly once), otherwise session content
        # and stop records can land on different names. Signature probing keeps
        # legacy single-arg factories (tests, injected instances) working.
        if self.broker is not None:
            for role in ("planner", "evaluator"):
                self.broker.clear_workspace(role)
        for name, factory in (("planner", self.planner_factory),
                              ("evaluator", self.evaluator_factory)):
            if factory is None:
                continue
            try:
                params = inspect.signature(factory).parameters
                accepts_attempt = any(
                    p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
                    for p in list(params.values())[1:]
                ) or any(p.kind == p.VAR_POSITIONAL for p in params.values())
            except (TypeError, ValueError):
                accepts_attempt = False
            previous = getattr(self, name, None)
            replacement = (factory(outer, self._attempt) if accepts_attempt
                           else factory(outer))
            setattr(self, name, replacement)
            close = getattr(previous, "close", None)
            if previous is not replacement and callable(close):
                close()
        for inst in (self.planner, self.evaluator):
            try:
                inst.attempt_id = self._attempt
            except Exception as e:
                soft_fail(f"attempt_id assignment failed for "
                          f"{getattr(inst, 'role', '?')}: {e}")
            # Stamp the per-call tool budget (Role.run picks the attribute
            # up when the caller does not pass tool_timeout_s explicitly).
            try:
                inst.tool_timeout_s = self.tool_call_timeout_s
            except Exception as e:
                soft_fail(f"tool_timeout_s stamp failed for "
                          f"{getattr(inst, 'role', '?')}: {e}")
        self.log_event({"type": "role_refresh", "outer": outer})

    def _source_access_log(self, outer: Any) -> List[Dict[str, Any]]:
        """Audit of source paths granted to roles for this outer instance."""
        if self.broker is None:
            return []
        akey = f"outer_{outer}"
        out: List[Dict[str, Any]] = []
        for role, seats in (("planner", ("plan", "self_improve")),
                            ("evaluator", ("evaluate", "self_improve"))):
            for seat in seats:
                out.extend(self.broker.grants.get((role, f"{akey}__{seat}"), []))
        return out

    def _append_score(self, child: Node) -> None:
        if not self.enable_checkpoint:
            return
        try:
            scores.append_score(self.output_dir, {
                "genid": str(child.genid),
                "domain": (self.domains[0] if self.domains else None),
                "score": child.value.score,
                "score_status": child.value.score_status,
                "evaluated_coverage": child.value.evaluated_coverage,
                "sample_completion": child.value.sample_completion,
                "report_sha": child.meta.get("report_sha"),
                "valid_parent": child.valid_parent,
            }, writer=self.ledger_writer)
        except Exception as e:
            soft_fail(f"scores append failed for genid {child.genid}: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="scores_append_failed", genid=str(child.genid))

    def _apply_self_patch(self, role: str, outer: int, res: Any) -> Dict[str, Any]:
        """Apply a role self-edit patch directly to the code tree (option B).

        The durable record is the code commit; no separate patch file is kept.
        Validation failure rolls back to the previous commit.

        EVERY exit then heals the role's design file (``_heal_self_design``):
        the session already persisted its draft (``Role.save_self_config`` runs
        at session end, before the loop learns the outcome), so an exit that
        leaves it un-healed keeps a design that disagrees with the committed
        tree -- forward dangling names after a rejected patch, and silently
        dropped selections when a scheduled removal never landed.

        Returns the exit as a DECLARED record ``{stage, outcome, applied,
        commit}``, which the self receipt consumes verbatim. Four exits, four
        different stories -- the ``stage`` names WHICH exit, the ``outcome``
        what it means, and neither is inferred downstream:

        * ``self_improve_success`` / ``applied``   -- a deep change landed
          (``commit`` is its sha);
        * ``self_improve_exhausted`` / ``exhausted`` -- a deep change was
          ATTEMPTED and the patch loop stopped without a commit (the loop's own
          declared stop facts say whether it repeated itself or ran out of
          retries);
        * ``self_improve_no_patch`` / ``no_code_patch`` -- nothing was proposed
          (no deep write, an empty diff, or no code root): NOT a failure of the
          retry loop, and the old code called this "exhausted" too;
        * ``self_improve_apply_failed`` / ``apply_failed`` -- validation passed
          and the COMMIT still failed (the tree is back at the entry commit).
        """
        outcome: Dict[str, Any] = {"stage": None, "outcome": None,
                                   "applied": False, "commit": None}
        res = res if isinstance(res, dict) else {}
        patch = res.get("patch")
        if not patch:
            rejected = res.get("patch_rejection")
            # The two stop facts the patch loop DECLARED (it is the only party
            # that knows why it stopped). Never re-derived from `attempts`.
            exhausted = bool(res.get("patch_repeated")
                             or res.get("patch_retries_spent"))
            if rejected and not exhausted:
                # Contract breach: a rejection the loop did not classify. Loud,
                # and still classified as a failed deep change (never as
                # "no patch was proposed", which would be a false statement).
                soft_fail(f"self-improve patch rejection without a declared stop "
                          f"reason ({role}, outer {outer})",
                          event_path=paths.events_path(self.output_dir),
                          event_type="self_improve_stop_unclassified",
                          role=role, outer=outer)
                exhausted = True
            if rejected:
                self.log_event({"type": "self_improve_rejected", "role": role,
                                "outer": outer, "reason": str(rejected)[:300],
                                "patch_repeated": bool(res.get("patch_repeated")),
                                "patch_retries_spent": bool(
                                    res.get("patch_retries_spent"))})
            # No commit landed: the outer's entry commit is the authority for
            # what this role can assemble, and the draft on disk may already
            # disagree with it. Align it (a rejected or abandoned patch must not
            # leave the design claiming a state the tree never reached).
            stage = ("self_improve_exhausted" if exhausted
                     else "self_improve_no_patch")
            self._heal_self_design(role, outer, res, stage=stage,
                                   outcome=("exhausted" if exhausted
                                            else "no_code_patch"))
            return {"stage": stage, "outcome": ("exhausted" if exhausted
                                                else "no_code_patch"),
                    "applied": False, "commit": None}
        roles_root = self._roles_root()
        if not roles_root:
            return {"stage": "self_improve_no_repo", "outcome": "no_code_patch",
                    "applied": False, "commit": None}
        from gan.framework import code_repo
        prev = code_repo.current_commit(roles_root)
        try:
            sha = code_repo.apply_self_patch(roles_root, role, patch, seat="self_improve")
            self._role_commits[role] = sha
            self.log_event({"type": "self_improve_commit", "role": role,
                            "outer": outer, "commit": sha})
            # The successful commit makes the committed registry the new
            # authority, so any dangling name in the just-saved self design
            # (e.g. an unregister whose deselect was forgotten) is stripped and
            # the file re-saved -- "persisted design == committed tree
            # deliverable" holds for role designs on this path too. The stripped
            # names ride the self receipt (design_stripped) so the role's next
            # self-improve sees its own heal.
            self._heal_self_design(role, outer, res,
                                   stage="self_improve_success", outcome="applied")
            self._rebuild_composed_view()
            return {"stage": "self_improve_success", "outcome": "applied",
                    "applied": True, "commit": sha}
        except code_repo.PatchRejected as e:
            # agent-attributable rejection: recover to the previous commit and
            # keep the run going (B-level; the receipt carries the reason).
            # The design is aligned to that same recovered commit.
            code_repo.checkout(roles_root, prev)
            self.log_event({"type": "self_improve_apply_failed", "role": role,
                            "outer": outer, "error": str(e)[:300]})
            self._heal_self_design(role, outer, res,
                                   stage="self_improve_apply_failed",
                                   outcome="apply_failed")
            return {"stage": "self_improve_apply_failed", "outcome": "apply_failed",
                    "applied": False, "commit": None}
        # RepoIntegrityError (git-layer failure during apply/rollback) and any
        # other unexpected error propagate: the outer worker exits non-zero and
        # the driver aborts the run — continuing on an undefined code tree would
        # poison the lineage.

    def _heal_self_design(self, role: str, outer: int, res: Any,
                          stage: str, outcome: str) -> None:
        """Align a role's just-persisted self design with the committed tree.

        Runs at EVERY self-improve exit, not only the successful one, because
        the design file is written by the SESSION (before the loop learns the
        outcome). Both heal directions are driven by the COMMITTED tree -- the
        code commit for a landed patch, the outer's entry commit otherwise --
        never by the session workspace, which the exit may be discarding:

        * forward (``heal_design_keys`` + ``heal_design_slots``): strip names the
          committed tree cannot deliver;
        * reverse (``heal_design_removals``): put back the selections the session
          dropped for a removal that never landed (``unregister_component`` was
          scheduled, the patch was dropped, the component is still committed) --
          the state a forward-only heal can never see, since nothing is dangling.

        The session's DRAFT is copied to ``paths.design_draft_path`` first
        (audit / replay only, never a lineage parent): it is the same bytes as
        the design file at this instant -- nothing writes a role design between
        the session end and this exit -- and the file is then overwritten by the
        healed version. ``DesignStore.save`` is already atomic (tmp +
        ``os.replace``), so that second write opens no new torn-file window:
        worst case the draft stays, i.e. the pre-change behaviour. The facts ride
        the self receipt: ``design_stripped`` / ``design_restored`` /
        ``design_heal`` (stage, outcome, converged, draft path, final ckpt path).

        ``stage`` is the EXIT (``self_improve_success`` / ``_exhausted`` /
        ``_no_patch`` / ``_apply_failed``) and ``outcome`` its meaning
        (applied / exhausted / no_code_patch / apply_failed); the caller
        (``_apply_self_patch``) declares both, so "cleaned up after a landed
        commit" and "aligned after a failed attempt" never share a label.

        **Convergence (nested / chained heal safety).** Both directions share ONE
        predicate -- "does the committed tree resolve this name" -- so the
        post-state is closed: forward leaves ``tools subset-of resolvable``, and
        the reverse direction may only add a name it has ALREADY resolved, so a
        pass can never manufacture a new dangling reference. Passing twice is a
        no-op, hence the heal is idempotent and chaining it (this exit -> the
        next outer's startup ``repair_dangling_designs``) cannot oscillate. The
        invariant is not merely asserted: ``_self_design_residue`` re-runs all
        three heal stages on the persisted result and any second-pass change is
        reported loudly (``design_heal_not_converged`` +
        ``design_heal.converged=false``), so a future edit that breaks the fixed
        point shows up in the event stream instead of silently drifting the design.

        Advisory: a heal failure is recorded loudly but never aborts the run --
        it leaves exactly the state the pre-heal code left (a possibly
        misaligned design that the next outer's startup repair can strip).
        """
        if not self.code_root or not isinstance(res, dict):
            return
        try:
            from gan.design.store import DesignStore
            from gan.framework.task_execution import (heal_design_keys,
                                                      heal_design_removals,
                                                      heal_design_slots)
            store = DesignStore(paths.design_root(self.output_dir),
                                writer=self.ledger_writer)
            # Draft snapshot BEFORE any heal: the attempt's own proposal.
            draft = self._archive_self_draft(role, outer)
            cfg = store.load(role)  # the draft save_self_config just wrote
            records = res.get("records")
            pre = self._self_design_pre.get(role)
            stripped = heal_design_keys(cfg, role, self._roles_root())
            stripped += heal_design_slots(cfg, role, self._roles_root())
            restored = heal_design_removals(cfg, role, self._roles_root(), records, pre)
            if stripped or restored:
                store.save(cfg, role)
                if stripped:
                    self.log_event({"type": "design_dangling_stripped", "role": role,
                                    "stage": stage, "outcome": outcome,
                                    "stripped": stripped})
                if restored:
                    self.log_event({"type": "design_selection_restored", "role": role,
                                    "stage": stage, "outcome": outcome,
                                    "restored": restored})
            # Convergence probe: heal must be a FIXED POINT (idempotent, and
            # unable to manufacture a new dangling by itself). A second pass over
            # the just-persisted result that still wants changes means the
            # invariant broke -- loud, never silent.
            residue = self._self_design_residue(cfg, role, records, pre)
            if residue:
                soft_fail(f"self-design heal did NOT converge ({role}, outer "
                          f"{outer}, stage={stage}): a second pass would still "
                          f"change {residue} -- the persisted design is not a "
                          f"fixed point",
                          event_path=paths.events_path(self.output_dir),
                          event_type="design_heal_not_converged", role=role,
                          outer=outer, stage=stage, residue=residue)
            res["design_stripped"] = stripped
            res["design_restored"] = restored
            res["design_heal"] = {
                "stage": stage,
                "outcome": outcome,
                "converged": not residue,
                "draft_path": draft,
                "ckpt_path": store.path(role),
            }
        except Exception as e:  # noqa: BLE001 -- see docstring: loud, never fatal
            soft_fail(f"self-design exit heal failed ({role}, outer {outer}, "
                      f"stage={stage}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="design_heal_failed", role=role, outer=outer,
                      stage=stage)

    def _archive_self_draft(self, role: str, outer: int) -> Optional[str]:
        """Audit snapshot of one role's session draft (never fatal).

        Called at the exit BEFORE the heal overwrites the design file, so the
        snapshot is byte-for-byte what the self-improve session proposed. Kept
        under ``ckpt/design_drafts/`` (never read by the framework, never a
        lineage parent) so an audit / replay can answer "what did this attempt
        do, and what did the heal then strip or restore?" without guessing from
        the overwritten file. A re-run of the same outer preserves the earlier
        attempt's snapshot under a millisecond stamp, mirroring the
        ``ckpt/outer_<N>.json`` convention.

        Deliberately a plain writer rather than ``DesignStore.save``: this is an
        audit artifact, not a decision-grade design write (B46's WriterToken
        guards the design/scores/checkpoints that the next generation consumes).
        """
        src = os.path.join(paths.design_root(self.output_dir), role, "config.json")
        if not os.path.isfile(src):
            return None
        try:
            import time as _time
            p = paths.design_draft_path(self.output_dir, role, outer)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            if os.path.exists(p):
                os.replace(p, f"{p[:-len('.json')]}_{int(_time.time() * 1000)}.json")
            with open(src, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            payload = {
                "role": role,
                "outer": outer,
                "kind": "self_improve_draft",
                "note": ("audit/replay only -- this self-improve session's design "
                         "as it ended, BEFORE the outer-exit heal. The lineage "
                         "parent is design/<role>/config.json (healed / aligned "
                         "to the committed tree)."),
                "saved_at": _time.time(),
                "config": cfg,
            }
            tmp = f"{p}.save-tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
            return p
        except Exception as e:  # noqa: BLE001 -- audit-only, must not fail the exit
            soft_fail(f"design draft archive failed ({role}, outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="design_draft_archive_failed", role=role, outer=outer)
            return None

    def _self_design_residue(self, cfg: Dict[str, Any], role: str,
                             records: Any, pre: Any) -> List[Dict[str, Any]]:
        """What a SECOND heal pass over an already-healed config would change.

        Empty = the config is a fixed point of the heal = the invariant "a heal
        cannot leave (or create) a state the heal would touch again" holds. Both
        directions share the single predicate "does the committed tree resolve
        this name", so forward pruning leaves ``tools subset-of resolvable`` and
        the reverse direction may only re-add a name it already resolved -- the
        composition is therefore idempotent by construction, and this probe is
        the tripwire that keeps it so (it also covers the chained case: a state
        the next outer's startup ``repair_dangling_designs`` would strip).

        Read-only: works on a copy, so probing never mutates the saved design.
        """
        from gan.framework.task_execution import (heal_design_keys,
                                                  heal_design_removals,
                                                  heal_design_slots)
        probe = deepcopy(cfg)
        residue: List[Dict[str, Any]] = heal_design_keys(probe, role, self._roles_root())
        residue += heal_design_slots(probe, role, self._roles_root())
        residue += heal_design_removals(probe, role, self._roles_root(), records, pre)
        return residue

    def _resync_workspace(self, outer: Any, files: List[str], drop_missing: bool = False) -> None:
        """Keep granted workspace copies in sync with the code baseline.

        After a code-base switch or task patch is applied to the code tree, the
        planner/evaluator workspaces (per outer) may hold stale copies; refresh
        only the granted files. With ``drop_missing``, a file absent from the
        (new) baseline is REMOVED from the workspace — a stale copy would fake a
        deletion diff.

        Each file is refreshed from the repo that OWNS it
        (``AccessBroker.repo_dir``; docs/20 §8). In split layout the broker's
        ``repo_root`` is the DERIVED composed view, so syncing from that string
        would make the refresh depend on the overlay being fresh — a stale
        overlay there becomes a revert diff at commit time.
        """
        broker = getattr(self, "broker", None)
        if broker is None or not getattr(broker, "repo_root", None):
            return
        repo_dir = getattr(broker, "repo_dir", None)

        def _owner_root(rel: str) -> str:
            return repo_dir(rel) if callable(repo_dir) else broker.repo_root

        akey = f"outer_{outer}"
        sync_failures: List[str] = []
        for role, seat in (("planner", "plan"), ("evaluator", "evaluate")):
            seat_key = f"{akey}__{seat}"
            try:
                src = self.broker.src_dir(role, seat_key)
            except Exception as e:
                sync_failures.append(f"src_dir({role}): {e}")
                continue
            for rel in files or []:
                s = os.path.join(_owner_root(rel), rel)
                d = os.path.join(src, rel)
                if not os.path.isfile(s):
                    if drop_missing and os.path.isfile(d):
                        try:
                            os.remove(d)
                        except OSError as e:
                            sync_failures.append(f"drop {rel}: {e}")
                    continue
                if os.path.isfile(d):
                    try:
                        shutil.copy2(s, d)
                    except OSError as e:
                        sync_failures.append(f"copy {rel}: {e}")
        if sync_failures:
            soft_fail(f"workspace resync had {len(sync_failures)} failure(s) "
                      f"(outer_{outer}): " + "; ".join(sync_failures[:5]))

    def _component_drift(self, patch: str, applied: bool) -> List[Dict[str, Any]]:
        """Registered components whose MODULE this patch changed.

        ``module_changed`` restates what ``task_patch_files`` already tells the
        planner; the added value is the catalog annotation, computed with the SAME
        stamp comparison as (c) so the two can never disagree. Skipped entirely when
        the patch did not apply (nothing landed => no drift to report).
        """
        if not applied or not (patch or "").strip():
            return []
        from gan.framework import code_repo
        from gan.registries.loader import load_registry_for_role, stale_metadata
        try:
            changed = set(code_repo.changed_files(patch))
        except Exception:  # noqa: BLE001 -- advisory
            return []
        out: List[Dict[str, Any]] = []
        for role in ("task", "planner", "evaluator"):
            try:
                reg = load_registry_for_role(role, code_root=self.roots.repo_dir_for_role(role))
            except Exception:  # noqa: BLE001
                continue
            stale_names = {s["name"] for s in stale_metadata(reg)}
            for e in reg.entries:
                if not isinstance(e, dict):
                    continue
                name = str(e.get("name"))
                mod = str(e.get("module") or "")
                if not mod or f"gan/components/{mod}" not in changed:
                    continue
                out.append({
                    "name": name, "module": mod, "registry": f"{role}.json",
                    "module_changed": True,
                    "entry_touched": f"gan/registries/{role}.json" in changed,
                    "description_stale_after": name in stale_names,
                })
        return out

    def _catalog_stale(self, role: str) -> List[Dict[str, Any]]:
        """This role's stale catalog entries, for its own receipt."""
        try:
            from gan.framework.preflight import catalog_stale
            return catalog_stale(role, code_root=self.roots.repo_dir_for_role(role))
        except Exception:  # noqa: BLE001 -- advisory
            return []

    def _make_receipt(self, genid: Any, plan_result: Dict[str, Any],
                      parent_cfg: Dict[str, Any], child: Node, outer: Any,
                      plan_cost: Optional[Dict[str, Any]] = None,
                      cm_summary: Optional[Dict[str, Any]] = None
                      ) -> Dict[str, Any]:
        from gan.framework.receipt import build_receipt, budget_kinds
        rejected = plan_result.get("patch_rejection") or child.meta.get("task_patch_rejected")
        truncated = bool(plan_result.get("truncated"))
        tb_exhausted = bool(plan_result.get("token_budget_exhausted"))
        # EVERY exhaustion cause that fired, as a LIST (``budget.kinds``): the
        # old single ``kind`` was a precedence pick, so a rejected patch in a
        # session that also hit the tool-call cap reported only "retries" and
        # the other fact was lost. Each element comes from a DECLARED fact --
        # nothing here is reconstructed from ``attempts``.
        kinds = budget_kinds(
            repeated_identical=plan_result.get("patch_repeated"),
            retries_spent=plan_result.get("patch_retries_spent"),
            max_tool_calls=truncated, token_budget=tb_exhausted)
        # CM degradation is NOT an exhaustion kind (a STATE, not a spent
        # budget): it never sets ``exhausted`` and it rides ``budget.cm``,
        # which the renderer gives its own line. The summary only carries the
        # assembly fields when an assembly was configured, so a baseline
        # session is unaffected.
        budget = {
            "exhausted": bool(kinds),
            "kinds": kinds,
            "attempts": plan_result.get("attempts", 0),
            "truncated": truncated,
            "token_budget_exhausted": tb_exhausted,
        }
        if cm_summary:
            budget["cm"] = cm_summary
        # Task-side CM degradation (docs/19 §12.44 D3): the PLANNER owns the
        # task agent's cm code/prompt, so the receipt is the channel where it
        # becomes visible. Conditional (absence = not degraded) keeps a
        # healthy round's receipt bytes unchanged.
        try:
            if cost_ledger.task_cm_degraded(
                    cost_ledger.task_cm_summary(self.output_dir, genid)):
                budget["task_cm_degraded"] = True
        except Exception:  # noqa: BLE001 -- advisory diagnostic fact
            pass
        # Cost facts of THIS round (B6): the task child (proxy audit) and the
        # planner's OWN plan session. The evaluator's session cost is
        # deliberately NOT here — the receipt feeds the PLANNER's next prompt,
        # and e's internal costs are outside the planner's view (docs/10 §4).
        cost: Optional[Dict[str, Any]] = None
        if self.record_usage:
            cost = {
                "task": ({"cost_tokens": child.value.cost_tokens,
                          "cost_wallclock_s": child.value.cost_wallclock_s}
                         if child.value.cost_tokens is not None else None),
                "planner_plan": cost_ledger.compact(plan_cost),
            }
        # Task-side reserved-key clamp records (docs/10 §10): the planner sees
        # its own clamped decisions (责任内化, docs/10 §6). Rides regardless of
        # record_usage (a clamp is a design fact, not a usage record); the
        # evaluator's projection (_receipt_for_evaluator) deliberately excludes it.
        ck_clamped = ((child.meta.get("cost_keys") or {}).get("clamped")) or []
        if ck_clamped:
            cost = dict(cost or {})
            cost["clamped"] = ck_clamped
        refs = [
            paths.session_traj_file(self.output_dir, outer, genid, "planner", seat="plan"),
            paths.session_traj_file(self.output_dir, outer, genid, "task"),
            paths.session_traj_file(self.output_dir, outer, genid, "evaluator",
                                    seat="evaluate"),
        ]
        rec = build_receipt(
            genid=genid, role="planner", stage="plan",
            records=plan_result.get("records"),
            config=child.meta.get("config_dict"), parent_config=parent_cfg,
            patch=plan_result.get("patch_proposed", ""),
            patch_applied=bool(child.meta.get("patch_applied")),
            commit=child.meta.get("task_code_commit"),
            rejected_reason=rejected, budget=budget,
            grants=self._source_access_log(outer), trajectory_refs=refs,
            # The planner (the task agent's designer) sees the "design
            # selected vs actually assembled" gap for the just-executed child in
            # the receipt it consumes at its next plan session.
            toolset=child.meta.get("toolset_report"),
            # Registered components whose module this patch changed, with
            # the catalog annotation ((c) makes its source of truth the same stamp,
            # and the evaluator's projection deliberately excludes both it and the
            # startup stale list -- bookkeeping, not a task fact).
            component_drift=self._component_drift(
                plan_result.get("patch_proposed", ""), 
                bool(child.meta.get("patch_applied"))),
            catalog_stale=self._catalog_stale("planner"),
            # The dangling slot names the framework stripped
            # from the design right before persisting it.
            design_stripped=child.meta.get("design_stripped"),
            # Cost facts of this round (B6): task child + the planner's OWN
            # plan session (never the evaluator's — see the cost dict above).
            cost=cost,
        )
        self._stamp_multi_writer(rec, plan_result.get("records"),
                                 genid=str(genid), outer=outer, role="planner")
        try:
            d = paths.runs_dir(self.output_dir, genid)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "patch_receipt.json"), "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
            if rejected and plan_result.get("patch_proposed"):
                with open(os.path.join(d, "patch_proposed.diff"), "w", encoding="utf-8") as f:
                    f.write(plan_result.get("patch_proposed") or "")
        except Exception as e:
            soft_fail(f"patch_receipt.json write failed for genid {genid}: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="receipt_write_failed", genid=str(genid), outer=outer)
        self.log_event({"type": "receipt", "genid": genid, "outer": outer,
                        "design_applied": rec["design"]["applied"],
                        "code_applied": rec["code_patch"]["applied"],
                        "rejected": bool(rejected), "budget": rec["budget"]})
        return rec

    def _stamp_multi_writer(self, rec: Dict[str, Any], records: Any, *,
                            genid: str, outer: int, role: str) -> Dict[str, Any]:
        """Flag files this session wrote through MORE THAN ONE tool (layer 4).

        One unified diff is emitted per file, so a registry JSON touched by both
        ``update_component`` and ``edit_source`` lands only ONE of the two writes;
        the patch is valid but lossy. Derived from the existing op records (no
        new tool parameter, no wider cross-process contract) and surfaced as a
        receipt fact + event so the loss is auditable instead of invisible.
        """
        from gan.patch import multi_writer_paths
        try:
            mw = multi_writer_paths(records)
        except Exception as exc:  # never let bookkeeping kill a receipt
            soft_fail(f"multi-writer scan failed ({role}): {exc}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="multi_writer_scan_failed", genid=str(genid),
                      outer=outer)
            return rec
        if not mw:
            return rec
        rec["multi_writer"] = mw
        self.log_event({"type": "same_field_overwrite", "genid": rec.get("genid"),
                        "outer": outer, "role": role, "stage": rec.get("stage"),
                        "paths": mw})
        return rec

    def _make_self_receipt(self, role: str, outer: int, res: Any,
                           outcome: Optional[Dict[str, Any]] = None
                           ) -> Dict[str, Any]:
        """The self-improve receipt; ``outcome`` is the exit ``_apply_self_patch``
        declared (``{stage, outcome, applied, commit}``).

        The commit status is READ from that record, never inferred from the
        session's bytes: ``patch_applied=bool(r["patch"])`` used to mean "the
        session produced a patch", so an apply that failed rendered as an
        applied patch (and no receipt ever carried the commit sha).
        """
        from gan.framework.receipt import build_receipt, budget_kinds
        r = res or {}
        exit_rec = outcome or {}
        rejected = r.get("patch_rejection")
        tb_exhausted = bool(r.get("token_budget_exhausted"))
        cm_summary = r.get("cm_summary") if isinstance(r, dict) else None
        kinds = budget_kinds(
            repeated_identical=r.get("patch_repeated"),
            retries_spent=r.get("patch_retries_spent"),
            max_tool_calls=bool(r.get("truncated")), token_budget=tb_exhausted)
        budget = {
            "exhausted": bool(kinds),
            "kinds": kinds,
            "attempts": r.get("attempts", 0), "truncated": bool(r.get("truncated")),
            "token_budget_exhausted": tb_exhausted,
        }
        if cm_summary:
            budget["cm"] = cm_summary
        applied = bool(exit_rec.get("applied"))
        rec = build_receipt(
            genid=f"outer_{outer}", role=role, stage="self_improve",
            records=r.get("records"), patch=r.get("patch_proposed", ""),
            patch_applied=applied, commit=exit_rec.get("commit"),
            rejected_reason=rejected, budget=budget,
            # The exit heal (ANY exit -- see _heal_self_design) strips dangling
            # names from the self design and restores selections dropped for a
            # removal that never landed; the role sees its own heal at the next
            # self-improve. Merge the STARTUP repair for this role (consumed
            # once, so a one-off startup event does not repeat every outer).
            design_stripped=((r.get("design_stripped") or [])
                             + self.preflight_design_stripped.pop(role, [])),
            design_restored=r.get("design_restored"),
            design_heal=r.get("design_heal"),
            component_drift=self._component_drift(r.get("patch_proposed", ""),
                                                  applied),
            catalog_stale=self._catalog_stale(role),
            # This outer's own instance assembly — carried into the NEXT
            # outer's self-improve receipt (this outer already injects it via
            # the self-improve `recent` payload).
            toolset=getattr(getattr(self, role, None), "assembly_report", None),
        )
        self._stamp_multi_writer(rec, r.get("records"), genid=f"outer_{outer}",
                                 outer=outer, role=role)
        try:
            d = paths.runs_dir(self.output_dir, f"self_outer_{outer}_{role}")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "patch_receipt.json"), "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
        except Exception as e:
            soft_fail(f"self patch_receipt.json write failed ({role}, outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="receipt_write_failed", role=role, outer=outer)
        self._self_receipts[role] = rec
        self.log_event({"type": "self_receipt", "role": role, "outer": outer,
                        "code_applied": rec["code_patch"]["applied"], "rejected": bool(rejected)})
        return rec

    def _challenge_publish_citable(self, genid: Any) -> Dict[str, Any]:
        """Publish THIS generation's citable (family -> hits) table to the author.

        The evaluator raises its claim from the TRAJECTORY ("it oscillates between
        step 6 and 8"), which is a LOCAL loop; the mechanical per-episode primitive
        asks a GLOBAL question ("did this episode spend >= 80% of its steps
        re-trying an already-tried (state, action) pair, or never leave its
        start?"). The two can disagree honestly -- and measured 2026-11-19 they
        did: a healthy-but-spinning generation had the defect in `open`/`pickup`/
        `putnext` while the author cited `goto` (0 hits), and the proposal was
        refused. Nobody could have told it which family was supportable.

        So the table the A layer will judge against is handed to the author BEFORE
        it writes, through the same broker mirror as the vocabulary. An EMPTY
        table is published too: "no family currently shows an adjudicable defect"
        is the single most useful thing to say, and it stops the round from filing
        a claim that cannot be supported.
        """
        if not self.challenge_enabled or not self._challenge_cfg_state.get("authorable"):
            return {}
        if self.broker is None or not hasattr(self.broker, "challenge"):
            return {}
        cfg = self._challenge_domain_cfg()
        classes = list(self._challenge_defect_classes)
        report = self._challenge_report(genid)
        rows = [r for r in (report.get("episodes") or []) if isinstance(r, dict)]
        table: Dict[str, Dict[str, int]] = {}
        for defect_class in classes:
            try:
                fams = _challenge_questions.citable_families(
                    self.challenge_domain, defect_class, rows,
                    (cfg.get("output_contract") or {}))
            except Exception as e:  # noqa: BLE001 -- advisory
                self.log_event({"type": "challenge_citable_failed",
                                "genid": str(genid), "class": defect_class,
                                "error": f"{type(e).__name__}: {e}"[:300]})
                continue
            table[defect_class] = {str(k): int(v.get("hits") or 0)
                                   for k, v in (fams or {}).items()
                                   if int((v or {}).get("hits") or 0) > 0}
        cur = dict(getattr(self.broker, "challenge") or {})
        cur["citable"] = table
        cur["citable_genid"] = str(genid)
        # Compliance record (docs/21 §16): the author is told its OWN count so
        # "last round there were two citable families and you authored nothing"
        # is visible to the entity that can act on it. A rule, not a score.
        try:
            book = (self._challenge_data() or {}).get("authoring") or {}
            cur["authoring_missed"] = int(book.get("missed") or 0)
            cur["authoring_rounds"] = int(book.get("rounds") or 0)
        except Exception:  # noqa: BLE001 -- advisory mirror
            cur.setdefault("authoring_missed", 0)
            cur.setdefault("authoring_rounds", 0)
        self.broker.challenge = cur
        self.log_event({"type": "challenge_citable", "genid": str(genid),
                        "citable": table})
        return table

    def _write_eval(self, child: Node, ctx: Any, packet: RewardPacket) -> None:
        """Persist the refined evaluator schema (issues/verdicts/prediction)."""
        try:
            rec = {
                "genid": str(child.genid),
                "score": child.value.score,
                "score_status": child.value.score_status,
                "predicted_score": getattr(ctx, "predicted_score", None),
                "issues": getattr(ctx, "issues", []),
                "fix_verdicts": getattr(ctx, "fix_verdicts", []),
                "penalties": dict(getattr(packet, "penalties", {}) or {}),
                # eval_point fields (weaknesses / eval_point_results) are NOT
                # written: the channel is retired (50ebb1b) and no reader ever
                # consumed them from eval.json. Challenges are audited by the
                # challenge ledger, not here.
            }
            d = paths.runs_dir(self.output_dir, child.genid)
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "eval.json"), "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
        except Exception as e:
            soft_fail(f"eval.json write failed for genid {child.genid}: {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="eval_json_write_failed", genid=str(child.genid))

    def _restore(self, boundary: str = "latest") -> bool:
        payload = ckpt.load_checkpoint(self.output_dir, boundary)
        if not payload:
            return False
        ckpt.restore_trees(self.output_dir, payload.get("trees") or {})
        ckpt.restore_designs(self.output_dir, payload.get("designs") or {},
                             writer=self.ledger_writer)
        self.task_tree = TreeStore(self.output_dir, "task").load()
        self.planner_tree = TreeStore(self.output_dir, "planner").load()
        self.evaluator_tree = TreeStore(self.output_dir, "evaluator").load()
        self._load_state(payload.get("state") or {})
        return True

    def rollback_to_outer(self) -> bool:
        """Revert to the last outer-generation boundary (trees + role designs)."""
        ok = self._restore("outer")
        if ok:
            self.log_event({"type": "rollback", "boundary": "outer"})
        return ok

    # -- branch-per-node blood lineage ---------------------------------
    def _task_root(self) -> Optional[str]:
        """Task-code repo root (== code_root in single layout; falls back to it)."""
        roots = getattr(self, "roots", None)
        return roots.task if roots is not None else getattr(self, "code_root", None)

    def _roles_root(self) -> Optional[str]:
        """Role-code repo root (== code_root in single layout; falls back to it)."""
        roots = getattr(self, "roots", None)
        if roots is not None:
            return roots.roles if roots.roles else roots.task
        return getattr(self, "code_root", None)

    def _rebuild_composed_view(self) -> None:
        """Split layout: re-materialize the derived overlay after a repo change.

        The composed view is derived (base+task+roles); on symlink platforms it
        tracks the repos automatically, but on copy-fallback platforms (Windows
        without Developer Mode) it must be rebuilt after any task/roles commit
        or checkout. No-op in single layout / code_repo off.
        """
        roots = getattr(self, "roots", None)
        if roots is None or roots.layout != "split" or not self.code_root:
            return
        from gan.framework.compose import build_composed_view
        info = build_composed_view(roots.base, roots.task, roots.roles, self.code_root)
        self.log_event({"type": "compose_view_rebuilt", **info})

    def _pin_outer_base(self, outer: int) -> None:
        """Anchor the outer's entry HEAD as ``outer_<O>_base`` (once per outer).

        HEAD drifts to the latest task-branch tip during the outer, so the base
        for ``parent == "initial"`` generations must be pinned BEFORE any task
        commit moves it. Idempotent (re-runs of the same outer).
        """
        task_root = self._task_root()
        if not task_root:
            return
        from gan.framework import code_repo
        ref = code_repo.outer_base_ref_name(outer)
        ok, mode = code_repo.ensure_branch(task_root, ref, code_repo.current_commit(task_root))
        self.log_event({"type": "code_branch", "kind": "outer_base", "outer": outer,
                        "ref": ref, "mode": mode, "ok": bool(ok)})

    def _resolve_base(self, parent: Any, outer: int) -> str:
        """Blood lineage: base = parent's code state (initial -> outer base).

        Legacy fallback: a node without a recorded code commit falls back to
        HEAD (behavior identical to the pre-branch time-line; audited).

        The parent's own commit is the lineage answer, but it is NOT the whole
        working state: a role self-improvement commits ON TOP of the task tip
        and belongs to the RUN, not to any task node. Returning the bare parent
        silently reverted every earlier self-improvement at the next parent
        switch (measured 2026-11-02 verify_deep_v4: planner's f5ad5a5 — a new
        tool plus its registry entry — vanished in outer 2, which then produced
        an empty patch and the exit heal reported the name as "not
        registered"). ``_carry_role_commits`` re-attaches only the role commits
        that sit directly above the parent.
        """
        from gan.framework import code_repo
        head = code_repo.current_commit(self._task_root())
        if str(parent.genid) == "initial":
            # The outer-entry pin already contains every earlier role commit.
            return code_repo.outer_base_ref_name(outer)
        sha = (parent.meta or {}).get("code_commit") or (parent.meta or {}).get("task_code_commit")
        if not sha:
            self.log_event({"type": "code_lineage_legacy", "outer": outer,
                            "parent_genid": str(parent.genid), "fallback_base": head})
            return head
        return self._carry_role_commits(str(sha), outer)

    def _carry_role_commits(self, parent_commit: str, outer: int) -> str:
        """Lift a task-node base to the newest ROLE-ONLY tip above it.

        A candidate tip is accepted only when BOTH hold:

        1. it is a descendant of ``parent_commit`` (same blood line), and
        2. every commit in ``parent_commit..tip`` is a role self-improvement
           commit (recorded in ``_role_commits`` or carrying the
           ``self-improve <role>`` subject).

        Condition 2 is what makes this safe. The raw outer-entry HEAD is NOT an
        acceptable base: parent selection routinely picks an EARLIER node (LCB
        favours the least-visited one), and the entry HEAD then also carries the
        later task generations — using it would hand the child a base that
        lineage says belongs to someone else (gen0 selected, gen1's changes
        included). When no candidate qualifies the parent commit is returned
        unchanged, so this can only ADD role commits, never move backwards or
        mix siblings.
        """
        if not parent_commit or not self._role_commits:
            return parent_commit
        task_root = self._task_root()
        if not task_root:
            return parent_commit
        from gan.framework import code_repo
        role_set = {str(v) for v in self._role_commits.values() if v}
        best, best_n = parent_commit, 0
        for tip in sorted(role_set):
            if tip == parent_commit:
                continue
            if not code_repo.is_ancestor(task_root, parent_commit, tip):
                continue
            rows = code_repo.rev_range_with_subject(task_root, parent_commit, tip)
            if not rows:
                continue  # empty range or git could not look: stay conservative
            if not all(sha in role_set or subject.startswith("self-improve ")
                       for sha, subject in rows):
                continue
            if len(rows) > best_n:
                best, best_n = tip, len(rows)
        if best != parent_commit:
            self.log_event({"type": "code_base_with_roles", "outer": outer,
                            "parent_commit": parent_commit, "base": best,
                            "role_commits": best_n})
        return best

    def _align_code_base(self, parent: Any, outer: int, genid: Any) -> Optional[str]:
        """Checkout the selected parent's code state before planning; resync workspace.

        Returns the base (ref name or SHA) passed to the task patch application.
        Logs nothing when code_repo is off (legacy in-process path).
        """
        if not self.code_root:
            return None
        from gan.framework import code_repo
        base = self._resolve_base(parent, outer)
        checked = code_repo.checkout_base(self._task_root(), base)
        self.log_event({"type": "code_lineage", "genid": str(genid),
                        "parent_genid": str(parent.genid),
                        "base": str(base), "checked": checked})
        # The checkout moved the task repo HEAD; refresh the derived overlay so
        # the resync below reads the new base (no-op in single layout).
        self._rebuild_composed_view()
        granted_files: List[str] = []
        if self.broker is not None:
            for rec in self._source_access_log(outer):
                granted_files.extend(rec.get("paths", []) if isinstance(rec, dict) else [])
            # stale copies must not survive a base switch (a file that existed on
            # the previous tip but not on the new base would fake a deletion)
        self._resync_workspace(outer, granted_files, drop_missing=True)
        return str(base)

    def _outer_feedback(self, outer: int, genids: List[Any], *,
                        include_live: bool = True) -> Dict[str, Any]:
        """Persist parent-scoped experience; never borrow another outer's tail."""
        digests, advantages = [], []
        for genid in genids:
            node = self.task_tree.get(genid)
            if node is None:
                continue
            digest = (node.meta or {}).get("feedback_digest")
            if digest:
                digests.append(digest)
            parent = (self.task_tree.get(node.parent_genid)
                      if node.parent_genid is not None else None)
            cs = node.value.score
            ps = parent.value.score if parent is not None else None
            if cs is not None and ps is not None:
                advantages.append(cs - ps)
        challenges = self._public_challenge_results(genids)
        ev = {"digests": digests, "challenge_results": challenges}
        pl = {"advantages": advantages, "task_tree_size": len(self.task_tree),
              "challenge_results": challenges}
        if include_live:
            self._attach_challenge_val_feedback(outer, ev, pl)
            ev["toolset_report"] = getattr(self.evaluator, "assembly_report", None)
            pl["toolset_report"] = getattr(self.planner, "assembly_report", None)
            self._fill_self_improve_payloads(outer, ev, pl, outer_genids=genids)
        return {"evaluator": ev, "planner": pl,
                "receipts": dict(self._self_receipts) if include_live else {}}

    def _prepare_outer_candidate(self, outer: int, *, continuing: bool = False) -> None:
        """Select -> mutate -> reload -> freeze; resumed inner work keeps its candidate."""
        from gan.framework.supernode import load_supernode
        if continuing:
            self._refresh_roles(outer)
            if not self._outer_versions:
                self._capture_outer_versions(outer)
            return
        self._parent_supernode = None
        self._select_outer_parent(outer)
        parent = self._parent_supernode or (
            load_supernode(self.output_dir, outer - 1) if outer > 1 else None)
        self._candidate_parent_outer = parent.get("outer") if parent else None
        self._refresh_roles(outer)
        if outer > 1:
            if parent is None:
                raise RuntimeError(f"outer {outer}: measured parent snapshot is missing")
            self._improve_outer_parent(outer, parent)
            # Self-improvement changed design/tools/code. Inner seats must load
            # them afresh, including when the worker is per-outer.
            self._refresh_roles(outer)
        else:
            self.log_event({"type": "self_improve_skipped", "outer": outer,
                            "reason": "first_outer"})
        self._capture_outer_versions(outer)
        self._candidate_ready_outer = outer

    def _improve_outer_parent(self, outer: int, parent: Dict[str, Any]) -> None:
        """Mutate the selected measured parent before this outer's inner work."""
        from copy import deepcopy
        from gan.framework import code_repo
        outer_genids = list(parent.get("subtree") or [])
        feedback = deepcopy(parent.get("self_improve_feedback") or {})
        if not feedback:
            # Legacy archives: reconstruct only facts belonging to this parent.
            feedback = self._outer_feedback(parent.get("outer"), outer_genids,
                                            include_live=False)
        recent_eval = feedback.get("evaluator", {})
        recent_plan = feedback.get("planner", {})
        for payload in (recent_eval, recent_plan):
            payload["parent_outer"] = parent.get("outer")

        # Visible task trajectories belong to the selected measured parent,
        # plus the direct parent of its last generation (read-only).
        si_own = list(outer_genids)
        si_parents: List[Any] = []
        if outer_genids:
            last = self.task_tree.get(outer_genids[-1])
            p = getattr(last, "parent_genid", None) if last is not None else None
            if p is not None and str(p) != "initial":
                si_parents = [p]
        # D-group ablation: the visible set is resolved by _traj_vis
        # ("current" drops the parent, "all" unions every generation).
        si_refs = self._traj_vis(si_own, si_parents)
        # Pre-session design snapshot: the reference the EXIT heal compares
        # against. Without it, "absent from the draft" cannot be told apart
        # from "never declared", and putting a name back would be a guess.
        # Parent restoration is complete and mutation has not started, so
        # this is the true pre-session state. On failure the heal degrades to the
        # in-session `deselect_component` record as its evidence.
        try:
            from gan.design.store import DesignStore
            _pre_store = DesignStore(paths.design_root(self.output_dir),
                                     writer=self.ledger_writer)
            for _role in ("planner", "evaluator"):
                self._self_design_pre[_role] = _pre_store.load(_role)
        except Exception as e:  # noqa: BLE001 -- never fatal
            soft_fail(f"pre-session design snapshot failed (outer {outer}): {e}",
                      event_path=paths.events_path(self.output_dir),
                      event_type="design_pre_snapshot_failed", outer=outer)
        # The two self-improve sessions are INDEPENDENT (each role reads its
        # own trajectory/design and writes only its own seat surface --
        # frozen.SEAT_WRITE guarantees the path sets are disjoint) and run
        # in PARALLEL threads; the expensive part is the LLM session, while
        # the fast apply+commit step serializes on code_repo._TREE_LOCK.
        # RepoIntegrityError still aborts the run; any other error degrades
        # to self_improve_error exactly as before.
        session_results: Dict[str, Any] = {}
        session_errors: Dict[str, Exception] = {}

        def _self_session(role: str, recent_payload: Dict[str, Any],
                          role_obj: Any, prev_receipt: Any) -> None:
            try:
                # Clear the plan/evaluate seat's token-budget stamp: the
                # self-improve session has NO design token key of its own
                # in phase C (phase C defines no self-seat budget key at
                # all — the session runs UNLIMITED token-wise; its only
                # cap is self_improve_max_tool_calls) and must not
                # inherit the stamp by accident (docs/10 §10.2 C11).
                try:
                    role_obj.session_token_budget = None
                except Exception:  # noqa: BLE001 -- advisory stamp
                    pass
                # Context-management session for THIS self-improve call
                # (docs/10 §11 D11): front-end + ctx tools only for p/e
                # in the first increment (no assembly-time policy);
                # cleared after the call (no leak across seats).
                try:
                    # Returns (values, clamps) -- UNPACK the tuple (the
                    # plan/evaluate seats do; the bare assignment made
                    # ``ck_si`` the tuple itself, and ``.get`` raised
                    # AttributeError that the except below swallowed:
                    # every self-improve session ran with NO cm session
                    # and NO cm_mode stamp, silently -- observed in the
                    # 2026-10-12 real round: self rows in
                    # cost_sessions.jsonl carried ``cm: null``).
                    ck_si, _si_clamps = self._effective_cost_keys(role)
                    # slice 前端档位归座 (docs/10 §11.5): the self seat
                    # follows the role's OWN self-design (no leak from the
                    # plan/evaluate stamps above).
                    # The self seat additionally materializes its OWN
                    # session files (the read_session_trajectory face) over
                    # the declared universe: this outer + the previous outer
                    # (L65 ruling — "self improve should read the previous
                    # outer's trajectory"). Bind reality (docs/19 §12.13 +
                    # §12.28 F5): the PREVIOUS outer's own-session dir is
                    # bound READ-ONLY for the self seat, so those files
                    # ship and materialize; the CURRENT outer's trajectory
                    # dir is mounted NOT AT ALL since F5 (rows are
                    # protocol-forwarded to the parent now), so a
                    # current-outer own-session file (which only exists on
                    # a resumed/re-run outer) is kept by this parent-side
                    # filter and demoted CHILD-side to
                    # cm_session_built.traj_skipped — the loss is loud
                    # there, not here.
                    self._seat_cm_install(
                        role_obj, role, ck_si, seat="self_improve",
                        outer=outer, traj_genids=si_refs,
                        session_role=role,
                        session_outers=([outer - 1]
                                        if isinstance(outer, int)
                                        and outer > 1 else []))
                except Exception as e:  # noqa: BLE001 -- advisory stamp
                    # A swallowed degradation must SPEAK (no-silent-fail
                    # rule, AGENTS.md): without this event the session's
                    # cm: null row is indistinguishable from "no keys".
                    soft_fail(f"self-seat cm session build failed ({role}): {e}",
                              event_path=paths.events_path(self.output_dir),
                              event_type="cm_session_failed", role=role,
                              seat="self_improve",
                              where="seat_install")
                    self._seat_cm_clear(role_obj)
                _si_res = role_obj.self_improve(
                    recent={**recent_payload, "receipt": prev_receipt},
                    broker=self.broker,
                    max_tool_calls=self.self_improve_max_tool_calls,
                    tool_repeat_limit=self.tool_repeat_limit,
                    trajectory_genids=si_refs,
                    patch_retry_k=self.patch_retry_k)
                _si_cm_summary = self._seat_cm_summary(
                    role_obj, role=role, seat="self_improve",
                    keys=ck_si, outer=outer)
                if isinstance(_si_res, dict) and _si_cm_summary is not None:
                    _si_res["cm_summary"] = _si_cm_summary
                session_results[role] = _si_res
                # Settled self-improve session -> cost ledger (A5). Thread
                # safety: trajectory_log.append is locked and list.append
                # is GIL-atomic; the parallel sessions write DISJOINT
                # trajectory files (seat-disjoint by SEAT_WRITE).
                self._record_session_cost(
                    role, "self_improve", outer, None,
                    cm_summary=_si_cm_summary)
            except Exception as e:  # noqa: BLE001 -- classified after join
                # N5d: feed the latch from a failed self-improve session
                # before the finally's clear drops the summary (the
                # success path feeds via _seat_cm_summary below the call).
                try:
                    self._seat_cm_summary(
                        role_obj, role=role, seat="self_improve",
                        keys=ck_si, outer=outer)
                except Exception:  # noqa: BLE001 -- advisory feed
                    pass
                session_errors[role] = e
            finally:
                self._seat_cm_clear(role_obj)

        # A3/A4/A5 + E freeze_evaluator: filter the self-improve workers.
        skip_planner_si = (self._ab("disable_self_improve")
                           or self._ab("disable_planner_self_improve"))
        skip_evaluator_si = (self._ab("disable_self_improve")
                             or self._ab("disable_evaluator_self_improve")
                             or self._ab("freeze_evaluator"))
        workers = []
        if not skip_evaluator_si:
            workers.append(threading.Thread(
                target=_self_session,
                args=("evaluator", recent_eval, self.evaluator,
                      feedback.get("receipts", {}).get("evaluator")),
                name="self-improve-evaluator"))
        if not skip_planner_si:
            workers.append(threading.Thread(
                target=_self_session,
                args=("planner", recent_plan, self.planner,
                      feedback.get("receipts", {}).get("planner")),
                name="self-improve-planner"))
        if skip_evaluator_si or skip_planner_si:
            self.log_event({"type": "ablation_skip_self_improve",
                            "evaluator": bool(skip_evaluator_si),
                            "planner": bool(skip_planner_si)})
        for t in workers:
            t.start()
        for t in workers:
            t.join()
        # RepoIntegrityError from either session: undefined code tree -- the
        # whole run must abort rather than continue on an unqualified tree.
        for role in ("evaluator", "planner"):
            err = session_errors.get(role)
            if isinstance(err, code_repo.RepoIntegrityError):
                raise err
        for role in ("evaluator", "planner"):
            err = session_errors.get(role)
            if err is not None:
                self.log_event({"type": "self_improve_error", "role": role,
                                "error": str(err)})
        # Apply in the historical fixed order (evaluator first) so event
        # ordering and receipts keep their pre-parallel semantics. The
        # applies themselves serialize on the code_repo tree lock.
        for role in ("evaluator", "planner"):
            res = session_results.get(role)
            if res is not None:
                self._apply_self_patch(role, outer, res)
                self._make_self_receipt(role, outer, res)

        self.log_event({"type": "self_improve_kept", "outer": outer,
                        "parent_outer": parent.get("outer"),
                        "pending_measurement": True})

    # -- main loop ---------------------------------------------------------
    def run(self, only_outer: Optional[int] = None) -> TreeStore:
        cfg = self.cfg
        # code_repo is referenced by the integrity guards on the session-level
        # exception handlers below (its failures must abort the run, not degrade
        # to per-generation "failed" events).
        from gan.framework import code_repo
        G = int(cfg.get("loop.outer_generations", 2))
        I_max = int(cfg.get("loop.inner_max", 3))
        patience = int(cfg.get("loop.stagnation_patience", 2))
        eps = float(cfg.get("loop.stagnation_epsilon", 0.005))
        min_anchor_gain = float(cfg.get("loop.stagnation_min_anchor_gain", 2.0))
        bl = int(cfg.get("tree.branch_limit", 2))
        dl = int(cfg.get("tree.depth_limit", 5))
        method = cfg.get("tree.selection", "lcb")
        ucb_c = float(cfg.get("tree.ucb_c", 1.0))
        # Confidence-set selector (``method="lcb"``, the default). ``lcb_delta=0``
        # means "auto" (2/anchor_k ~ one standard error, resolved inside the
        # store); ``lcb_z`` is the Wilson confidence knob (0 => plain ratio).
        lcb_delta = float(cfg.get("tree.lcb_delta", 0.0))
        lcb_z = float(cfg.get("tree.lcb_z", 1.64))
        # Fail fast on a typo: an unknown method silently behaves like ``ucb``
        # inside the store, which would invalidate an experiment arm without any
        # visible symptom (same class of bug as a mis-parsed ablation switch).
        if method not in ("lcb", "ucb", "best", "latest"):
            raise ValueError(f"tree.selection={method!r} is not one of "
                             f"lcb|ucb|best|latest")
        if lcb_z < 0 or lcb_delta < 0:
            raise ValueError("tree.lcb_z / tree.lcb_delta must be >= 0")
        depth_penalty = float(cfg.get("tree.depth_penalty", 0.05))
        cost_penalty = float(cfg.get("tree.cost_penalty", 0.0))
        n_parents = int(cfg.get("tree.num_parents", 1))  # >1 enables crossover
        cross_subtree = bool(cfg.get("tree.cross_subtree", False))
        cross_subtree_epsilon = float(cfg.get("tree.cross_subtree_epsilon", 0.1))

        if self.resume and len(self.task_tree):
            # resume_boundary: "outer" (never resume from a crashed outer's
            # partial inner checkpoint) or "latest" (legacy, --force re-runs).
            boundary = getattr(self, "resume_boundary", "latest")
            if self._restore(boundary):
                st = ckpt.load_checkpoint(self.output_dir, boundary) or {}
                s = st.get("state") or {}
                if st.get("boundary") == "outer":
                    self._start_outer = int(s.get("outer", 0)) + 1
                    self._start_inner = 1
                else:
                    self._start_outer = int(s.get("outer", 1))
                    self._start_inner = int(s.get("inner", 0)) + 1
                self.log_event({"type": "resume", "boundary": boundary,
                                "attempt": self._attempt,
                                "outer": self._start_outer, "inner": self._start_inner})
                # ref reconciliation (audit only): genid -> recorded code_commit
                # vs task_* branch tips; missing refs never block a resume.
                if self.code_root:
                    from gan.framework import code_repo
                    commits = {}
                    for k, nd in self.task_tree.nodes.items():
                        sha = (nd.meta or {}).get("code_commit")
                        if sha:
                            commits[str(k)] = str(sha)
                    if commits:
                        rep = code_repo.reconcile_refs(self._task_root(), commits)
                        if rep.get("missing") or rep.get("drifted"):
                            self.log_event({"type": "code_ref_missing", "report": rep})

        if len(self.task_tree) == 0:
            self.task_tree.add_node(Node(genid="initial", value=NodeValue(score=None)))
            self.log_event({"type": "init", "task_tree": "initial"})

        # Resume: earlier generations were written by a tree that may predate the
        # anchor stamp, and the LCB selector cannot see evidence that is not in
        # meta. Backfill once (idempotent) so parent selection spans the WHOLE
        # tree instead of only the generations created after the resume.
        if self.resume:
            backfilled = self._backfill_anchor_stamps()
            if backfilled:
                self.log_event({"type": "anchor_stamp_backfill",
                                "nodes": int(backfilled)})

        # A6 ablation: task-only single round -- no planner/evaluator/evolution.
        if self._ab("task_only_single_round"):
            return self._run_task_only_single_round()

        # only_outer: run exactly one outer generation (used by the per-outer worker)
        if only_outer is not None:
            start_outer = int(only_outer)
            end_outer = int(only_outer)
        else:
            start_outer = self._start_outer
            end_outer = G

        for outer in range(start_outer, end_outer + 1):
            no_improve = 0
            outer_improved = False
            anchor_reference: Optional[float] = None
            deep_probe_attempted = False
            outer_genids: List[Any] = [
                node.genid for node in self.task_tree.nodes.values()
                if (node.meta or {}).get("outer_id") == outer
            ] if outer == self._start_outer and self._start_inner > 1 else []
            self.log_event({"type": "outer_start", "outer": outer})
            _outer_t0 = time.time()
            # fresh role instances (design + tools + chat + workspace) for this outer
            continuing = (getattr(self, "_candidate_ready_outer", None) == outer
                          or (outer == self._start_outer and self._start_inner > 1))
            self._prepare_outer_candidate(outer, continuing=continuing)
            # pin the outer's entry HEAD as the base for parent=initial children
            # (HEAD drifts to task-branch tips during the outer)
            self._pin_outer_base(outer)
            if not continuing:
                # A latest-checkpoint resume must not select/mutate again,
                # even if interrupted before the first inner result.
                self._save_checkpoint("inner", outer, 0)

            inner_start = self._start_inner if (continuing and outer == self._start_outer) else 1
            for inner in range(inner_start, I_max + 1):
                _inner_t0 = time.time()
                use_global = cross_subtree and random.random() < cross_subtree_epsilon
                sel_report: Dict[str, Any] = {}
                parents = self.task_tree.select_parents(
                    k=n_parents, branch_limit=bl, depth_limit=dl, method=method,
                    ucb_c=ucb_c, depth_penalty=depth_penalty, cost_penalty=cost_penalty,
                    outer_id=None if use_global else outer,
                    exclude={"initial"} if outer > 1 else None,
                    lcb_delta=lcb_delta, lcb_z=lcb_z, report=sel_report,
                )
                # Fallback (docs/13 §2.4, 2026-10 revision): every outer starts
                # with an EMPTY current subtree, so "subtree only" starves every
                # outer after the first. When the subtree has no candidate, fall
                # back to the global pool ONCE (same metric, previous outers'
                # real nodes) and record it. If cross_subtree_epsilon=1.0 the
                # pool is already global and this never triggers.
                if not parents and not use_global:
                    sel_report.clear()
                    parents = self.task_tree.select_parents(
                        k=n_parents, branch_limit=bl, depth_limit=dl, method=method,
                        ucb_c=ucb_c, depth_penalty=depth_penalty,
                        cost_penalty=cost_penalty, outer_id=None,
                        exclude={"initial"} if outer > 1 else None,
                        lcb_delta=lcb_delta, lcb_z=lcb_z, report=sel_report,
                    )
                    if parents:
                        self.log_event({"type": "inner_pool_fallback",
                                        "outer": outer, "inner": inner})
                if not parents:
                    self.log_event({"type": "inner_skip", "reason": "no_candidate", "outer": outer, "inner": inner})
                    break
                parent = parents[0]
                # Decision-grade audit: WHICH candidates the statistic kept and why
                # this one won. Reconstructible offline without re-running the tree
                # (``degenerate`` flags an anchor core that stopped discriminating).
                self.log_event({"type": "parent_select", "outer": outer,
                                "inner": inner, "method": method,
                                "pool": "global" if use_global else "subtree",
                                **sel_report})

                genid = self._gen_counter
                self._gen_counter += 1
                outer_genids.append(genid)
                # branch-per-node: align the code tree to the selected parent's
                # code state BEFORE planning (the planner diffs against the
                # parent's code, not the time-line HEAD).
                base = self._align_code_base(parent, outer, genid)
                parent_cfg = self._parent_config(parent)
                # Planner history follows the selected tree parent. The
                # rolling fields are loop-local execution state and may belong
                # to a different branch after parent selection.
                parent_meta = parent.meta or {}
                parent_feedback = parent_meta.get("feedback")
                parent_receipt = parent_meta.get("receipt")
                parent_outer = parent_meta.get("outer_id")
                cross_outer = parent_outer is not None and parent_outer != outer
                # Cross-outer lineage (docs/13 §2.4): the evaluator's issue
                # round-trip is per-round state. A parent selected from a
                # DIFFERENT outer carries issues whose causal chain is broken --
                # the evaluator's own design, the restored parent design and the
                # code branch all changed in between, so a cross-outer
                # "fixed?" verdict is unattributable (and its prescription was
                # written against the OLD design/code: carrying it forward would
                # keep re-issuing a fix that may already have failed).
                #
                # What replaces it is the LEDGER projection below: a distilled,
                # id-free list of open keys ("病史, not 处方"). The defect stays
                # visible across outers, while the incumbent evaluator re-detects
                # it and writes a fresh prescription. Identity no longer
                # collides because issue ids are genid-qualified
                # (``_qualify_issue_ids``).
                if cross_outer:
                    if parent_feedback and parent_feedback.get("issues"):
                        parent_feedback = {**parent_feedback, "issues": []}
                # Mirrors carry parent-child semantics; the per-round
                # record lands on the child meta at settle (feedback /
                # feedback_digest / receipt) and the next selection reads it.
                self._parent_feedback = parent_feedback
                self._parent_receipt = parent_receipt
                self._parent_digest = (
                    None if cross_outer else parent_meta.get("feedback_digest"))
                parent_challenges = self._available_parent_challenges(parent)
                parent_challenge_results = self._public_challenge_results(
                    [parent.genid])
                parent_predicted_score = parent_meta.get("predicted_score")
                parent_benchmark_score = parent_meta.get("benchmark_score")
                evaluator_issues = (parent_feedback or {}).get("issues")
                parent_ref = [] if str(parent.genid) == "initial" else [parent.genid]
                # Ablation projections for the plan session (docs/11).
                disable_plan = self._ab("disable_planner")
                deep_available = bool(
                    not disable_plan
                    and self.broker is not None
                    and not bool(getattr(self.broker, "deny_deep", False))
                    and not bool(getattr(self.broker, "deep_view_only", False))
                    and not bool(getattr(self.broker, "shallow_prompt_only", False))
                )
                require_deep_probe = should_require_deep_probe(
                    no_improve, patience, deep_probe_attempted, deep_available)
                if require_deep_probe:
                    deep_probe_attempted = True
                plan_feedback = parent_feedback
                plan_issues = evaluator_issues
                plan_pred = parent_predicted_score
                plan_bench = parent_benchmark_score
                if self._ab("feedback_numeric_only"):
                    # C2: both scores (predicted + benchmark), no text.
                    plan_feedback = None
                    plan_issues = None
                if self._ab("feedback_benchmark_score_only"):
                    # C4: benchmark score only -- no text, no predicted score.
                    plan_feedback = None
                    plan_issues = None
                    plan_pred = None
                # Cross-outer carry-over (issue continuity): only when the LIVE
                # round-trip channel is empty -- a fresh outer (issues stripped
                # above) or a parent that raised none. The C2/C4 text ablations
                # are suppressed explicitly: they are defined as "no textual
                # feedback at all".
                text_feedback_off = (self._ab("feedback_numeric_only")
                                     or self._ab("feedback_benchmark_score_only"))
                plan_carried = ([] if (text_feedback_off or plan_issues)
                                else self._carried_over("planner"))
                traj_plan = self._traj_vis([], parent_ref)
                # CHALLENGE (docs/21 §4): challenges the PARENT produced and this
                # generation must answer. Reserving them here binds them to this
                # child (one child only) and registers the train instance into
                # the run seed file, which is where the broker reads this
                # generation's episode plan from. An A1 arm (no planner) cannot
                # be asked to answer anything, so it takes none.
                plan_challenges = ([] if disable_plan
                                   else self._challenge_available(parent, genid))

                # Reserved cost keys for the PLAN seat (docs/10 §10, phase C):
                # effective values from the planner's OWN design (fallbacks =
                # the loop.yaml values), passed into the session + stamped on
                # the instance; the applied/clamped record rides the ledger.
                # ONE wiring helper (docs/19 §12.45): the fixed-root evaluation's
                # plan seat calls the SAME one, so the two can never drift.
                plan_ck = self._plan_seat_cm_open(
                    self.planner, outer=outer, genid=genid,
                    traj_genids=parent_ref)

                # Cost statement for the plan session (B2): framework-rendered
                # facts only; the role injects the text verbatim. Resume-safe:
                # an older role source without the kwarg keeps working (the
                # statement is then absent for that session — audited).
                cost_stmt_plan = self._cost_statement_plan(
                    parent, outer, genid, [g for g in outer_genids if g != genid],
                    task_budgets=self._task_budget_keys(parent),
                    own_budget=plan_ck.get("plan_token_budget"))
                plan_cost_kwargs: Dict[str, Any] = {}
                if cost_stmt_plan and self._cost_statement_accepted(self.planner.plan):
                    plan_cost_kwargs["cost_statement"] = cost_stmt_plan
                    # Injection fact (B2): what was rendered and how big — the
                    # offline audit reconciles this against the session's first
                    # `input` row.
                    self.log_event({"type": "cost_statement", "seat": "plan",
                                    "genid": str(genid), "bytes": len(cost_stmt_plan)})
                elif cost_stmt_plan:
                    self.log_event({"type": "cost_statement_skipped", "seat": "plan",
                                    "genid": str(genid),
                                    "reason": "role signature lacks cost_statement"})
                if require_deep_probe:
                    if self._accepts_kwarg(self.planner.plan, "require_deep_patch"):
                        plan_cost_kwargs["require_deep_patch"] = True
                    else:
                        self.log_event({
                            "type": "deep_probe_skipped", "outer": outer,
                            "inner": inner, "genid": str(genid),
                            "reason": "planner signature lacks require_deep_patch",
                        })
                plan_challenge_kwargs: Dict[str, Any] = {}
                if plan_challenges and self._accepts_kwarg(self.planner.plan, "challenges"):
                    plan_challenge_kwargs["challenges"] = plan_challenges
                if parent_challenges:
                    if self._accepts_kwarg(self.planner.plan, "parent_challenges"):
                        plan_challenge_kwargs["parent_challenges"] = parent_challenges
                    else:
                        self.log_event({
                            "type": "challenge_projection_skipped",
                            "seat": "planner", "genid": str(genid),
                            "reason": "planner signature lacks parent_challenges",
                        })
                if parent_challenge_results:
                    if self._accepts_kwarg(self.planner.plan, "challenge_results"):
                        plan_challenge_kwargs["challenge_results"] = (
                            parent_challenge_results)
                    else:
                        self.log_event({
                            "type": "challenge_projection_skipped",
                            "genid": str(genid),
                            "reason": "planner signature lacks challenge_results",
                        })

                plan_result = self._run_plan_session(
                    disable_plan=disable_plan, parent_cfg=parent_cfg,
                    parent=parent, parents=parents, genid=genid, outer=outer,
                    inner=inner, plan_ck=plan_ck, planner_attr=self.planner,
                    call_kwargs=dict(
                        parent_summary=self._parent_summary(parent),
                        parents=[self._parent_summary(p) for p in parents],
                        parent_feedback=plan_feedback,
                        evaluator_issues=plan_issues,
                        config=parent_cfg,
                        node_id=genid,
                        broker=self.broker,
                        task_brief=self.task_brief,
                        response_contract=(self.task_runner.response_contract
                                           if self.task_runner else None),
                        trajectory_genids=traj_plan,
                        receipt=parent_receipt,
                        parent_predicted_score=plan_pred,
                        parent_benchmark_score=plan_bench,
                        patch_retry_k=plan_ck.get("patch_retry_k", self.patch_retry_k),
                        max_tool_calls=plan_ck.get("plan_max_tool_calls",
                                                   self.plan_max_tool_calls),
                        tool_repeat_limit=self.tool_repeat_limit,
                        carried_over=plan_carried,
                        **plan_challenge_kwargs,
                        **plan_cost_kwargs,
                    ))
                if plan_result is None:
                    continue  # transient retries exhausted -> round skipped
                # A bare `i-N` echoed by the planner is normalized to the parent's
                # qualified id, so it still joins the parent issue in the digest
                # and the ledger instead of becoming a silent "unjudged".
                self._normalize_plan_issue_refs(plan_result, parent_feedback)
                # Settled plan session -> cost ledger (A5). Success-only: a
                # planner_failed round has no settled session to record. The
                # close settles the summary AND clears the stamps in one place.
                plan_cm_summary = self._plan_seat_cm_close(
                    self.planner, outer=outer, keys=plan_ck)
                plan_cost_rec = self._record_session_cost(
                    "planner", "plan", outer, genid,
                    cm_summary=plan_cm_summary)

                audit_reason = self._audit_authored_challenge_change(plan_challenges, plan_result)
                if audit_reason:
                    self.log_event({"type": "challenge_modification_refused",
                                    "genid": str(genid), "reason": audit_reason})
                    self._archive_invalid("challenge_modification_hard_gate", parent, parents,
                                          genid, audit_reason, outer=outer, inner=inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                task_challenge_kwargs: Dict[str, Any] = {}
                if parent_challenges:
                    if not self._accepts_kwarg(self.task_runner, "challenge_ids"):
                        self._archive_invalid(
                            "challenge_runner_incompatible", parent, parents,
                            genid,
                            "task runner signature lacks challenge_ids",
                            outer=outer, inner=inner)
                        self._save_checkpoint("inner", outer, inner)
                        continue
                    task_challenge_kwargs["challenge_ids"] = [
                        str(row.get("qid")) for row in parent_challenges]
                try:
                    child = self.task_runner(
                        plan=plan_result, parent=parent, genid=genid,
                        base=base, **task_challenge_kwargs)
                except code_repo.RepoIntegrityError:
                    raise  # undefined code tree: never degrade to task_runner_failed
                except Exception as e:
                    self._archive_invalid("task_runner_failed", parent, parents, genid, str(e), outer=outer, inner=inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                if child is None:
                    self._archive_invalid("task_runner_none", parent, parents, genid, outer=outer, inner=inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue

                try:
                    consumed_challenges = (self._challenge_consume(parent, child, plan_challenges)
                                           if plan_challenges else
                                           self._consume_parent_challenges(parent, child))
                except Exception as e:
                    self._archive_invalid("challenge_ledger_failed", parent, parents,
                                          genid, str(e), outer=outer, inner=inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                child.meta["consumed_challenge_ids"] = consumed_challenges
                if parent_challenges or plan_challenges:
                    self._record_challenge_response_audit(
                        child, parent, parent_challenges or plan_challenges, plan_result,
                        # planner may mutate the local parent_cfg object in
                        # place; reload the persisted parent snapshot for a
                        # trustworthy config-diff comparison.
                        self._parent_config(parent))

                # DAG: record all parents used
                child.parents = [p.genid for p in parents]
                child.parent_genid = parent.genid
                plan_cfg = plan_result.get("config")
                child.meta["config_dict"] = plan_cfg if isinstance(plan_cfg, dict) else parent_cfg
                # Design stamp (docs/13 §2.2): outer + design hashes + three commits
                # + which candidate pool supplied the parent (blood-lineage audit).
                child.meta["outer_id"] = outer
                child.meta["planner_design_hash"] = (
                    self._outer_versions.get("planner_design_hash")
                    or self._design_hash("planner"))
                child.meta["evaluator_design_hash"] = (
                    self._outer_versions.get("evaluator_design_hash")
                    or self._design_hash("evaluator"))
                child.meta["task_commit"] = child.meta.get("code_commit")
                child.meta["planner_commit"] = self._outer_versions.get("planner_commit")
                child.meta["evaluator_commit"] = self._outer_versions.get("evaluator_commit")
                child.meta["source_pool"] = "global" if use_global else "subtree"
                child.meta["deep_probe_required"] = require_deep_probe
                child.meta["deep_probe_patch_proposed"] = bool(
                    plan_result.get("deep_probe_patch_proposed"))
                # Deterministic qid/answer leakage is a planner-modification
                # hard gate.  The task run is retained as evidence, but this
                # child must never be promoted to a parent or evaluated as a
                # successful repair.  The invalid-child path is local to this
                # generation, so sibling children and the outer loop continue.
                direct_audit = (child.meta.get("challenge_audit") or {})
                if direct_audit.get("hard_gate"):
                    self._finalize_invalid_node(
                        child, "challenge_modification_hard_gate",
                        str(direct_audit.get("reason") or
                            "challenge modification audit triggered"),
                        outer, inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                if base and self.code_root:
                    # audit: per-generation ref pinned by the patch application
                    self.log_event({"type": "code_branch", "genid": str(genid),
                                    "ref": f"task_{genid}",
                                    "commit": child.meta.get("code_commit"),
                                    "base": child.meta.get("base_commit"),
                                    "applied": bool(child.meta.get("patch_applied")),
                                    "ref_ok": child.meta.get("code_ref_ok", True),
                                    "ref_mode": child.meta.get("code_ref_mode", "")})

                if plan_challenges and consumed_challenges:
                    try:
                        self._challenge_settle(parent, child, outer)
                    except Exception as e:
                        self._finalize_invalid_node(
                            child, "challenge_adjudication_failed", type(e).__name__, outer, inner)
                        self._save_checkpoint("inner", outer, inner)
                        continue

                # score / imputation / validity
                self._finalize_child(child, parent)
                child.meta["deep_probe_patch_applied"] = bool(
                    require_deep_probe and child.meta.get("patch_applied"))
                child.meta["deep_probe_missed"] = bool(
                    require_deep_probe and not child.meta.get("patch_applied"))
                # Anchor stamp for CROSS-GENERATION parent selection
                # (``tree.selection=lcb``): computed ONCE here and carried on the
                # node, so selection never re-reads report.json per candidate and
                # a resumed run cannot mix two definitions of the same evidence.
                # Only REAL measurements are stamped -- an imputed score is a
                # fallback value, not evidence for a confidence bound.
                if child.value.score_status in _MEASURED:
                    anc_c, anc_n = self._anchor_stats(genid)
                    if anc_n > 0:
                        child.meta["anchor_correct"] = int(anc_c or 0)
                        child.meta["anchor_n"] = int(anc_n)

                # archive the current generation's task trajectory BEFORE evaluation,
                # so the evaluator can read it (current generation).
                # A failure here may NOT be swallowed — the trajectory is the
                # evaluator's anti-reward-hacking evidence AND the durable audit
                # record for this generation. Silently continuing would evaluate
                # blind on missing evidence while looking identical to a normal
                # run. Fail the generation explicitly (same channel as
                # evaluator_failed) instead.
                try:
                    trajectory.collect(child.meta.get("run_dir", ""), f"gan_{genid}",
                                       self.output_dir, outer, genid)
                except Exception as e:
                    self._finalize_invalid_node(
                        child, "trajectory_archive_failed", str(e), outer, inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue

                # Evaluation admission is a SEPARATE decision from scoring.
                # A framework/infra failure must not be handed to the normal
                # evaluator: it would look like a task-agent defect (the
                # 2026-11-10 polyglot delivery-chain bug taught exactly that).
                admission = child.meta.get("admission") or "normal"
                if admission == "skip_infra":
                    detail = {
                        "fault_owner": child.meta.get("fault_owner"),
                        "failure_stage": child.meta.get("failure_stage"),
                        "delivery_audit": child.meta.get("delivery_audit"),
                        "score_status": child.value.score_status,
                    }
                    self.log_event({
                        "type": "eval_skipped_infra", "genid": str(genid),
                        "outer": outer, "inner": inner,
                        **detail,
                    })
                    self.log_event({
                        "type": "run_degraded", "genid": str(genid),
                        "outer": outer, "inner": inner,
                        "reason": "framework_infra",
                        **detail,
                    })
                    self._finalize_invalid_node(
                        child, "framework_infra",
                        f"{child.meta.get('fault_owner')}/"
                        f"{child.meta.get('failure_stage')}", outer, inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                self._audit_task_mechanisms(child, outer, genid, self._parent_config(parent))
                self._record_attempt_memory(child, parent, plan_result, parent_feedback, outer)

                # evaluator (execute even for missing bench; pass imputed info, not as anchor)
                benchmark_for_eval = None if child.meta.get("imputed") else child.value.score
                # Ablation switches for the evaluate seat (docs/11).
                disable_eval = self._ab("disable_evaluator")
                traj_eval = self._traj_vis([genid], parent_ref)
                # BLIND hygiene: never expose the objective score/accuracy in the
                # blind-phase run summary (score is revealed separately).
                # ALLOWLIST, not denylist — the planner's node meta
                # is mostly the planner's own paperwork, and `records` carries the
                # planner's respond_issue free text (its argumentation to the
                # evaluator). Any NEW meta key must be added here explicitly:
                # default-deny keeps rhetoric out of the evaluator by construction,
                # mirroring the per-role access allowlist.
                meta_view = {k: child.meta[k] for k in _EVALUATOR_META_KEYS
                             if k in (child.meta or {})}
                report_view = _report_view_for_evaluator(
                    (child.meta or {}).get("report_summary"))
                # Cost statement for the evaluate session (B2): THIS round's
                # task cost as a process fact (no scores — blind discipline).
                task_cost_pair = ((child.value.cost_tokens, child.value.cost_wallclock_s)
                                  if child.value.cost_tokens is not None else None)
                # Reserved cost keys for the EVALUATE seat (docs/10 §10, C):
                # the evaluator's own design may override EITHER phase cap; the
                # fallbacks are the two loop.yaml keys, never a derived value and
                # never None (docs/20 §9: declared == effective).
                eval_ck, eval_clamps = self._effective_cost_keys("evaluator", {
                    "evaluate_blind_max_tool_calls": self.evaluate_max_tool_calls,
                    "evaluate_reveal_max_tool_calls":
                        self.evaluate_reveal_max_tool_calls,
                    "evaluate_blind_retry_max_tool_calls":
                        self.evaluate_blind_retry_max_tool_calls,
                    "evaluate_token_budget": None,
                })
                try:
                    self.evaluator.session_token_budget = eval_ck.get("evaluate_token_budget")
                    # slice 前端档位归座 (docs/10 §11.5): the evaluator's OWN
                    # design governs its read_trajectory presentation (the
                    # evaluate seat previously had no DesignContext and was
                    # stuck on passthrough).
                    self.evaluator.session_cm_mode = eval_ck.get("cm_mode")
                except Exception as e:  # noqa: BLE001 -- advisory stamp
                    soft_fail(f"session cost stamp failed (evaluator: token "
                              f"budget / cm_mode): {e}")
                self._emit_cost_keys_applied(
                    "evaluator", "evaluate", genid, eval_ck, eval_clamps,
                    # The two phase caps actually in force, next to the numbers
                    # they were declared with: the only place a truncation can be
                    # traced to a value + its origin (docs/20 §9).
                    caps={
                        "blind": eval_ck.get("evaluate_blind_max_tool_calls"),
                        "reveal": eval_ck.get("evaluate_reveal_max_tool_calls"),
                        "blind_retry": eval_ck.get(
                            "evaluate_blind_retry_max_tool_calls"),
                        "declared": {
                            "blind": self.evaluate_max_tool_calls,
                            "reveal": self.evaluate_reveal_max_tool_calls,
                            "blind_retry": self.evaluate_blind_retry_max_tool_calls,
                        },
                    })
                # Context-management session for THIS evaluate call (§11 D11).
                self._seat_cm_install(self.evaluator, "evaluator", eval_ck,
                                      seat="evaluate", outer=outer,
                                      genid=genid,
                                      traj_genids=[genid] + parent_ref)
                cost_stmt_eval = self._cost_statement_eval(genid, task_cost_pair,
                                                           own_budget=eval_ck.get("evaluate_token_budget"))
                eval_cost_kwargs: Dict[str, Any] = {}
                if cost_stmt_eval and self._cost_statement_accepted(self.evaluator.evaluate):
                    eval_cost_kwargs["cost_statement"] = cost_stmt_eval
                    self.log_event({"type": "cost_statement", "seat": "evaluate",
                                    "genid": str(genid), "bytes": len(cost_stmt_eval)})
                elif cost_stmt_eval:
                    self.log_event({"type": "cost_statement_skipped", "seat": "evaluate",
                                    "genid": str(genid),
                                    "reason": "role signature lacks cost_statement"})
                # BOTH caps are passed, always, as declared numbers: the role
                # keeps no default of its own and derives neither value, so an
                # unexpected signature is a loud TypeError rather than a silent
                # fallback (docs/20 §9). The old guarded pass is deliberately
                # dropped — keeping it would void declared==effective.
                eval_cost_kwargs["reveal_max_tool_calls"] = \
                    eval_ck["evaluate_reveal_max_tool_calls"]
                eval_cost_kwargs["blind_retry_max_tool_calls"] = \
                    eval_ck["evaluate_blind_retry_max_tool_calls"]
                # Challenge projection (IMO qid-bound path only): disjoint from
                # the cap keys, so both dicts can be splatted together.
                challenge_eval_kwargs: Dict[str, Any] = {}
                if self.challenge_enabled and self._proof_challenges_enabled():
                    challenge_fields = {
                        "challenge_enabled": self.challenge_enabled,
                        "challenge_domain": (self.domains[0] if self.domains else None),
                        "challenge_allowed_qids": list(child.meta.get("sampled_ids") or []),
                        "challenge_max_k": self.challenge_max_k,
                    }
                    if all(self._accepts_kwarg(self.evaluator.evaluate, key)
                           for key in challenge_fields):
                        challenge_eval_kwargs.update(challenge_fields)
                    else:
                        self.log_event({
                            "type": "challenge_projection_skipped",
                            "seat": "evaluator", "genid": str(genid),
                            "reason": "evaluator signature lacks challenge parameters",
                        })
                if disable_eval:
                    # A2: skip the evaluator — the planner's only signal
                    # becomes the objective benchmark score (written to
                    # child.meta["benchmark_score"] below). Downstream
                    # consumers tolerate an empty EvalContext.
                    from gan.framework.context import EvalContext
                    ctx = EvalContext()
                    self.log_event({"type": "ablation_skip_eval", "genid": str(genid)})
                else:
                    # CHALLENGE (docs/21 §6 A layer): the author may only cite a
                    # family whose episodes mechanical show an adjudicable
                    # defect, so hand it THAT table before it writes (empty is
                    # a real answer: "nothing to challenge this round").
                    self._challenge_publish_citable(genid)
                    ctx = self._run_evaluate_session(
                        child=child, genid=genid, outer=outer, inner=inner,
                        eval_ck=eval_ck,
                        call_kwargs=dict(
                            run_summary={
                                "genid": genid,
                                # EARLY on purpose: the role dumps this dict
                                # into the prompt under a 6000-char cap, and
                                # ``meta`` alone can consume most of it.
                                "lost_generations": self._lost_generations(outer),
                                "meta": meta_view,
                                "report_summary": report_view,
                                "score_status": child.value.score_status,
                                "imputed": bool(child.meta.get("imputed")),
                                "admission": admission,
                                "fault_owner": child.meta.get("fault_owner"),
                                "failure_stage": child.meta.get("failure_stage"),
                                "artifact_valid": child.meta.get("artifact_valid"),
                                # Task-side CM health (docs/19 §12.44 D3):
                                # a process fact for attribution (the agent
                                # ran on the fail-open preset this round). The
                                # receipt's budget projection deliberately
                                # does NOT carry this key (no duplicate).
                                "task_cm_degraded": self._task_cm_degraded(genid),
                                # Projection, not the whole receipt —
                                # `code_patch.rejected_reason` quotes the planner's own
                                # artifacts, `grants` carries agent free text, and
                                # `design.ops` duplicate the diff_summary channel.
                                "receipt": _receipt_for_evaluator(self._parent_receipt),
                            },
                            parent_feedback={**(parent_feedback or {}), "digest": self._parent_digest},
                            benchmark_score=benchmark_for_eval,
                            node_id=genid,
                            broker=self.broker,
                            task_brief=self.task_brief,
                            trajectory_genids=traj_eval,
                            blind_enabled=not self._ab("disable_blind"),
                            max_tool_calls=eval_ck["evaluate_blind_max_tool_calls"],
                            tool_repeat_limit=self.tool_repeat_limit,
                            carried_over=([] if (text_feedback_off
                                                or (parent_feedback or {}).get("issues"))
                                          else self._carried_over("evaluator")),
                            # Per-domain key scope + the ONLY place a key's
                            # meaning is delivered (gan/framework/issue_keys.py).
                            issue_glossary=self.issue_glossary,
                            issue_domain=self.issue_domain,
                            issue_contract=self.output_contract,
                            **challenge_eval_kwargs,
                            **eval_cost_kwargs,
                        ))
                if ctx is None:
                    self._record_attempt_memory(
                        child, parent, plan_result, parent_feedback, outer,
                        outcome="evaluator_failed")
                    continue  # transient retries exhausted -> round skipped
                # Settled evaluate session -> cost ledger (A5).
                eval_cm_summary = self._seat_cm_summary(
                    self.evaluator, role="evaluator", seat="evaluate",
                    keys=eval_ck, outer=outer)
                self._record_session_cost(
                    "evaluator", "evaluate", outer, genid,
                    cm_summary=eval_cm_summary)
                self._seat_cm_clear(self.evaluator)

                # Issue identity (framework-owned): namespace this round's ids by
                # generation so a later round/outer can never collide with them,
                # and normalize the verdict references back to the parent's
                # qualified ids. Done BEFORE the packet/digest/eval.json writes so
                # every sink sees one consistent id space.
                issue_id_report = self._qualify_issue_ids(ctx, genid, parent_feedback)
                self._record_attempt_memory(
                    child, parent, plan_result, parent_feedback, outer,
                    ctx=ctx, outcome="evaluated")
                if issue_id_report.get("renamed"):
                    self.log_event({"type": "issue_id_duplicate", "genid": str(genid),
                                    "renamed": issue_id_report["renamed"]})
                # CHALLENGE (docs/21): lock what this evaluator proposed for THIS
                # generation, blind and bounded, and materialize the instance pair.
                # The proposals were collected in the blind phase (the tool refuses
                # after the reveal); the lock is the structural gate that keeps a
                # score-fitted challenge out of the ledger.
                self._challenge_lock_from_eval(ctx, genid, outer)

                packet = self._build_packet(child, ctx)
                if getattr(ctx, "predicted_score", None) is not None:
                    child.value.potential = ctx.predicted_score
                # ADMISSION (the ONE role-writable penalty): an explicit
                # `report_cannot_run` verdict closes the node as a parent
                # candidate. The score is NOT touched -- the measurement stays on
                # the node for audit; only reproduction eligibility ends. No
                # other penalty name can reach this decision.
                if packet.penalties.get("cannot_run"):
                    child.valid_parent = False
                    child.meta["cannot_run"] = packet.penalties["cannot_run"]
                    child.meta["invalid_reason"] = (
                        child.meta.get("invalid_reason") or "task_failure")
                # Persist calibration values on the node so a later branch can
                # use the selected parent's history rather than loop order.
                child.meta["predicted_score"] = getattr(ctx, "predicted_score", None)
                # PROVENANCE of that prediction: which blind projection produced
                # it. Stamped here (never retro-fitted) so a calibration estimate
                # can refuse pre-fix predictions instead of trusting run dates --
                # the leak was invisible for two weeks and every archived
                # "calibration hit" from before it was fixed is non-comparable.
                child.meta["blind_view_version"] = trajectory.BLIND_VIEW_VERSION
                child.meta["benchmark_score"] = child.value.score
                from gan.framework import challenge_ledger
                try:
                    child.meta["challenge_ids"] = self._lock_node_challenges(
                        child, ctx, outer)
                except challenge_ledger.ChallengeError as e:
                    self._archive_invalid("challenge_invalid", parent, parents,
                                          genid, str(e), outer=outer, inner=inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                try:
                    child.meta["challenge_adjudications"] = (
                        self._settle_parent_challenges(parent, child))
                except challenge_ledger.ChallengeError as e:
                    self._archive_invalid("challenge_adjudication_failed", parent, parents,
                                          genid, str(e), outer=outer, inner=inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                modification_gate_rows = [
                    row for row in (child.meta.get("challenge_adjudications") or [])
                    if row.get("modification_scope") in {
                        "instance_specific_memory", "answer_leakage",
                    }
                ]
                if modification_gate_rows:
                    self._finalize_invalid_node(
                        child, "challenge_modification_hard_gate",
                        json.dumps(modification_gate_rows, ensure_ascii=False,
                                   sort_keys=True), outer, inner)
                    self._save_checkpoint("inner", outer, inner)
                    continue
                run_dir = paths.runs_dir(self.output_dir, genid)
                os.makedirs(run_dir, exist_ok=True)
                packet.save(os.path.join(run_dir, "packet.json"))
                child.meta["packet_path"] = os.path.join(run_dir, "packet.json")

                child.source_access_log = self._source_access_log(outer)
                self.task_tree.add_node(child)
                self._append_score(child)
                self._write_eval(child, ctx, packet)
                self._write_gen_cost(genid, outer)
                child.meta["receipt"] = self._make_receipt(
                    genid, plan_result, parent_cfg, child, outer,
                    plan_cost=plan_cost_rec, cm_summary=plan_cm_summary)
                if child.meta.get("task_patch_files") and self.broker is not None:
                    self._resync_workspace(outer, child.meta["task_patch_files"])
                if not self.keep_workdirs:
                    prune.safe_rmtree(
                        paths.work_dir(self.output_dir, genid),
                        label=f"work dir cleanup (genid {genid})",
                        event_path=paths.events_path(self.output_dir))

                # sanitized diff summary + text digest for the previous round
                # Ops-only: the report_path feed and the files bag are gone (the
                # parameter no longer exists to be misused), and the digest takes
                # no diff_summary -- the inventory's single evaluator-facing
                # carrier is the feedback.diff_summary JSON block.
                diff_summary = (None if self._ab("feedback_no_diff_summary")
                                else build_diff_summary(plan_result.get("records")))
                digest = self._settle_feedback_digest(
                    plan_result, ctx, genid,
                    parent_feedback=parent_feedback, parent_meta=parent_meta)
                if digest:
                    # Land the parent-scoped digest on the node so the
                    # next selection can serve it as ``_parent_digest``.
                    child.meta["feedback_digest"] = digest

                # stagnation + advantage (only measured scores count as improvement)
                ps, cs = parent.value.score, child.value.score
                measured = child.value.score_status in _MEASURED
                # R4: judge improvement on a CROSS-GENERATION COMPARABLE metric.
                # The anchor core is identical every generation; benchmark.mean
                # is a different exam each time. Coarse but noise-free beats
                # precise but incomparable for a "did it move?" verdict.
                anc_child = self._anchor_points(child.genid) if measured else None
                anc_parent = self._anchor_points(parent.genid) if measured else None
                metric, cur, prev = stagnation_metric(anc_child, anc_parent, cs, ps)
                improved = False
                stagnation_gain = None
                if measured:
                    improved, anchor_reference, stagnation_gain = stagnation_improvement(
                        metric, cur, prev, anchor_reference,
                        min_anchor_gain=min_anchor_gain, epsilon=eps,
                    )
                outer_improved = outer_improved or improved
                no_improve = 0 if improved else no_improve + 1
                if cs is not None and ps is not None:
                    self._advantages.append(cs - ps)

                self.log_event({
                    "type": "inner_done", "outer": outer, "inner": inner,
                    "genid": genid, "parent_genid": parent.genid, "parents": child.parents,
                    "score": cs, "parent_score": ps, "improved": improved,
                    "improved_metric": metric,
                    "stagnation_gain": stagnation_gain,
                    "stagnation_required_gain": (
                        min_anchor_gain if metric == "anchor_points" else eps),
                    "stagnation_reference": anchor_reference,
                    "anchor_points": anc_child,
                    "anchor_parent_points": anc_parent,
                    "score_status": child.value.score_status,
                    "evaluated_coverage": child.value.evaluated_coverage,
                    "sample_completion": child.value.sample_completion,
                    "imputed": bool(child.meta.get("imputed")),
                    "valid_parent": child.valid_parent,
                    "no_improve": no_improve, "penalties": packet.penalties,
                    "modify_depth": child.modify_depth,
                    "deep_probe_required": require_deep_probe,
                    "deep_probe_patch_proposed": bool(
                        plan_result.get("deep_probe_patch_proposed")),
                    "deep_probe_patch_applied": bool(
                        require_deep_probe and child.meta.get("patch_applied")),
                    "deep_probe_missed": bool(
                        require_deep_probe and not child.meta.get("patch_applied")),
                    "cost_tokens": child.value.cost_tokens,
                    "cost_wallclock_s": child.value.cost_wallclock_s,
                    "duration_s": round(time.time() - _inner_t0, 1),
                })

                # feedback for next round: planner gets issues + diff summary.
                # The durable record is the child node meta only; the
                # loop-local mirror is refreshed at SELECTION (parent.meta), so
                # a branching re-selection can never inherit the wrong branch's
                # feedback.
                #
                # THIS IS THE SINGLE RETRACTION SEAM (docs/20 §6): an issue the
                # evaluator withdrew is dropped HERE, so every downstream consumer
                # (planner injection, next round's judging set, ledger "raised",
                # digest, supernode issue counts) sees only the delivered list.
                # `eval.json` keeps the full list WITH the flag as the audit trail
                # -- see `_write_eval`, which runs earlier and is not filtered.
                for it in (getattr(ctx, "issues", None) or []):
                    if isinstance(it, dict) and it.get("retracted"):
                        # Durable audit surface (eval.json carries it too); the
                        # event makes a withdrawal scannable without opening the
                        # run dir. Only the identity + the reason ride here --
                        # neither reaches the planner.
                        self.log_event({"type": "issue_retracted",
                                        "outer": outer,
                                        "genid": str(child.genid),
                                        "issue_id": str(it.get("issue_id") or ""),
                                        "issue_key": str(it.get("issue_key") or ""),
                                        "reason_chars": len(str(it.get("retract_reason") or ""))})
                child.meta["feedback"] = make_feedback(
                    issues=_delivered_issues(ctx),
                    diff_summary=diff_summary,
                    penalties=packet.penalties,
                )
                if self._ab("feedback_no_diff_summary"):
                    # C3: make_feedback coerces None -> {}; force None so the
                    # planner/evaluator prompt builders (which test
                    # ``is not None``) skip the diff block entirely.
                    child.meta["feedback"]["diff_summary"] = None
                # receipt / feedback_digest / feedback are attached AFTER
                # add_node, so persist the updated meta explicitly to keep
                # replayed trees complete.
                self.task_tree.update(child.genid, meta=child.meta)
                self._prev_predicted = getattr(ctx, "predicted_score", None)
                self._prev_benchmark = cs

                self._save_checkpoint("inner", outer, inner)

                if no_improve >= patience:
                    self.log_event({"type": "stagnation_break", "outer": outer,
                                    "inner": inner, "metric": metric,
                                    "no_improve": no_improve,
                                    "anchor_points": anc_child,
                                    "anchor_parent_points": anc_parent})
                    break

            # Active-version boundary: record, evaluate, and archive the
            # candidate that actually completed this outer's inner work.
            # The next outer selects a measured parent before self-improvement.
            self._update_issue_ledger(outer, outer_genids)
            self._record_supernode(outer, outer_genids)
            self._evaluate_supernode(outer)
            task_val_candidate = self._evaluate_task_pair_val(
                outer, outer_genids,
                branch_limit=bl, depth_limit=dl, method=method,
                ucb_c=ucb_c, depth_penalty=depth_penalty,
                cost_penalty=cost_penalty, lcb_delta=lcb_delta, lcb_z=lcb_z)
            try:
                self._challenge_val_round(outer, task_val_candidate)
            except Exception as e:  # noqa: BLE001 -- retain the authored-val fail-soft boundary
                self.log_event({"type": "challenge_val_failed", "outer": outer,
                                "error": f"{type(e).__name__}: {e}"[:400]})
            self._archive_supernode(outer)
            # The next selection carries this measured version's own evidence.
            from gan.framework.supernode import load_supernode, update_supernode
            measured = load_supernode(self.output_dir, outer)
            if measured is not None:
                measured["self_improve_feedback"] = self._outer_feedback(outer, outer_genids)
                update_supernode(self.output_dir, outer, measured, writer=self.ledger_writer)

            self.evaluator_tree.add_node(Node(genid=f"eval_{outer}", meta={"num_digests": len(self._digests)}))
            self.planner_tree.add_node(Node(genid=f"plan_{outer}", meta={"advantages": self._advantages[-I_max:]}))
            # Cost reconciliation at the outer boundary (A5, advisory): the
            # proxy audit vs the session-trajectory sums. A mismatch is data
            # for the ledger's consumers, never a run-killer.
            if self.record_usage:
                try:
                    self.log_event({"type": "cost_reconciliation", "outer": outer,
                                    "report": cost_ledger.reconcile(self.output_dir)})
                except Exception as e:  # noqa: BLE001 -- advisory, never fatal
                    soft_fail(f"cost reconciliation failed (outer {outer}): {e}",
                              event_path=paths.events_path(self.output_dir),
                              event_type="cost_reconciliation_failed", outer=outer)
            self_own_costs: Dict[str, Any] = {}
            if self.record_usage:
                for role in ("planner", "evaluator"):
                    own = [c for c in self._session_costs
                           if c.get("role") == role and c.get("seat") == "self_improve"
                           and str(c.get("outer")) == str(outer)]
                    toks = [c.get("total_tokens") for c in own
                            if isinstance(c.get("total_tokens"), (int, float))]
                    self_own_costs[role] = {"sessions": len(own),
                                            "total_tokens": (sum(toks) if toks else None)}
            self.log_event({"type": "outer_done", "outer": outer, "improved": outer_improved,
                            "self_cost_tokens": self_own_costs,
                            "duration_s": round(time.time() - _outer_t0, 1)})
            self._save_checkpoint("outer", outer, I_max)
        return self.task_tree
