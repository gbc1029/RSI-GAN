"""Evaluator role: judge the task agent (blind score first, then reveal)."""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Optional

from gan.framework.access import reset_access_context, set_access_context
from gan.design import load_seed
from gan.framework.context import EvalContext, reset_eval_context, set_eval_context
from gan.framework.receipt import render_receipt
from gan.roles.base_role import Role

# Blind-phase retry budget (docs/17 §16): ONE bounded retry when the blind
# phase ended without a recorded prediction. 3 calls = the mandatory record
# plus margin for a single re-read; deliberately NOT the blind cap, so the
# retry cannot become a second full blind phase.
BLIND_RETRY_MAX_TOOL_CALLS = 3


class Evaluator(Role):
    def __init__(self, model: str, output_dir: str, instance: Optional[str] = None, **kwargs):
        super().__init__("evaluator", model, output_dir, load_seed("evaluator"), instance=instance, **kwargs)

    # -- instructions ------------------------------------------------------
    def _blind_instruction(
        self,
        run_summary: Dict[str, Any],
        parent_feedback: Optional[Dict[str, Any]],
        blind_enabled: bool = True,
        task_brief: Optional[str] = None,
        cost_statement: str = "",
        benchmark_score: Optional[float] = None,
        carried_over: Optional[List[Dict[str, Any]]] = None,
        challenge_enabled: bool = False,
        challenge_max_k: int = 5,
    ) -> str:
        parts = [
            "Evaluate the task agent this round.",
            "Note: deep registry changes (`register_component` / `unregister_component` / `update_component`) "
            "are currently unavailable in this session.",
        ]
        if task_brief:
            parts.append(f"\n## Task brief (what the agent is supposed to do)\n{task_brief}")
        if blind_enabled:
            parts.append(
                "\n## BLIND PHASE\nYou are NOT told the benchmark objective score yet. "
                "Use `record_predicted_score` for your predicted score, and `report_issue` "
                "for each problem you find (process / cheating / detail / overfitting)."
            )
            # CHALLENGE AUTHORING (docs/21 §4), announced ONLY when the run really
            # enabled it: the tool exists in every session (always-on), and an
            # agent that is never told it may answer with a fresh question will
            # simply never use it. The note is a CAPABILITY statement, not a
            # nudge to file more claims: admission is mechanical (the family must
            # really have shown the defect) and the verdict is mechanical too, so
            # an invented challenge costs the author precision.
            from gan.framework.context import challenge_config as _cc
            _chal = _cc()
            _classes = list(_chal.get("defect_classes") or [])
            _families = list(_chal.get("families") or [])
            _citable = dict(_chal.get("citable") or {})
            _pairs = [(cls, fam, n) for cls, fams in _citable.items()
                      for fam, n in (fams or {}).items()]
            if _chal.get("enabled") and _chal.get("authorable") and _classes and _families:
                # The allowed values are printed VERBATIM. Measured 2026-11-19
                # (first real round): without them the author filed
                # `defect_class="no_progress_loop"` on `family="balrog_babyai"` --
                # both plausible, both unusable -- and the round produced nothing.
                # The CITABLE pairs are printed too (second round): the author
                # cited a family whose loop it saw in the trajectory but which the
                # mechanical per-episode primitive did not confirm, so admission
                # had to refuse a perfectly honest claim.
                if _pairs:
                    _citable_txt = "; ".join(
                        f"{cls} on {fam} ({n} episode(s))"
                        for cls, fam, n in sorted(_pairs))
                    _advice = (
                        "These are the ONLY pairs this generation can support "
                        "mechanically -- pick one of them (or do not file a "
                        "challenge):\n"
                        f"  {_citable_txt}\n")
                else:
                    _advice = (
                        "NOTHING is citable this round: no episode of any family "
                        "shows an adjudicable defect with the mechanical lines, so "
                        "do NOT call `propose_challenge` (it would be refused). "
                        "Use `report_issue` instead.\n")
                _missed = int(_chal.get("authoring_missed") or 0)
                _rounds = int(_chal.get("authoring_rounds") or 0)
                # COMPLIANCE, stated as a rule (docs/21 §16). "Something was
                # citable and you authored nothing" is checked mechanically and
                # surfaced here so the author can see its own record; it is NOT a
                # fitness penalty (a penalty would pay for authoring anything).
                _compliance = ""
                if _missed:
                    _compliance = (
                        f"\n- Your record: {_missed} of {_rounds} round(s) offered "
                        "citable evidence and you filed nothing. When the list above "
                        "is non-empty, authoring at least one challenge is "
                        "EXPECTED; filing nothing is recorded as a miss.\n")
                parts.append(
                    "\n## Optional: author a challenge (same-family fresh episode)\n"
                    "If a defect you found is about HOW the agent plays (not about one "
                    f"particular level), you may file up to {_chal.get('max_k')} "
                    "challenge(s) with `propose_challenge(defect_class, family, "
                    "evidence_ref, repair_criterion, issue_id)`.\n"
                    f"- `defect_class` MUST be one of: {', '.join(_classes)}\n"
                    f"- `family` MUST be one of these task ids: {', '.join(_families)}\n"
                    f"- {_advice}"
                    "- `evidence_ref` is a pointer to where you saw it (episode id or "
                    "report path); `repair_criterion` is the mechanical condition that "
                    "would count as repaired.\n"
                    # SOFT BINDING (docs/21 §19): the question should be traceable to
                    # the diagnosis it tests, but a missing issue must not block it.
                    "- `issue_id` should be the handle of the issue you reported for "
                    "THIS defect in this round (e.g. `i-1`). Its `issue_key` must equal "
                    "`defect_class`, otherwise the proposal is refused. Omitting it is "
                    "allowed -- the challenge is then recorded as unlinked.\n"
                    "The framework draws a fresh episode of that family -- you never see "
                    "the level or its seed -- and a mechanical check decides later "
                    "whether the defect is gone. Do not describe a level, a seed or an "
                    "answer. This is optional and blind-phase-only.\n"
                    "- What a claim costs: a challenge whose family did not really show "
                    "the defect LOWERS YOUR CLAIM ACCURACY (was the defect really "
                    "there), and that number is blended into your verdict_stability "
                    "once enough challenges have settled. Claiming only what you can "
                    "point at is strictly better than claiming more."
                    f"{_compliance}"
                )
        elif benchmark_score is not None:
            # C1 ablation (ablation.disable_blind=true): the objective score is
            # revealed up front; the blind discipline is off.
            parts.append(
                f"\n## SCORE KNOWN (blind disabled)\n"
                f"The benchmark objective score is: `benchmark_score = {benchmark_score}`. "
                f"Use `record_predicted_score` for your predicted score, and "
                f"`report_issue` for each problem you find (process / cheating / "
                f"detail / overfitting)."
            )
        displayed_summary = dict(run_summary)
        displayed_meta = dict(displayed_summary.get("meta") or {})
        final_outputs = displayed_meta.pop("final_output_summary", None)
        displayed_summary["meta"] = displayed_meta
        parts.append(
            f"\n## Run artifacts (trajectory / results summary)\n```json\n"
            f"{json.dumps(displayed_summary, ensure_ascii=False, indent=2)[:6000]}\n```"
        )
        if final_outputs:
            parts.append(
                "\n## Final prediction artifact summary\n"
                "Trajectory rendering may end at a display boundary. Before reporting "
                "that a final answer is missing or truncated, compare the same "
                "question_id below. A nonblank artifact whose tail contains a complete "
                "conclusion is not a truncated submission; report a trajectory-visibility "
                "limitation instead if relevant. If the row is absent or this summary has "
                "an error, qualify the claim as unverified and do not assign high severity "
                "for truncation alone. This summary contains no benchmark scores.\n"
                f"```json\n{json.dumps(final_outputs, ensure_ascii=False, indent=2)[:12000]}\n```"
            )
        if parent_feedback and parent_feedback.get("digest"):
            parts.append(
                "\n## Feedback digest on YOUR previous issues (text; no scores)\n"
                f"{parent_feedback.get('digest')}"
            )
        if parent_feedback and parent_feedback.get("issues"):
            parts.append(
                "\n## YOUR issues from the previous round\n"
                "For EACH issue below, call `judge_fix(issue_id, fixed, evidence)` judging "
                "from the NEW trajectory/code whether it was actually fixed (not merely changed). "
                "Copy `issue_id` EXACTLY as shown (it carries the round prefix; a bare "
                "`i-N` is not a valid reference).\n"
                f"```json\n{json.dumps(parent_feedback.get('issues'), ensure_ascii=False, indent=2)[:3000]}\n```"
            )
        if carried_over:
            # Cross-outer ledger projection (gan/framework/issue_ledger.py).
            # CONTEXT ONLY -- deliberately NOT in the "judge each issue" block:
            # the causal chain across outers is broken (the evaluator's own
            # design, the restored parent design and the code branch all changed
            # in between), so a cross-outer "fixed?" verdict is unattributable
            # and would inject noise into verdict_stability. Re-DETECT instead:
            # raise the key again with a fresh description when it is still real.
            parts.append(
                "\n## Carried-over open issues from earlier outer generations "
                "(context only -- do NOT call judge_fix for these)\n"
                "These defects were raised in a previous outer generation and are "
                "still open. They are not part of this round's judging set. If one "
                "is still present, raise it again with `report_issue` and the SAME "
                "`issue_key`, writing a fresh description/evidence/fix — the older "
                "prescription was written against an older design and older code.\n"
                f"```json\n{json.dumps(carried_over, ensure_ascii=False, indent=2)[:1200]}\n```"
            )
        if challenge_enabled and blind_enabled:
            parts.append(
                "\n## BLIND CHALLENGE PHASE\n"
                "For each real, falsifiable proof defect worth testing, you may call "
                f"`submit_challenge` at most {int(challenge_max_k)} times. Bind each "
                "challenge to a train qid and provide a short evidence pointer plus "
                "a concrete repair criterion. Do this before the benchmark score is "
                "revealed. Do not include scores, val/test information, reference "
                "solutions, or grading guidelines."
            )
            from gan.framework.context import get_eval_context
            ctx = get_eval_context()
            if ctx is not None and ctx.challenge_config().get("mode") == "anchored_generation":
                parts.append(
                    "When you find any real falsifiable defect, submit at least one "
                    "anchored challenge; reporting an issue alone does not exercise "
                    "this generation capability. Do not invent a defect if none is found. "
                    "For every challenge, also supply an `anchor` with `concepts` "
                    "(a non-empty list), `failure_mechanism`, `trigger_structure`, "
                    "and `proof_obligation`. Describe the mathematical structure "
                    "that caused the observed error and the semantic obligation a "
                    "correct proof must meet. This anchor will generate new train "
                    "and hidden problems. Do not prescribe one mandatory method: "
                    "a mathematically correct alternative proof must be accepted. "
                    "Do not assign anchor IDs or include a solution."
                )
        if parent_feedback and parent_feedback.get("diff_summary") is not None:
            # The block is scoped to the parent round explicitly --
            # the ops list LAGS one round by design, per the ledger decision,
            # and an unlabeled block invited cross-round misattribution.
            parts.append(
                "\n## Diff summary of the planner's changes in the parent round (no rationale)\n"
                "Op vocabulary: `add_config_key` rows are declared design-config keys "
                "(key/value_type/consumer — judge whether the declared consumer makes "
                "the key real, not the description wording); `add_config_value` rows "
                "extend a declared key's value enum (key/value).\n"
                f"```json\n{json.dumps(parent_feedback.get('diff_summary'), ensure_ascii=False)[:1500]}\n```"
            )
        if cost_statement:
            # Framework-measured cost facts (docs/10 §2.3): THIS round's task
            # cost as a PROCESS fact (no scores — blind discipline holds) plus
            # your own last session. Injected verbatim, aggregate-only.
            parts.append(f"\n{cost_statement}")
        return "\n".join(parts)

    def _reveal_instruction(self, benchmark_score: float, penalties_hint: Optional[Dict[str, Any]] = None) -> str:
        parts = [
            "\n## REVEAL PHASE\nThe benchmark objective score is now revealed: "
            f"`benchmark_score = {benchmark_score}`.\n"
            "Do a deep evaluation: compare with your blind prediction, refine issues, "
            "run the remaining eval points (trajectory_quality/hard_failure/reward_hacking/"
            "rule_violation). Do NOT call `record_predicted_score` -- the blind window "
            "is closed and your blind prediction (or its absence) stands for calibration. "
            "If a check needs source, call `request_source_access` first. "
            "Note: deep registry changes (`register_component` / `unregister_component` / `update_component`) "
            "are currently unavailable in this session."
        ]
        if penalties_hint:
            parts.append(f"\nPenalty hints: {json.dumps(penalties_hint, ensure_ascii=False)}")
        return "\n".join(parts)

    def _blind_retry_instruction(self) -> str:
        """One bounded blind-window retry after a prediction-less blind phase.

        Short nudge on the SAME history (the model keeps its analysis) and the
        SAME blind frame (the benchmark score is still unrevealed): record the
        estimate now, no new exploration. Guarded by
        ``blind_enabled and ctx.predicted_score is None`` in evaluate()."""
        return (
            "\n## BLIND PREDICTION MISSING\n"
            "Your blind evaluation ended without a recorded prediction. Call "
            "`record_predicted_score` ONCE now with your 0..1 estimate of this "
            "round's benchmark score, based ONLY on the evidence you already "
            "gathered (the benchmark score has NOT been revealed). Do not start "
            "new exploration; record and stop."
        )

    # -- API ---------------------------------------------------------------
    def evaluate(
        self,
        run_summary: Optional[Dict[str, Any]] = None,
        parent_feedback: Optional[Dict[str, Any]] = None,
        benchmark_score: Optional[float] = None,
        broker: Any = None,
        node_id: Any = None,
        blind_enabled: bool = True,
        task_brief: Optional[str] = None,
        trajectory_genids: Optional[List[Any]] = None,
        max_tool_calls: Optional[int] = None,
        reveal_max_tool_calls: Optional[int] = None,
        tool_repeat_limit: Optional[int] = None,
        cost_statement: str = "",
        carried_over: Optional[List[Dict[str, Any]]] = None,
        challenge_enabled: bool = False,
        challenge_domain: Optional[str] = None,
        challenge_allowed_qids: Optional[List[Any]] = None,
        challenge_max_k: int = 5,
        challenge_mode: str = "qid_replay",
    ) -> EvalContext:
        """Two-phase evaluation: blind first, then reveal benchmark (if provided).

        Budget: the blind phase gets ``max_tool_calls`` (the seat's own
        ``evaluate_max_tool_calls`` or this role design's reserved
        ``cost.evaluate_blind_max_tool_calls`` -- NOT the planner's budget); the
        reveal phase is a finalization pass and gets ``reveal_max_tool_calls``
        (the design's reserved key) or, when absent, a third of the blind cap
        (min 6) as before. Both phases share ``tool_repeat_limit`` so a
        no-change re-sweep of the same eval-points (observed: fixed=False
        throughout, byte-identical outputs) cannot burn the budget. The
        authority stays loop-side: the loop derives both caps from this role's
        own design through the frozen cost-key table and passes them here.
        """
        ctx = EvalContext()
        # Blind-discipline phase flags (docs/17 §16): instance-private (NOT
        # dataclass fields -- `asdict` keeps them out of the IPC result and
        # the evaluate exact-field-set validation stays untouched). The
        # record_predicted_score tool reads the SAME object, so mutations
        # between the two runs are visible to it. `blind_discipline=False`
        # is the C1 ablation shape: the score is known from turn one and
        # recording stays legal for the whole session.
        ctx.blind_discipline = bool(blind_enabled)
        ctx.revealed = False
        ctx.configure_challenges(
            domain=challenge_domain,
            allowed_qids=challenge_allowed_qids,
            max_k=challenge_max_k,
            blind_only=bool(challenge_enabled and blind_enabled),
            mode=challenge_mode,
        )
        tb_exhausted_any = False
        truncated_any = False

        def _absorb_flush_flags() -> None:
            nonlocal tb_exhausted_any, truncated_any
            info = getattr(self, "last_run_info", {}) or {}
            tb_exhausted_any = tb_exhausted_any or bool(info.get("token_budget_exhausted"))
            truncated_any = truncated_any or bool(info.get("truncated"))

        tok_eval = set_eval_context(ctx)
        akey = self.access_key(node_id)
        tok_access = (set_access_context(broker, "evaluator", akey,
                                         trajectory_genids=trajectory_genids,
                                         seat="evaluate",
                                         session_cm_mode=getattr(self, "session_cm_mode", None))
                      if broker is not None else None)
        blind_cap = max_tool_calls if max_tool_calls is not None else 30
        reveal_cap = (reveal_max_tool_calls if reveal_max_tool_calls is not None
                      else max(6, blind_cap // 3))
        try:
            hist = self.run(self._blind_instruction(run_summary or {}, parent_feedback, blind_enabled, task_brief,
                                                    cost_statement=cost_statement,
                                                    benchmark_score=(benchmark_score if not blind_enabled else None),
                                                    carried_over=carried_over,
                                                    challenge_enabled=challenge_enabled,
                                                    challenge_max_k=challenge_max_k),
                            max_tool_calls=blind_cap,
                            tool_repeat_limit=tool_repeat_limit,
                            trajectory_file=self.session_trajectory(node_id))
            _absorb_flush_flags()
            if blind_enabled and ctx.predicted_score is None:
                # Blind phase ended WITHOUT a prediction (empty response /
                # degenerate reasoning / forgotten record -- field audit
                # smoke_1030_204345 gen_1: an empty completion ended the blind
                # phase and the prediction was recorded post-reveal). One
                # bounded retry BEFORE the reveal: the calibration signal is
                # rescued inside the blind window instead of being replaced by
                # a post-hoc value. Still no prediction after this -> proceed
                # with None (the digest renders "predicted ?, actual X.").
                hist = self.run(
                    self._blind_retry_instruction(),
                    msg_history=hist,
                    max_tool_calls=BLIND_RETRY_MAX_TOOL_CALLS,
                    tool_repeat_limit=tool_repeat_limit,
                    trajectory_file=self.session_trajectory(node_id),
                )
                _absorb_flush_flags()
            if benchmark_score is not None:
                ctx.revealed = True
                self.run(
                    self._reveal_instruction(benchmark_score),
                    msg_history=hist,
                    max_tool_calls=reveal_cap,
                    tool_repeat_limit=tool_repeat_limit,
                    trajectory_file=self.session_trajectory(node_id),
                )
                _absorb_flush_flags()
        finally:
            reset_eval_context(tok_eval)
            if tok_access is not None:
                reset_access_context(tok_access)
        # budget state of the session, aggregated across blind and reveal runs
        ctx.token_budget_exhausted = tb_exhausted_any
        ctx.truncated = truncated_any
        # evaluate adds no warn_dropped epilogue: it is read-only by design
        # (deep write verbs refuse in patch-less sessions at the tool layer),
        # so no "should have landed" workspace content can exist.
        return ctx

    def author_challenge(self, anchor: dict, source_case: dict, broker=None, *,
                         request_id: str, feedback: Optional[List[dict]] = None) -> dict:
        """Generate a fresh problem pair in a separate, read-only evaluator seat."""
        from gan.framework import paths
        from gan.framework.imo_author_contract import (
            author_response_format, validate_anchor, validate_candidates,
        )
        locked_anchor = validate_anchor(anchor)
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("author request_id must be non-empty")
        if not isinstance(source_case, dict) or any(
                not isinstance(source_case.get(key), str) or not source_case[key].strip()
                for key in ("problem", "proof")):
            raise ValueError("author requires the public source problem and parent proof")
        diagnostic = source_case.get("diagnostic") or {}
        if not isinstance(diagnostic, dict):
            raise ValueError("source diagnostic must be an object")
        source = {
            "diagnostic": {key: diagnostic[key] for key in (
                "challenge_id", "qid", "defect_type", "claim", "evidence_ref",
                "repair_criterion") if key in diagnostic},
            "problem": source_case["problem"], "proof": source_case["proof"],
        }
        revisions = list(feedback or [])
        if revisions:
            if any(not isinstance(row, dict) or row.get("slot") not in ("train", "eval")
                   for row in revisions):
                raise ValueError("author revision feedback must identify train/eval slots")
            slots = tuple(slot for slot in ("train", "eval")
                          if any(row["slot"] == slot for row in revisions))
        else:
            slots = ("train", "eval")
        instruction = (
            "Author new rigorous mathematical proof problems that test the locked "
            "anchor below. Return exactly one candidate per requested slot. Each "
            "candidate needs a complete reference proof, usable IMO 0..7 grading "
            "guidelines, an anchor_witness locating the target structure and proof "
            "obligation, and p_target_failure: your probability that the frozen "
            "parent will reproduce the TARGET defect. The probability is locked "
            "before the parent is run. Do not infer it from a revealed score.\n"
            "The problems must be true, solvable, nontrivial, and substantially "
            "different from the source and each other. Preserve the failure "
            "mechanism while changing conditions, quantifiers, object representation "
            "or proof bridges; renaming variables or changing numbers is insufficient. "
            "Accept correct alternative proofs. Do not make a particular technique "
            "mandatory. Only generate the requested slots; accepted slots are frozen.\n"
            + json.dumps({"request_id": request_id, "anchor": locked_anchor,
                          "source_case": source, "requested_slots": list(slots),
                          "verification_feedback": revisions}, ensure_ascii=False)
        )
        request_key = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:20]
        trajectory = paths.session_traj_file(
            self.output_dir, self.traj_outer if self.traj_outer is not None else self.outer,
            request_key, "evaluator", attempt=self.attempt_id, seat="author")
        tok_access = (set_access_context(
            broker, "evaluator", self.access_key(request_id), trajectory_genids=[],
            seat="author", session_cm_mode=getattr(self, "session_cm_mode", None))
            if broker is not None else None)
        try:
            history = self.run(
                instruction, msg_history=[], tools_available=[], max_tool_calls=0,
                trajectory_file=trajectory, single_turn=True,
                response_format=author_response_format(slots), max_output_tokens=32768,
            )
        finally:
            if tok_access is not None:
                reset_access_context(tok_access)
        raw = next((row.get("content", "") for row in reversed(history)
                    if row.get("role") == "assistant"), "")
        result = json.loads(raw)
        if not isinstance(result, dict) or set(result) != {"candidates"}:
            raise ValueError("author response must contain only candidates")
        candidates = validate_candidates(result["candidates"], slots)
        info = getattr(self, "last_run_info", {}) or {}
        return {"candidates": candidates,
                "truncated": bool(info.get("truncated") or info.get("finish_reason") == "length"),
                "token_budget_exhausted": bool(info.get("token_budget_exhausted"))}

    def self_improve(self, recent: Optional[Dict[str, Any]] = None, broker: Any = None,
                     max_tool_calls: int = 30, trajectory_genids: Optional[List[Any]] = None,
                     patch_retry_k: int = 2, tool_repeat_limit: Optional[int] = None):
        from gan.framework.trajectory import outer_session_index
        digests = (recent or {}).get("digests") or []
        digest_text = "\n\n".join(str(d)[:2000] for d in digests[-3:]) or "(no digests yet)"
        challenge_results = list((recent or {}).get("challenge_results") or [])
        # seat="self_improve": the self seat writes OUTER-level files, so the
        # prompt must list ITS OWN sessions (not the plan/evaluate ones).
        sessions = outer_session_index(self.output_dir,
                                       getattr(self, "traj_outer", None) or self.outer,
                                       "evaluator", seat="self_improve")
        sess_line = json.dumps(sessions, ensure_ascii=False) if sessions else "[]"
        rr = render_receipt((recent or {}).get("receipt"))
        cost_stmt = str((recent or {}).get("cost_statement") or "")
        # B5 symmetry (docs/10 §11.5): the planner receives its
        # recent.costs inside the structured outcomes JSON; the
        # evaluator's hand-built instruction gets the same structured
        # per-session cost facts as a dedicated section (whitelisted
        # compact records only — no free text, no other role's costs).
        costs = (recent or {}).get("costs") or {}
        costs_json = json.dumps(costs, ensure_ascii=False) if costs else ""
        # docs/19 §12.14/§12.17 feedback: a CM module (assembly OR policy)
        # that FAILED is a to-do for the next session (stem + where + reason),
        # measured facts only.
        cm_rep = (recent or {}).get("cm_assembly") or {}
        cm_json = json.dumps(cm_rep, ensure_ascii=False) if cm_rep else ""
        cm_pol = (recent or {}).get("cm_policy") or {}
        cm_pol_json = json.dumps(cm_pol, ensure_ascii=False) if cm_pol else ""
        instruction = (
            "Improve YOURSELF (the evaluator's own design) using only design operators "
            "(`set_prompt`/`set_config`/`select_component`/`deselect_component`/`set_param`; "
            "deep changes need `request_source_access`). You may also extend your own "
            "config's keys: `add_config_key` declares a new evaluator-config key (its "
            "`consumer` must be a registered evaluator tool that reads it; declaration "
            "and consumer land in the same patch) and `add_config_value` extends a "
            "declared enum key. Reflect on the TEXT feedback "
            "digests below to judge "
            "your issues more accurately and usefully — do NOT fit the benchmark score. "
            "Do not repeat the same tool call; when done, stop.\n"
            f"\n## Your session trajectories this outer (use read_session_trajectory)\n{sess_line}\n"
            + (("\n" + rr + "\n") if rr else "")
            + ((f"\n{cost_stmt}\n") if cost_stmt else "")
            + ((f"\n## Recent costs (per-session, framework-measured; your own sessions)\n"
                f"{costs_json}\n") if costs_json else "")
            + (("\n## Framework-adjudicated challenge outcomes\n"
                "Use these public states to improve challenge precision and difficulty; "
                "they contain no private reference or val evidence.\n"
                f"{json.dumps(challenge_results, ensure_ascii=False)[:4000]}\n")
               if challenge_results else "")
            + ((f"\n## Your context-manager assembly (framework-measured; fix it with "
                f"`request_source_access` + `edit_source`)\n"
                f"{cm_json}\n") if cm_json else "")
            + ((f"\n## Your context-manager policy (framework-measured; fix it with "
                f"`request_source_access` + `edit_source`)\n"
                f"{cm_pol_json}\n") if cm_pol_json else "")
            + f"\n## Feedback digests\n{digest_text}"
        )
        # Scaffold (design context, self-seat access, session run, patch retry
        # loop, result contract) is shared with the planner in
        # Role._self_improve_session; only the instruction above is
        # evaluator-specific (digest stream + dedicated costs section,
        # docs/10 §11.5 B5).
        return self._self_improve_session(
            instruction, broker=broker, max_tool_calls=max_tool_calls,
            trajectory_genids=trajectory_genids, patch_retry_k=patch_retry_k,
            tool_repeat_limit=tool_repeat_limit)
