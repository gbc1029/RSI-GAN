"""Base role: shared plumbing for planner / evaluator."""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from agent.base_agent import AgentSystem
from agent.llm_withtools import chat_with_agent
from gan.design.store import DesignStore
from gan.framework import paths
from gan.registries.loader import load_registry_for_role
from gan.tools.assembly import assemble_tools_dir_reported
from utils.soft_fail import soft_fail


def _load_failures(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Failure entries of a load report, classified by owner.

    Delegates to the single predicate/classifier source
    (``gan.tools.assembly.load_failures``); the ``_role``/``_code_root`` keys
    were stamped by ``_merge_load_report`` before this call.
    """
    from gan.tools.assembly import load_failures as _shared
    return _shared(report, role=str(report.get("_role") or ""),
                   code_root=report.get("_code_root"))


def warn_dropped_workspace_edits(broker, role: str, key: Any, records, output_dir: str,
                                 patch_str: str, *, exhausted: bool = False,
                                 rejected: Optional[str] = None) -> None:
    """Loud safety net for the silent-drop class.

    Two independent probes:

    1. **granted-root leftover** -- a session that left edits UNDER a granted
       path but built no patch has dropped them. The known cause was a deep
       tool that forgot to record its op; ``has_deep_write`` now covers the
       tools we ship, and this probe makes any future omission visible (one
       ``deep_edit_dropped`` event) instead of silent. The
       retry-exhausted / abandoned patch path is its own silent drop --
       ``patch_str`` is non-empty but DISCARDED wholesale, so when
       ``exhausted``/``rejected`` is passed the probe runs regardless of the
       gates: any workspace content then means edits that will not reach any
       commit.

    2. **gan-data outside every grant** -- the batch-23 guard now prevents
       blind edits ON granted copies, but files created OUTSIDE every granted
       path (knowledge md, catalog README, a new helper) never reach the patch
       builder's walk at all -- and probe 1 cannot see them either, precisely
       in the mixed sessions where a legal modify record also exists. Since
       the knowledge base is DATA (no registry gate will ever refuse its
       absence), a gan/-prefixed file that no grant covers and that the patch
       did not carry is reported SPECIFICALLY (`gan_data_left_unpatched`), so
       authoring a knowledge note never vanishes quietly. Files outside
       ``gan/**`` are scratch BY DESIGN and stay unprobed (no false alarms).

    Advisory only: a failure to compute either probe must never fail the
    session.
    """
    from gan.patch import build_patch_from_workspace, has_deep_write
    from utils.soft_fail import soft_fail
    forced = bool(exhausted or rejected)
    if broker is None:
        return
    # -- probe 1: granted-root leftover (unchanged semantics) ----------------
    if forced or not (patch_str or has_deep_write(records)):
        try:
            leftover = build_patch_from_workspace(broker, role, key)
        except Exception:  # noqa: BLE001 -- advisory probe must not fail the session
            leftover = ""
        if leftover:
            soft_fail(
                (f"{role}: workspace has {len(leftover)} bytes of deep edits that will not reach "
                 f"any commit"
                 + (f" -- the retry loop exhausted/abandoned the proposed patch"
                    if forced else
                    " but the session recorded no deep-write op")
                 + "; the edits were dropped"),
                event_path=paths.events_path(output_dir),
                event_type="deep_edit_dropped", role=role,
                phase=("exhausted" if forced else "no_record"),
            )
    # -- probe 2: gan/** files outside every granted path --------------------
    # Runs ALWAYS: the whole point is mixed sessions where the record-based
    # gates above are already closed.
    try:
        _warn_uncovered_gan_files(broker, role, key, output_dir, patch_str)
    except Exception:  # noqa: BLE001 -- advisory probe must not fail the session
        pass


def _warn_uncovered_gan_files(broker, role: str, key: Any, output_dir: str,
                              patch_str: str) -> None:
    """Report ``gan/**`` workspace files that NO granted path covers.

    The batch-23 edit guard protects edits ON granted copies; this closes the
    complementary hole: files created OUTSIDE every granted path never enter
    the patch builder's walk, and for DATA like the knowledge base no other
    gate (registry diff / orphan check) will ever refuse their absence. A
    `gan_data_left_unpatched` event keeps such authoring from vanishing
    quietly. Files outside ``gan/**`` are scratch by design -- never probed.
    """
    from gan.patch import build_patch_from_workspace
    from utils.soft_fail import soft_fail
    granted_paths = [str(g).replace("\\", "/").rstrip("/")
                     for g in (broker.granted_paths(role, key) or [])]
    pending = []
    for root, _dirs, files in os.walk(broker.src_dir(role, key)):
        for name in files:
            if name.endswith((".pyc", ".pyo")) or name.startswith("."):
                continue
            rel = os.path.relpath(os.path.join(root, name),
                                  broker.src_dir(role, key)).replace(os.sep, "/")
            if not rel.startswith("gan/"):
                continue
            covered = any(g and (rel == g or rel.startswith(g + "/"))
                          for g in granted_paths)
            if not covered:
                pending.append(rel)
    if not pending:
        return
    soft_fail(
        f"{role}: {len(pending)} file(s) under gan/** exist in the workspace but are "
        f"covered by NO granted path, so the session patch cannot carry them "
        f"and they will be dropped at the outer boundary: "
        f"{sorted(pending)[:8]}. If these were meant to land (knowledge note / "
        f"catalog file), re-request their parent directories with "
        f"intent='modify' and the next patch will carry them.",
        event_path=paths.events_path(output_dir),
        event_type="gan_data_left_unpatched", role=role,
        files=sorted(pending)[:20],
    )


class Role(AgentSystem):
    def __init__(
        self,
        role: str,
        model: str,
        output_dir: str,
        prompt_text: str = "",
        chat_history_file: Optional[str] = None,
        instance: Optional[str] = None,
        code_root: Optional[str] = None,
        attempt_id: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        ledger_writer: Optional[Any] = None,
    ):
        self.role = role
        # Thinking-intensity knob for this role's every LLM call (resolved from
        # gan/framework/models.yaml by the loop factory). Explicitly threaded --
        # planner/evaluator share one worker process, so env cannot separate
        # them. None -> gateway default (deliberately NO environment fallback).
        self.reasoning_effort = reasoning_effort
        self.output_dir = os.path.abspath(output_dir)
        self.code_root = code_root
        # Per-generation instance key (e.g. "outer_3"). A role instance is
        # refreshed every outer generation: fresh design load, fresh toolset,
        # fresh chat history. None keeps the legacy single-instance layout.
        self.instance = instance
        # Run-attempt id: keys the OUTER-level trajectory file so re-running an
        # outer never truncates a prior attempt. The GAN loop passes its per-
        # instantiation id at CONSTRUCTION so every writer (session content,
        # stop records, redaction) resolves the SAME attempt-keyed name; the
        # post-construction stamp in _refresh_roles stays as an idempotent
        # safety net for factories that ignored the argument.
        self.attempt_id = attempt_id
        self.seat = os.environ.get("GAN_ROLE_SEAT", "").strip() or None
        self.assembly_report: Optional[dict] = None  # last assembly report
        self.outer = None
        if instance and str(instance).startswith("outer_"):
            try:
                self.outer = int(str(instance).split("_")[1])
            except (IndexError, ValueError):
                self.outer = None
        # Trajectory-root label derived from the FULL instance tag (D1, field
        # audit small_1030_095410): main instances "outer_N" -> "N" (the
        # historical layout), suffixed instances "outer_N_eval" (outer-select
        # eval rounds) -> "N_eval", so the eval round's planner/evaluator
        # sessions and the archived task child land in their own
        # trajectory/outer_N_eval/ tree instead of the main-line seat dir.
        # Writers (session_trajectory) and the self seat's own-session read
        # face (session_outers) both resolve through this label.
        self.traj_outer = None
        if instance and str(instance).startswith("outer_"):
            label = str(instance).split("_", 1)[1]
            self.traj_outer = label or None
        self.prompt_text = prompt_text or ""
        # B46 step-1 gate: design saves go through the run's WriterToken
        # (threaded from build_gan_loop; None keeps read-only stores working).
        self.ledger_writer = ledger_writer
        self.design_store = DesignStore(paths.design_root(self.output_dir),
                                        writer=ledger_writer)
        self.registry = self._load_registry()
        chf = chat_history_file or self.default_chat_path(role)
        os.makedirs(os.path.dirname(chf), exist_ok=True)
        super().__init__(model=model, chat_history_file=chf)
        # tools = always-on (work/design/deep) + opt-in components selected by own design
        self.refresh_tools()

    # -- instance layout ---------------------------------------------------
    def _load_registry(self):
        if self.code_root:
            gan = os.path.join(self.code_root, "gan")
            return load_registry_for_role(
                self.role,
                registry_dir=os.path.join(gan, "registries"),
                components_dir=os.path.join(gan, "components"),
            )
        return load_registry_for_role(self.role)

    def instance_key(self) -> str:
        return self.instance or "default"

    def access_key(self, node_id=None):
        """Source-workspace key: one workspace per role *instance* (per outer)."""
        return self.instance or node_id

    def default_chat_path(self, role: str) -> str:
        # outer-level trajectory file (also used by self_improve)
        return self.session_trajectory(None)

    def session_trajectory(self, genid: Any = None) -> str:
        """JSONL trajectory file for one session (outer-level if genid is None)."""
        outer_label = self.traj_outer if self.traj_outer is not None else self.outer
        return paths.session_traj_file(self.output_dir, outer_label, genid, self.role,
                                       attempt=getattr(self, "attempt_id", None),
                                       seat=self.seat)

    def tools_dir_for(self) -> str:
        base = os.path.join(self.output_dir, "toolsets", self.role)
        if self.instance:
            base = os.path.join(base, self.instance)
        return os.path.join(base, self.seat) if self.seat else base

    def refresh_tools(self) -> str:
        """(Re)assemble this instance's toolset from the current design.

        Rebuilds from scratch so that deselected components actually disappear
        from ``tools_dir``.

        Every assembly also produces a REPORT (design claims vs actual),
        attached to the instance (``self.assembly_report`` — consumed by the
        loop's self-improve receipts) and audited as a ``toolset_assembled``
        event. An assembly gap is information for the role's NEXT design
        decision, never silence.
        """
        rpt = assemble_tools_dir_reported(
            self.role,
            self.tools_dir_for(),
            config=self.design_store.load(self.role),
            clear=True,
            code_root=self.code_root,
        )
        self.tools_dir = rpt["dest"]
        self.assembly_report = rpt
        try:
            from utils import trajectory_log as _tlog
            _tlog.append(paths.events_path(self.output_dir), dict(
                {"type": "toolset_assembled", "instance": self.instance}, **rpt))
        except Exception as e:  # noqa: BLE001 -- audit write must not break assembly
            print(f"[WARN] toolset_assembled event write failed: {e}")
        return self.tools_dir

    def current_prompt(self) -> str:
        cfg = self.design_store.load(self.role)
        return cfg.get("prompt") or self.prompt_text

    def _merge_load_report(self, path: str) -> None:
        """Fold the session's load outcome into ``assembly_report``.

        Best-effort and never fatal: the report is advisory evidence about the
        session's REAL toolset. When anything failed to load, the role also gets a
        loud event, and the failure list is split into agent-fixable items vs
        frozen-framework items so a consumer can route them correctly.
        """
        if not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                report = json.load(f)
        except Exception:  # noqa: BLE001 -- advisory
            return
        report["_role"] = self.role
        report["_code_root"] = self.code_root
        failed = _load_failures(report)
        report = {k: v for k, v in report.items() if not k.startswith("_")}
        report["failed"] = failed
        if self.assembly_report is None:
            self.assembly_report = {}
        self.assembly_report["load"] = report
        if not failed:
            return
        try:
            from gan.framework import paths as _paths
            from utils import trajectory_log as _tlog
            _tlog.append(_paths.events_path(self.output_dir), {
                "type": "role_tools_loaded", "role": self.role,
                "instance": self.instance, "loaded": report.get("loaded") or [],
                "failed": failed,
                "framework_failed": [f for f in failed
                                     if f.get("kind") == "always_on_frozen"],
            })
        except Exception:  # noqa: BLE001 -- audit write must not fail the session
            pass

    def run(
        self,
        instruction: str,
        msg_history: Optional[list] = None,
        tools_available: Any = "all",
        max_tool_calls: int = 40,
        trajectory_file: Optional[str] = None,
        tool_timeout_s: Optional[int] = None,
        tool_repeat_limit: Optional[int] = None,
        token_budget: Optional[int] = None,
        cm: Any = None,
    ):
        from gan.framework import execution_contract
        from gan.framework.context import get_eval_context
        platform = getattr(self, "framework_feedback", None) or {}
        eval_ctx = get_eval_context()
        facts = execution_contract.render(
            platform, revealed=bool(getattr(eval_ctx, "revealed", False)))
        full_msg = (f"{self.current_prompt()}\n\n{facts}\n\n# Task\n{instruction}"
                    if facts else f"{self.current_prompt()}\n\n# Task\n{instruction}")
        path = trajectory_file or getattr(self, "trajectory_file", None)
        # Reserved cost keys (docs/10 §10): per-session token soft stop. The
        # loop stamps ``session_token_budget`` on the instance (from the role's
        # own design, clamped by cost_keys) BEFORE the session it governs and
        # CLEARS it before self-improve, so the default applies only to the
        # intended seat -- exactly the ``tool_timeout_s`` stamp pattern. An
        # explicit argument always wins; callers that pass nothing get the
        # stamp; None (= nothing stamped) keeps the unlimited pre-C behaviour.
        # Sink for the LOAD outcome of this session's toolset. The assembly
        # report only proves what was copied; this catches the files that never
        # imported (or lost their tool API) and folds them into `assembly_report`
        # so the role's next session sees the real capability set.
        # CONCURRENCY: both the credential and the report sink travel as EXPLICIT
        # arguments -- Role sessions may now run in parallel threads, and any
        # process-global os.environ swap would let one session steal the other's
        # proxy token or redirect its load report (observed failure class).
        # Seat-aware sink: sandboxed seat workers write under their own
        # role+seat logs dir (per-seat write roots); legacy layout otherwise.
        if getattr(self, "seat", None) and self.instance:
            load_report_path = os.path.join(
                paths.role_logs_dir(self.output_dir, self.role, self.instance, self.seat),
                "tools_load.json")
        else:
            load_report_path = os.path.join(
                paths.logs_dir(self.output_dir),
                f"tools_load_{self.role}_{self.instance or 'default'}.json")
        # Scoped proxy credential for THIS role (framework-injected via env at
        # worker start; read-only here). Sent per call as an explicit api_key.
        proxy_token = os.environ.get(f"GAN_PROXY_{self.role.upper()}_TOKEN")
        chat_kwargs = {}
        if tool_repeat_limit is not None:
            chat_kwargs["tool_repeat_limit"] = tool_repeat_limit
        # Context-management session (docs/10 §11 D10): explicit arg > the
        # loop's per-session instance stamp (``cm_session``) > None. The loop
        # builds/stamps/clears it around each seat call (same pattern as
        # ``session_token_budget``); None keeps the chat loop seam-free.
        cm_session = cm if cm is not None else getattr(self, "cm_session", None)
        if cm_session is not None and cm_session.emit is None:
            # cm events ride the session trajectory (双记 second face; no
            # content, only refs/sizes/rules)
            try:
                from utils import trajectory_log as _tlog

                cm_session.emit = (lambda p: (lambda e: _tlog.append(
                    p, e)))(path)
            except Exception as e:  # noqa: BLE001 -- fail-open, must SPEAK
                # The session stays alive, but a sink that never attached
                # means the seam runs UNAUDITED (session._emit no-ops on
                # emit=None). That difference is exactly what the audit
                # stream exists to record — so it lands on events.jsonl
                # (no-silent-fail rule; a bare print is not durable).
                soft_fail(f"cm emit sink attach failed ({self.role}/"
                          f"{self.instance or 'default'}): {e}; this "
                          "session's cm events will not reach the "
                          "trajectory",
                          event_path=paths.events_path(self.output_dir),
                          event_type="cm_emit_sink_attach_failed",
                          role=self.role)
        if cm_session is not None:
            chat_kwargs["cm"] = cm_session
        # Session-scoped log target (docs/17 §16): `self.log` is bound at
        # CONSTRUCTION to the outer-level attempt-keyed file, so free-text
        # logging() calls inside the chat loop (budget stops, malformed-JSON
        # notices, truncation breakers...) used to land in the attempt sibling
        # while the session's structured records went to the per-generation
        # gen_<N>.jsonl -- one session's evidence split across two files, and
        # the sibling mixed every session of the instance (field audit
        # smoke_1030_204345). Rebind for exactly this chat call so content +
        # stop records share ONE file (the attempt-keying contract, extended
        # to per-generation sessions); out-of-session logs keep going to the
        # instance file. Safe under the parallel self-improve threads: they
        # run on DIFFERENT role instances (seat write surfaces are disjoint).
        # The self seat passes the same file -> no-op. Bonus: in-session logs
        # now ride the session file's redaction pass below.
        _prev_trajectory_file = self.trajectory_file
        _log_rebound = bool(path) and path != _prev_trajectory_file
        if _log_rebound:
            self.trajectory_file = path
        contract_token = execution_contract.bind(platform.get("contract"))
        try:
            hist, info = chat_with_agent(
                full_msg,
                model=self.model,
                msg_history=msg_history or [],
                logging=self.log,
                tools_available=tools_available,
                tools_dir=self.tools_dir,
                max_tool_calls=max_tool_calls,
                # Reserved cost key (docs/10 §10): explicit arg > the loop's
                # instance stamp > None (unlimited, pre-C behavior).
                max_total_tokens=(token_budget if token_budget is not None
                                  else getattr(self, "session_token_budget", None)),
                trajectory_file=path,
                reasoning_effort=self.reasoning_effort,
                api_key=proxy_token,
                load_report_path=load_report_path,
                # Per-CALL budget. Resolution order: explicit arg -> the
                # instance attribute the loop stamps (``loop.tool_call_timeout_s``)
                # -> the dispatch default (agent.llm_withtools, 600).
                tool_timeout_s=(tool_timeout_s if tool_timeout_s is not None
                                else getattr(self, "tool_timeout_s", None)),
                return_info=True,
                **chat_kwargs,
            )
        finally:
            execution_contract.reset(contract_token)
            if _log_rebound:
                self.trajectory_file = _prev_trajectory_file
        self._merge_load_report(load_report_path)
        # expose the last run's outcome (truncated/tool_calls) to callers
        self.last_run_info = info
        # redact the just-written session (frozen policy; consistent with task).
        # A redaction failure must NEVER leave the raw session file servable.
        # Semantics: one immediate retry (transient IO), then QUARANTINE -- the
        # raw file is renamed out of every reader's exact-name reach -- plus an
        # audit event and a stderr line. Deliberately NOT raised: the session's
        # design/eval work is sound; what fails closed here is the exposure
        # channel itself. (Switch to `raise` if the policy should bind the whole
        # session to redaction success.)
        if path:
            from gan.framework import trajectory as _traj
            last_err: Optional[Exception] = None
            for _redact_try in range(2):
                try:
                    _traj.redact_file(path)
                    break
                except Exception as e:
                    last_err = e
            if last_err is not None:
                quar = ""
                try:
                    quar = _traj.quarantine_unredacted(path, str(last_err))
                except Exception as qe:  # noqa: BLE001 -- quarantine must not mask
                    print(f"[ERROR] session quarantine failed for {path}: {qe}")
                try:
                    from gan.framework import paths as _paths
                    from utils import trajectory_log as _tlog
                    _tlog.append(_paths.events_path(self.output_dir), {
                        "type": "session_redaction_failed",
                        "path": os.path.abspath(path), "quarantined": quar,
                        "error": str(last_err)[:300]})
                except Exception:  # audit-log write failure: stderr covers it
                    pass
                print(f"[WARN] session redaction failed; quarantined={quar or 'FAILED'} "
                      f"-> {path}: {last_err}")
        return hist

    # AgentSystem ABC requires forward(); roles expose richer plan()/evaluate().
    def forward(self, instruction: str, msg_history: Optional[list] = None, **kwargs):
        return self.run(instruction, msg_history=msg_history, **kwargs)

    # -- role self-design (for self_improve) -------------------------------
    def self_design_path(self) -> str:
        return self.design_store.path(self.role)

    def load_self_config(self) -> dict:
        return self.design_store.load(self.role)

    def save_self_config(self, cfg: dict) -> str:
        return self.design_store.save(cfg, self.role)

    # -- self-improve scaffold (shared by planner/evaluator) ---------------
    def _self_improve_session(
        self,
        instruction: str,
        broker: Any = None,
        max_tool_calls: int = 30,
        trajectory_genids: Optional[List[Any]] = None,
        patch_retry_k: int = 2,
        tool_repeat_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Shared self-improve scaffold for planner/evaluator (unified batch).

        The ROLE-SPECIFIC part is the instruction, built by the caller: the
        two payloads are deliberately different (the planner dumps its
        structured ``recent`` outcomes; the evaluator gets the feedback-digest
        stream plus a dedicated per-session costs section, docs/10 §11.5 B5).
        Everything else — self design load, design context, self-seat access,
        the session run, the patch retry loop (hash-dedup + ``patch_retry_k``),
        the dropped-edit warning, the self-config save and the result
        contract — is identical for both roles and lives here. Exceptions
        propagate to the loop's ``self_improve_error`` classification exactly
        as before the unification.
        """
        from gan.framework.access import reset_access_context, set_access_context
        from gan.framework.context import (
            DesignContext,
            reset_design_context,
            set_design_context,
        )
        from gan.framework import code_repo
        from gan.patch import build_patch_from_workspace, has_deep_write

        cfg = self.load_self_config()
        dctx = DesignContext(role=self.role, config=cfg, node_id="self")
        tok = set_design_context(dctx)
        # Own-session visibility (read_session_trajectory face): this outer +
        # the previous outer (L65 ruling) — declared here like
        # trajectory_genids, never derived inside the tool. None (no outer
        # yet) keeps the tool's legacy current-outer derivation. Labels are
        # the instance-derived trajectory labels (D1): main "N", eval rounds
        # "N_eval"; a suffixed (eval-round) instance reads ONLY its own tree.
        # ONE rule (gan/framework/trajectory.declared_session_outers): the SAME
        # function the broker validates against, so what is declared and what is
        # served cannot drift (docs/19 §12.12 F2).
        from gan.framework.trajectory import declared_session_outers
        session_outers = declared_session_outers("self_improve", self.traj_outer,
                                                 self.outer)
        tok_access = (set_access_context(broker, self.role, self.access_key("self"),
                                         trajectory_genids=trajectory_genids,
                                         seat="self_improve",
                                         session_cm_mode=getattr(self, "session_cm_mode", None),
                                         session_outers=(frozenset(session_outers)
                                                         if session_outers else None))
                      if broker is not None else None)
        traj = self.session_trajectory(None)
        attempts = 0
        rejected = None
        # The retry loop's TWO stop facts, declared where they are observed and
        # carried as two independent booleans. They are DIFFERENT stories, and
        # both can be true at once (the last allowed attempt happened to repeat
        # itself), so collapsing them into one "exhausted" flag forced every
        # downstream consumer to reconstruct the cause from
        # ``attempts >= patch_retry_k`` -- a guess about a loop it cannot see:
        #   * patch_repeated     -- this rejection repeats the previous one
        #     (identical patch bytes, or an identical build refusal), so another
        #     retry could not change the outcome;
        #   * patch_retries_spent-- the retry budget itself is used up.
        patch_repeated = False
        patch_retries_spent = False
        patch_str = ""
        # Receipt aggregation (§4.1): OR the flags across the session's runs
        # (main + rejection retries) instead of reading only the last one.
        tb_exhausted_any = False
        truncated_any = False

        def _absorb_run_flags() -> None:
            nonlocal tb_exhausted_any, truncated_any
            _info = getattr(self, "last_run_info", {}) or {}
            tb_exhausted_any = tb_exhausted_any or bool(_info.get("token_budget_exhausted"))
            truncated_any = truncated_any or bool(_info.get("truncated"))

        try:
            hist = self.run(instruction, max_tool_calls=max_tool_calls,
                            tool_repeat_limit=tool_repeat_limit, trajectory_file=traj)
            _absorb_run_flags()

            def _build_patch() -> tuple[str, str]:
                """Return ``(patch, refusal)``.

                Non-empty ``refusal`` means the build said NO: the workspace and
                the committed baseline changed the SAME region, so the builder
                refuses instead of emitting a diff that reverts the other side.
                """
                if broker is None or not has_deep_write(dctx.records):
                    return "", ""
                # No catch — a patch build failure propagates (session ->
                # <role>_failed), never masquerades as a legitimate empty patch.
                report: dict = {}
                patch = build_patch_from_workspace(broker, self.role,
                                                   self.access_key("self"),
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

            last_hash = None
            for attempt in range(patch_retry_k + 1):
                patch_str, refusal = _build_patch()
                if refusal:
                    ok, reason = False, refusal
                elif not patch_str or not self.code_root:
                    rejected = None
                    break
                # Seat mode: the projected code view has no git metadata by
                # design (the authoritative per-run tree stays parent-only),
                # so validation must ride the role-broker RPC to the real
                # tree — same dispatch as the planner plan seat.
                elif broker is not None and hasattr(broker, "check_patch"):
                    ok, reason = broker.check_patch(patch_str, role=self.role,
                                                    seat="self_improve")
                else:
                    ok, reason = code_repo.check_patch(self.code_root, patch_str,
                                                       role=self.role,
                                                       seat="self_improve")
                if ok:
                    rejected = None
                    break
                rejected = reason
                h = hash(patch_str or reason)
                # ONE observation, TWO independent facts (see the flags above);
                # neither is derived later from `attempts`.
                repeated = (h == last_hash)
                retries_spent = (attempt >= patch_retry_k)
                if repeated or retries_spent:
                    patch_repeated = repeated
                    patch_retries_spent = retries_spent
                    break
                last_hash = h
                hist = self.run(
                    "# Patch rejected\nYour previous patch was rejected by validation:\n"
                    f"{reason}\nFix the problem, then stop. Do not repeat the same action.",
                    msg_history=hist, max_tool_calls=max_tool_calls,
                    tool_repeat_limit=tool_repeat_limit, trajectory_file=traj)
                _absorb_run_flags()
                attempts += 1
        finally:
            reset_design_context(tok)
            if tok_access is not None:
                reset_access_context(tok_access)
        warn_dropped_workspace_edits(broker, self.role, self.access_key("self"),
                                     dctx.records, self.output_dir, patch_str,
                                     exhausted=(patch_repeated
                                                or patch_retries_spent),
                                     rejected=rejected)
        self.save_self_config(cfg)
        return {"records": dctx.records, "self_design": self.self_design_path(),
                "patch": "" if rejected else patch_str, "patch_proposed": patch_str,
                "patch_rejection": rejected,
                "attempts": attempts, "truncated": truncated_any,
                "patch_repeated": patch_repeated,
                "patch_retries_spent": patch_retries_spent,
                "token_budget_exhausted": tb_exhausted_any}
