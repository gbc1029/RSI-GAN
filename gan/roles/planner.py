"""Planner role: generate improvements for the task agent.

The planner edits the *task agent's design config* (shallow) via design
operators, responds to the evaluator's issues (work tool), and may escalate to a
gated deep source edit.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from gan.framework.access import reset_access_context, set_access_context
from gan.design import load_seed
from gan.framework.context import DesignContext, reset_design_context, set_design_context
from gan.framework.context import PlanContext, reset_plan_context, set_plan_context
from gan.framework import code_repo
from gan.framework.receipt import render_receipt
from gan.patch import build_patch_from_workspace, has_deep_write
from gan.roles.base_role import Role, warn_dropped_workspace_edits
from gan.summary import validate_feedback


_DENY_DEEP_NOTE = (
    "\n## Deep source access is DISABLED this run\n"
    "`source_access.deny_deep=true`: the deep surface is frozen for this run. "
    "Do NOT call `request_source_access`, `register_component`, "
    "`unregister_component` or `update_component` -- they will be refused. "
    "Proceed with shallow design/config operators only."
)

_SHALLOW_PROMPT_ONLY_NOTE = (
    "\n## Shallow evolution is LIMITED to prompt edits this run\n"
    "`ablation.shallow_prompt_only=true`: only `set_prompt` / "
    "`set_config(key=\"prompt\")` are allowed. Component selection "
    "(`select_component` / `deselect_component`) and deep source access are "
    "frozen. Do not retry them."
)

_DISABLE_SHALLOW_NOTE = (
    "\n## Shallow design operators are DISABLED this run\n"
    "`ablation.disable_shallow=true`: the design config is frozen. "
    "`set_prompt` / `set_config` / `select_component` / `deselect_component` "
    "will be refused. Improve the agent only via deep source access "
    "(`request_source_access` + `edit_source`)."
)

_DEEP_PROBE_NOTE = (
    "\n## Reserved deep-exploration probe\n"
    "This round follows sustained objective stagnation. Try ONE small, reversible, "
    "behavior-changing source patch to the task agent (`task_agent.py` or "
    "`gan/components/task/**`). Use `request_source_access(..., intent=\"modify\")` "
    "and `edit_source`; prompt/config/knowledge-only edits and view-only grants do "
    "not satisfy the probe. Prefer a reusable solving or verification mechanism, "
    "never problem-specific content or grader knowledge. If no responsible deep "
    "change can be justified after inspection, you may leave the source unchanged; "
    "the round remains valid and the missed probe will only be audited."
)

_CHALLENGE_DESIGN_NOTE = (
    "\n## Challenge-to-task design boundary\n"
    "Translate the listed challenges into a reusable task capability, not a "
    "qid-specific patch. You may combine several heterogeneous defects as "
    "separate conditional strategy sections in one prompt/config change. "
    "The task must still identify the current structure, choose its parameters, "
    "perform the main derivation, handle boundary cases, and verify the result. "
    "Method names (for example CRT), applicability checks, structural pattern "
    "recognition, concrete theorem conditions, and failure branches are allowed. "
    "Never include a challenge qid, the current problem's unique object or "
    "construction, a current answer or answer-equivalent intermediate result, "
    "reference-solution text, or a qid-specific branch in the task change. "
    "Such instance memory or answer leakage is a framework hard-gate and the "
    "child cannot become a parent."
)

_PROOF_REVIEW_CAPABILITY = (
    "\n## Available task execution capability\n"
    "For imo_proof, R2 is enabled by default: one fresh-history independent reconstruction "
    "from the problem and reusable guidance only (it does not see the draft), and "
    "one revision after the task draft. Both use the task model, no tools and "
    "the remaining shared per-question soft token budget, including draft and format repair. "
    "proof_review is optional additional reusable checking guidance (at most 6000 chars), "
    "not an enable/disable switch. The consumer is "
    "`task_agent.py:TaskAgent._review_proof`; it records actual stage execution. "
    "A completed reconstruction is not mathematical acceptance."
)

_PROOF_REPAIR_EXECUTION_NOTE = (
    "\n## Design a repair that executes\n"
    "Choose a small reusable capability from the evidence, not another blanket "
    "reminder to be careful. Preserve concrete mathematical methods and their "
    "hypotheses when they apply beyond this instance; make their applicability "
    "conditional so unrelated problems retain their existing strategy. Connect "
    "each diagnosed failure to an actual solving, checking or revision step. "
    "The R2 workflow is the default; component/source edits "
    "remain available under the existing grants when needed. Do not confuse "
    "adding/selecting a checker with executing it, or keyword/length checks "
    "with mathematical verification. Include general case closure and downstream "
    "consistency, not just the currently named formula or final answer. Explain "
    "what task behavior should change and what observed failure would falsify "
    "your proposal. Use permitted evidence only; never put qids, instance answers "
    "or private judge analysis in the task artifact. Do not claim success before "
    "the independent adjudication."
)


class Planner(Role):
    def __init__(self, model: str, output_dir: str, instance: Optional[str] = None, **kwargs):
        super().__init__("planner", model, output_dir, load_seed("planner"), instance=instance, **kwargs)

    def plan_challenge_rules(self, config, cases, complete, *, mode="derive", emit=None, audit=None):
        """Per-challenge authoring; derive is the default formal G2 path.

        The caller meters every call and supplies public single-problem evidence.
        Empty cases request the normal planner path, rather than clearing rules.
        """
        from gan.roles.proof_rules import plan_rulepacks
        return plan_rulepacks(config, cases, complete, mode=mode,
                              policy=self.current_prompt(), emit=emit, audit=audit)

    def _default_proof_rules(self, config, challenges, cases, plan_ctx, traj):
        """Run G2 with independent native allowances, then publish through design operators."""
        from gan.framework.context import shallow_op_error
        from gan.tools.design.set_param import tool_function as set_param
        from gan.tools.work.planner.respond_challenge import tool_function as record_response
        def respond(cid, kind, feedback):
            status = record_response(cid, kind, feedback)
            if status.startswith("Error:"):
                raise ValueError(status)

        proof = [c for c in challenges if "defect_type" in c]
        if not proof:
            return
        blocked = shallow_op_error("set_param")
        by_id = {str(c["diagnostic"]["challenge_id"]): c for c in (cases or [])}
        selected = []
        for challenge in proof:
            cid = str(challenge["challenge_id"])
            case = by_id.get(cid)
            if blocked or case is None:
                respond(cid, "deferred", blocked or "Public same-question parent proof unavailable.")
                continue
            fields = ("challenge_id", "qid", "defect_type", "claim", "evidence_ref", "repair_criterion")
            if any(case["diagnostic"].get(k) != challenge.get(k) for k in fields):
                raise ValueError("G2 public evidence binding mismatch")
            selected.append(case)

        def complete(stage, cid, prompt, schema, cap):
            # The native client cap is 32768. No tools, retries or shared small
            # planning pool: each of the 2N stages has its own output allowance.
            prompt += "\nRequired JSON schema:\n" + json.dumps(schema, ensure_ascii=False)
            hist = self.run(prompt, msg_history=[], tools_available=[], max_tool_calls=0,
                            token_budget=0, single_turn=True,
                            max_output_tokens=cap,
                            response_format={"type": "json_object"}, trajectory_file=traj)
            info = self.last_run_info or {}
            text = next((r.get("content", "") for r in reversed(hist)
                         if r.get("role") == "assistant"), "")
            return {"choices": [{"finish_reason": info.get("finish_reason"),
                                 "message": {"content": text}}]}

        if not selected:
            return
        result = self.plan_challenge_rules(config, selected, complete)
        self.log(json.dumps({"kind": "proof_rule_generation", "mode": "G2",
                             "budget": result["budget"], "complete": result["complete"],
                             "per_challenge": result["per_challenge"]}, ensure_ascii=False))
        plan_ctx.record("proof_rule_generation", mode="G2", complete=result["complete"],
                        budget=result["budget"], per_challenge=result["per_challenge"])
        if not result["complete"]:
            # All other challenges have already run and are auditable. An
            # incomplete submission cannot silently become an accepted child.
            raise ValueError("G2 submission incomplete; see proof_rule_generation audit")
        status = set_param("proof_rulepacks", result["config"]["params"]["proof_rulepacks"])
        if status.startswith("Error:"):
            raise ValueError(status)
        for row in result["per_challenge"]:
            response = row["response"]
            respond(response["challenge_id"], response["response_kind"], response["feedback"])

    # -- instruction -------------------------------------------------------
    def _plan_instruction(
        self,
        parent_summary: Dict[str, Any],
        parent_feedback: Optional[Dict[str, Any]] = None,
        evaluator_issues: Optional[List[Dict[str, Any]]] = None,
        parents: Optional[List[Dict[str, Any]]] = None,
        task_brief: Optional[str] = None,
        receipt: Optional[Dict[str, Any]] = None,
        parent_predicted_score: Optional[float] = None,
        parent_benchmark_score: Optional[float] = None,
        cost_statement: str = "",
        deny_deep: bool = False,
        shallow_prompt_only: bool = False,
        disable_shallow: bool = False,
        require_deep_patch: bool = False,
        carried_over: Optional[List[Dict[str, Any]]] = None,
        challenges: Optional[List[Dict[str, Any]]] = None,
        parent_challenges: Optional[List[Dict[str, Any]]] = None,
        challenge_results: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        parts = ["Improve the task agent's DESIGN for the next generation."]
        parts.append(
            "For IMO proof tasks, R2 independent reconstruction/revision is the default after a valid draft. "
            "Reconstruction sees only the problem and reusable guidance; revision compares both drafts. "
            "proof_review supplies additional reusable guidance, not an on/off switch. "
            "Public proof challenges are handled separately by the default per-challenge G2 "
            "derivation/extraction stages; do not duplicate their responses in this ordinary planning pass.")
        if task_brief:
            parts.append(f"\n## Task brief (the task the agent must solve)\n{task_brief}")
        rr = render_receipt(receipt)
        if rr:
            parts.append("\n" + rr)
        parts.append(
            "\n## Shallow surface (design config)\n"
            "Edit the task design ONLY via design operators: `set_prompt`, `set_config`, "
            "`select_component`, `deselect_component`, `set_param`. Config keys are "
            "extensible: `add_config_key(key, value_type, consumer, description, "
            "[enum], [initial_value])` declares a NEW key for the task config -- the "
            "`consumer` must be a registered, valid task tool that actually reads the "
            "key, and the declaration lands in the SAME patch as that consumer (a "
            "rejected patch rolls back both). `add_config_value(key, value)` extends "
            "the value enum of a declared enum key. Undeclared or consumer-less keys "
            "are stripped by the key heal before persist. Adding a NEW component or "
            "component LOGIC still requires a DEEP change: call "
            "`request_source_access` (gated) then edit the granted copies with `edit_source`."
        )
        if deny_deep:
            parts.append(_DENY_DEEP_NOTE)
        if shallow_prompt_only:
            parts.append(_SHALLOW_PROMPT_ONLY_NOTE)
        if disable_shallow:
            parts.append(_DISABLE_SHALLOW_NOTE)
        if require_deep_patch:
            parts.append(_DEEP_PROBE_NOTE)
        if parents and len(parents) > 1:
            parts.append(
                f"\n## Multiple candidate parents (you may CROSSOVER their designs)\n```json\n"
                f"{json.dumps(parents, ensure_ascii=False, indent=2)[:4000]}\n```"
            )
        else:
            parts.append(
                f"\n## Parent node summary\n```json\n"
                f"{json.dumps(parent_summary, ensure_ascii=False, indent=2)[:4000]}\n```"
            )
        if evaluator_issues:
            parts.append(
                "\n## Evaluator issues to respond to\n"
                "You MUST call `respond_issue(issue_id, accepted, response_kind, feedback)` with a structured `response_kind` (acted / acted_differently / out_of_scope / disputed / deferred) for EACH issue below."
                "\n```json\n"
                f"{json.dumps(evaluator_issues, ensure_ascii=False, indent=2)[:4000]}\n```"
            )
        proof_challenges = [c for c in (parent_challenges or challenges or [])
                            if "defect_type" in c]
        episode_challenges = [c for c in (parent_challenges or challenges or [])
                              if "defect_type" not in c]
        if proof_challenges:
            parts.append(
                "\n## Blind proof challenges from the direct parent\n"
                "Address these qid-bound challenges in the task design. They are "
                "framework-carried train evidence, not grader scores or validation "
                "information. Prefer a reusable repair that generalizes beyond the "
                "listed qids; do not hard-code a qid or copy a reference solution.\n"
                "Call `respond_challenge` exactly once for every challenge_id. "
                "`acted` means only that a task change was attempted; it is not "
                "proof of repair. Use `disputed`, `deferred`, or `out_of_scope` "
                "when you are not claiming a repair.\n"
                # Challenges are an atomic input contract.  Do not truncate the
                # serialized list: slicing JSON can hide a claim/criterion or
                # leave the planner with malformed JSON at the end of the block.
                f"```json\n{json.dumps(proof_challenges, ensure_ascii=False, indent=2)}\n```"
            )
            parts.append(_CHALLENGE_DESIGN_NOTE)
            parts.append(_PROOF_REVIEW_CAPABILITY)
            parts.append(_PROOF_REPAIR_EXECUTION_NOTE)
        if challenge_results:
            parts.append(
                "\n## Settled challenge results on this selected parent\n"
                "These are framework-adjudicated public states from earlier fixes. "
                "Use them to avoid repeating failed local repairs. They contain no "
                "grader score, reference solution, grading guideline, or val data.\n"
                f"```json\n{json.dumps(challenge_results, ensure_ascii=False, indent=2)}\n```"
            )
        if parent_feedback and parent_feedback.get("diff_summary") is not None:
            parts.append(
                "\n## Diff summary (what changed last round, sanitized)\n"
                f"```json\n{json.dumps(parent_feedback.get('diff_summary'), ensure_ascii=False)[:1500]}\n```"
            )
        if carried_over:
            # Cross-outer ledger projection (gan/framework/issue_ledger.py).
            # CONTEXT ONLY: no issue_id (those are per-round handles and would
            # collide), no description/suggested_fix (the old prescription was
            # written against an older design+code; the incumbent evaluator
            # re-detects the defect and re-prescribes it).
            parts.append(
                "\n## Carried-over open issues from earlier outer generations "
                "(context only -- NOT issues to respond to)\n"
                "These defects were raised in a previous outer and are still open. "
                "Do NOT call `respond_issue` for them and do not copy their older "
                "prescriptions; use them to avoid re-trying a fix that already "
                "failed. The evaluator re-detects and re-prescribes them itself.\n"
                f"```json\n{json.dumps(carried_over, ensure_ascii=False, indent=2)[:1200]}\n```"
            )
        if episode_challenges:
            # CHALLENGE (docs/21 §4): a same-family fresh episode is waiting in
            # this generation's batch. The planner cannot see the instance or its
            # seed (L1) -- only the defect class, the family and the mechanical
            # sentence that will be tested. It MUST answer each one: the verdict
            # is mechanical and comes from the child's own episode, so silence is
            # indistinguishable from "declined and did nothing".
            parts.append(
                "\n## Challenges from the evaluator (answer EVERY one)\n"
                "For each challenge below call "
                "`respond_challenge(challenge_id, response_kind, feedback)` with a "
                "structured stance (acted / acted_differently / out_of_scope / "
                "disputed / deferred). A requirement to read carefully: a fresh "
                "episode of the SAME family runs in this generation's batch, and a "
                "mechanical check decides whether the defect is gone without "
                "losing progression. Hidden siblings are checked separately on "
                "the selected task candidate. An acted stance is not repair "
                "evidence. Teach a reusable strategy; do not embed episode IDs, "
                "instance-specific answers, or protected grader information."
                "\n```json\n"
                f"{json.dumps(episode_challenges, ensure_ascii=False, indent=2)}\n```"
            )
        if parent_predicted_score is not None or parent_benchmark_score is not None:
            parts.append(
                "\n## Selected parent calibration\n"
                f"```json\n{json.dumps({'predicted_score': parent_predicted_score, 'benchmark_score': parent_benchmark_score}, ensure_ascii=False)}\n```"
            )
        if cost_statement:
            # Framework-measured cost facts (docs/10 §2.3): injected verbatim,
            # aggregate-only and length-capped at the source. Numbers, not
            # assertions — the statement carries no instruction to change
            # behavior beyond what the loop's selection already rewards.
            parts.append(f"\n{cost_statement}")
        return "\n".join(parts)

    # -- API ---------------------------------------------------------------
    def plan(
        self,
        parent_summary: Optional[Dict[str, Any]] = None,
        parents: Optional[List[Dict[str, Any]]] = None,
        parent_feedback: Optional[Dict[str, Any]] = None,
        evaluator_issues: Optional[List[Dict[str, Any]]] = None,
        config: Any = None,
        node_id: Any = None,
        broker: Any = None,
        task_brief: Optional[str] = None,
        trajectory_genids: Optional[List[Any]] = None,
        receipt: Optional[Dict[str, Any]] = None,
        parent_predicted_score: Optional[float] = None,
        parent_benchmark_score: Optional[float] = None,
        patch_retry_k: int = 2,
        max_tool_calls: int = 40,
        tool_repeat_limit: Optional[int] = None,
        cost_statement: str = "",
        require_deep_patch: bool = False,
        response_contract: Optional[str] = None,
        carried_over: Optional[List[Dict[str, Any]]] = None,
        challenges: Optional[List[Dict[str, Any]]] = None,
        parent_challenges: Optional[List[Dict[str, Any]]] = None,
        challenge_results: Optional[List[Dict[str, Any]]] = None,
        proof_cases: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if parent_feedback is not None and not validate_feedback(parent_feedback):
            raise ValueError("incompatible feedback schema_version")

        task_design = config if isinstance(config, dict) else {}
        if parent_challenges is not None and challenges is not None and parent_challenges != challenges:
            raise ValueError("conflicting challenge projections")
        parent_challenges = parent_challenges if parent_challenges is not None else challenges
        episode_challenges = any("defect_class" in row for row in (parent_challenges or []))
        plan_ctx = PlanContext(config=task_design, node_id=node_id, output_dir=self.output_dir)
        # CHALLENGES awaiting an answer (docs/21 §4): framework-injected so the
        # `respond_challenge` tool can check ids and the instruction can list
        # them. `challenges` is never writable by a tool -- the model answers
        # them, it does not choose them.
        plan_ctx.challenges = [dict(c) for c in (parent_challenges or []) if isinstance(c, dict)]
        plan_ctx.configure_challenge_responses(
            [row.get("challenge_id") for row in (parent_challenges or [])])
        # F4/C1: the framework's output contract rides the design context so
        # the AUTHOR sees it at the point of rewriting the task prompt
        # (soft constraint: known to exist; not a set_config-writable key).
        oc = ({"text": str(response_contract),
               "source": "framework; read-only, outside set_config keys"}
              if response_contract else None)
        design_ctx = DesignContext(role="task", config=task_design, node_id=node_id,
                                   output_contract=oc)
        tok_plan = set_plan_context(plan_ctx)
        tok_design = set_design_context(design_ctx)
        akey = self.access_key(node_id)
        tok_access = (set_access_context(broker, "planner", akey,
                                         trajectory_genids=trajectory_genids,
                                         seat="plan",
                                         session_cm_mode=getattr(self, "session_cm_mode", None))
                      if broker is not None else None)
        traj = self.session_trajectory(node_id)
        attempts = 0
        rejected = None
        exhausted = False
        challenge_response_retry = False
        # Receipt aggregation (§4.1): a session spans SEVERAL chat runs (main
        # + rejection retries); last_run_info only remembers the LAST one, so
        # a token stop / tool-cap stop in an early run was masked by a
        # successful later one. OR the flags across the session's runs.
        tb_exhausted_any = False
        truncated_any = False

        def _absorb_run_flags() -> None:
            nonlocal tb_exhausted_any, truncated_any
            _info = getattr(self, "last_run_info", {}) or {}
            tb_exhausted_any = tb_exhausted_any or bool(_info.get("token_budget_exhausted"))
            truncated_any = truncated_any or bool(_info.get("truncated"))

        try:
            hist = self.run(
                self._plan_instruction(
                    parent_summary or {}, parent_feedback, evaluator_issues,
                    parents, task_brief, receipt,
                    parent_predicted_score, parent_benchmark_score,
                    cost_statement=cost_statement,
                    deny_deep=bool(getattr(broker, "deny_deep", False))
                    if broker is not None else False,
                    shallow_prompt_only=bool(getattr(broker, "shallow_prompt_only", False))
                    if broker is not None else False,
                    disable_shallow=bool(getattr(broker, "disable_shallow", False))
                    if broker is not None else False,
                    require_deep_patch=require_deep_patch,
                    carried_over=carried_over,
                    # Proof challenges are handled individually by default G2,
                    # not combined into the ordinary tool-planning conversation.
                    parent_challenges=[c for c in (parent_challenges or []) if "defect_type" not in c],
                    challenge_results=challenge_results),
                max_tool_calls=max_tool_calls, tool_repeat_limit=tool_repeat_limit,
                trajectory_file=traj)
            _absorb_run_flags()

            self._default_proof_rules(task_design, parent_challenges or [], proof_cases,
                                      plan_ctx, traj)

            if parent_challenges:
                expected = {str(row.get("challenge_id")) for row in parent_challenges}
                received = {str(row.get("challenge_id"))
                            for row in plan_ctx.challenge_responses}
                missing = sorted(expected - received)
                if missing:
                    challenge_response_retry = True
                    hist = self.run(
                        "# Challenge response ledger incomplete\n"
                        "Record exactly one `respond_challenge` response for each "
                        "missing challenge_id below. This is a response-only pass: "
                        "do not edit the task, change config, or call other tools.\n"
                        + json.dumps(missing, ensure_ascii=False),
                        msg_history=hist,
                        **({"tools_available": ["respond_challenge"]}
                           if episode_challenges else {}),
                        max_tool_calls=(min(max_tool_calls, len(missing) + 1)
                                        if episode_challenges else max_tool_calls),
                        tool_repeat_limit=tool_repeat_limit, trajectory_file=traj)
                    _absorb_run_flags()

            def _build_patch() -> tuple[str, str]:
                """Return ``(patch, refusal)``.

                ``refusal`` is non-empty when the build itself said NO: the
                session's workspace and the committed baseline changed the SAME
                region, so ``build_patch_from_workspace`` refuses rather than
                emit a valid-looking diff that reverts the other side. Treated
                like a validation rejection so the agent is TOLD (and can retry
                with ``refresh=true``) instead of silently losing its edit.
                """
                if broker is None:
                    return "", ""
                if not has_deep_write(design_ctx.records + plan_ctx.records):
                    return "", ""
                # No catch — a patch-BUILD failure must never masquerade as
                # a legitimate empty patch. Any failure (unreadable workspace /
                # repo file, a builder defect) propagates and fails the session;
                # the loop then marks the generation planner_failed (B-level)
                # instead of applying a semantically wrong diff.
                report: dict = {}
                if hasattr(broker, "build_patch"):
                    patch = broker.build_patch("planner", akey, seat="plan",
                                               report=report)
                else:
                    patch = build_patch_from_workspace(broker, "planner", akey,
                                                      report=report)
                conflicts = report.get("conflicts") or []
                if not conflicts:
                    return patch, ""
                return "", (
                    "# Patch refused (baseline moved)\n"
                    "Your workspace copy and the committed baseline both changed the same "
                    "region of: " + ", ".join(str(c.get("path")) for c in conflicts)
                    + ". Re-request those paths with request_source_access(refresh=true) "
                    "and redo the edit on the fresh baseline.")

            patch_str, refusal = _build_patch()
            if require_deep_patch and not patch_str and not refusal:
                hist = self.run(
                    "# Deep probe not yet satisfied\n"
                    "No task-source diff was produced. Inspect the task source and "
                    "make one small behavior-changing source edit if a responsible "
                    "change is available. If it is not, state that clearly and stop; "
                    "do not fabricate a patch or repeat shallow edits.",
                    msg_history=hist, max_tool_calls=max_tool_calls,
                    tool_repeat_limit=tool_repeat_limit, trajectory_file=traj)
                _absorb_run_flags()
                attempts += 1
                patch_str, refusal = _build_patch()
            last_hash = None
            for attempt in range(patch_retry_k + 1):
                patch_str, refusal = _build_patch()
                if refusal:
                    ok, reason = False, refusal
                elif not patch_str or not self.code_root:
                    rejected = None
                    break
                elif broker is not None and hasattr(broker, "check_patch"):
                    ok, reason = broker.check_patch(patch_str, role="planner", seat="plan")
                else:
                    ok, reason = code_repo.check_patch(
                        self.code_root, patch_str, role="planner", seat="plan")
                if ok:
                    rejected = None
                    break
                rejected = reason
                h = hash(patch_str or reason)
                if h == last_hash or attempt >= patch_retry_k:
                    exhausted = True
                    break
                last_hash = h
                hist = self.run(
                    "# Patch rejected\nYour previous code patch was rejected by validation:\n"
                    f"{reason}\nFix the problem, then stop. Do not repeat the same action.",
                    msg_history=hist, max_tool_calls=max_tool_calls,
                    tool_repeat_limit=tool_repeat_limit, trajectory_file=traj)
                _absorb_run_flags()
                attempts += 1
        finally:
            reset_plan_context(tok_plan)
            reset_design_context(tok_design)
            if tok_access is not None:
                reset_access_context(tok_access)

        records = design_ctx.records + plan_ctx.records
        warn_dropped_workspace_edits(broker, "planner", akey, records,
                                     self.output_dir, patch_str,
                                     exhausted=exhausted, rejected=rejected)
        return {
            "records": records,
            "responses": plan_ctx.responses,
            "challenge_responses": plan_ctx.challenge_responses,
            "challenge_response_retry": challenge_response_retry,
            "config": task_design,
            "patch": "" if rejected else patch_str,
            "patch_proposed": patch_str,
            "patch_rejection": rejected,
            "deep_probe_required": require_deep_patch,
            "deep_probe_patch_proposed": bool((patch_str or "").strip()),
            "attempts": attempts,
            "truncated": truncated_any,
            "budget_exhausted": exhausted,
            # Reserved cost keys (docs/10 §10): the per-session token soft stop
            # fired in THIS session (ANY of its runs — evidence: the session
            # trajectory's token_budget_stop rows). The receipt's budget.kind
            # rides this.
            "token_budget_exhausted": tb_exhausted_any,
        }

    def self_improve(self, recent: Optional[Dict[str, Any]] = None, broker: Any = None,
                     max_tool_calls: int = 30, trajectory_genids: Optional[List[Any]] = None,
                     patch_retry_k: int = 2, tool_repeat_limit: Optional[int] = None):
        from gan.framework.trajectory import outer_session_index
        # seat="self_improve": the self seat writes OUTER-level files, so the
        # prompt must list ITS OWN sessions (not the plan/evaluate ones).
        sessions = outer_session_index(self.output_dir,
                                       getattr(self, "traj_outer", None) or self.outer,
                                       "planner", seat="self_improve")
        sess_line = json.dumps(sessions, ensure_ascii=False) if sessions else "[]"
        rr = render_receipt((recent or {}).get("receipt"))
        cost_stmt = str((recent or {}).get("cost_statement") or "")
        # docs/19 §12.14/§12.17 feedback: a failed CM module (assembly OR
        # policy) is a to-do for THIS session (stem + where + reason);
        # measured facts, never text dumps.
        cm_rep = (recent or {}).get("cm_assembly") or {}
        cm_pol = (recent or {}).get("cm_policy") or {}
        instruction = (
            "Improve YOURSELF (the planner's own design) using only design operators "
            "(`set_prompt`/`set_config`/`select_component`/`deselect_component`/`set_param`; "
            "deep changes need `request_source_access`). You may also extend your own "
            "config's keys: `add_config_key` declares a new planner-config key (its "
            "`consumer` must be a registered planner tool that reads it; declaration "
            "and consumer land in the same patch) and `add_config_value` extends a "
            "declared enum key. Goal: plan better task agents over "
            "the long run. "
            "Do not repeat the same tool call; when done, stop.\n"
            f"\n## Your session trajectories this outer (use read_session_trajectory)\n{sess_line}\n"
            + ((f"\n## Your context-manager assembly (framework-measured; fix it with "
                f"`request_source_access` + `edit_source`)\n"
                f"{json.dumps(cm_rep, ensure_ascii=False)}\n") if cm_rep else "")
            + ((f"\n## Your context-manager policy (framework-measured; fix it with "
                f"`request_source_access` + `edit_source`)\n"
                f"{json.dumps(cm_pol, ensure_ascii=False)}\n") if cm_pol else "")
            + (("\n" + rr + "\n") if rr else "")
            + ((f"\n{cost_stmt}\n") if cost_stmt else "")
            + f"\nRecent outcomes: {json.dumps({k: v for k, v in (recent or {}).items() if k not in ('receipt', 'cost_statement')}, ensure_ascii=False)[:2000]}"
        )
        # B-group ablation notes (docs/11): inform the planner up front so it
        # does not burn tool calls on surfaces frozen for this run.
        if getattr(broker, "deny_deep", False):
            instruction += _DENY_DEEP_NOTE
        if getattr(broker, "shallow_prompt_only", False):
            instruction += _SHALLOW_PROMPT_ONLY_NOTE
        if getattr(broker, "disable_shallow", False):
            instruction += _DISABLE_SHALLOW_NOTE
        # Scaffold (design context, self-seat access, session run, patch retry
        # loop, result contract) is shared with the evaluator in
        # Role._self_improve_session; only the instruction above is
        # planner-specific (generic structured outcomes dump — costs ride
        # inside ``recent``, docs/10 §11.5 B5).
        return self._self_improve_session(
            instruction, broker=broker, max_tool_calls=max_tool_calls,
            trajectory_genids=trajectory_genids, patch_retry_k=patch_retry_k,
            tool_repeat_limit=tool_repeat_limit)
