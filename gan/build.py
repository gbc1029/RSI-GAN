"""Factory: assemble a runnable GanLoop from config + a domain."""
from __future__ import annotations

import json
import os
import shutil
import time
from typing import List, Optional

# P (docs/19 §12.57): headroom over the longest single frame-free operation.
# Rationale for 300s: a healthy reasoning call was observed at 150-350s, so the
# watchdog must not fire on a slow-but-legitimate call, while still catching a
# wedged child within one outer step.
_CM_INACTIVITY_MARGIN_S = 300.0

# MIRROR of ``agent/llm.py:LLM_RETRY_MAX_TIME_S`` -- the litellm retry budget.
# It has to enter the inactivity bound because a retrying call is ONE
# frame-free stretch: the child writes its ``llm_call`` row only after the
# whole retry sequence ends (measured 2026-11-11: ``attempts: 3,
# duration_s: 198``). The two numbers are kept in sync by
# ``scripts/local/test_llm_retry_budget.py``; a silent drift either kills
# healthy seats (watchdog too low) or hides a hung one (too high).
_LLM_RETRY_BUDGET_S = 300.0

from gan.framework.access import AccessBroker
from gan.framework import models as model_registry
from gan.framework import paths


def validate_challenge_sampling_capacity(
    num_samples: int, base_anchor_k: int, challenge_max_k: int,
    random_min: int = 10,
) -> None:
    """Fail fast when the worst-case train draw cannot keep random coverage."""
    if int(num_samples) <= 0:
        return
    available = int(num_samples) - int(base_anchor_k) - int(challenge_max_k)
    if available < 0:
        raise ValueError(
            "challenge.max_k plus fixed train anchors exceeds num_samples: "
            f"{challenge_max_k} + {base_anchor_k} > {num_samples}")
    if available < int(random_min):
        raise ValueError(
            "challenge capacity leaves fewer than the required random train "
            "questions: "
            f"num_samples={num_samples}, base_anchor_k={base_anchor_k}, "
            f"challenge_max_k={challenge_max_k}, random_min={random_min}, "
            f"available_random={available}")


from gan.framework.frozen import deny_paths as frozen_deny_paths
from gan.framework.loader import load_gan_loop_config
from gan.framework.role_process import RoleProcess
from gan.design import initial_config
from gan.design.store import DesignStore
from gan.framework.loop import GanLoop
from gan.framework.task_runner import DomainTaskRunner


def _seed_self_designs(output_dir: str, drop_eval_points: Optional[List[str]] = None, ledger_writer=None) -> None:
    """First-time initialization of planner/evaluator self-designs.

    An existing design file is AUTHORITATIVE — including deliberately empty
    selections (``tools: []``) or an empty prompt — and is never rewritten.
    Only a MISSING file is seeded. An UNPARSEABLE file is kept aside as
    ``config.json.corrupt-<ts>`` (forensics) and then re-seeded (self-heal, so a
    corrupt file cannot crash-loop the per-outer worker). Safe to call any number
    of times (``build_gan_loop`` runs once per outer worker).
    """
    store = DesignStore(paths.design_root(output_dir), writer=ledger_writer)
    for role in ("planner", "evaluator"):
        path = store.path(role)
        if os.path.exists(path):
            try:
                store.load(role)
                continue  # valid existing design: authoritative, do not touch
            except Exception as e:
                # The reseed is a deliberate availability trade-off (a
                # corrupt config must not crash-loop the per-outer worker), but
                # it silently RESETS this role's evolution -- that must be LOUD:
                # one structured event + one stderr line, with the corrupt file
                # kept aside as .corrupt-<ts> for forensics.
                corrupt_backup = shutil.copy2(path, f"{path}.corrupt-{int(time.time())}")
                try:
                    from utils import trajectory_log as _tlog
                    _tlog.append(paths.events_path(output_dir), {
                        "type": "self_design_reseeded", "role": role,
                        "path": os.path.abspath(path), "backup": corrupt_backup,
                        "error": str(e)[:300]})
                except Exception as le:  # noqa: BLE001 -- audit write: stderr covers
                    print(f"[WARN] self_design_reseeded event write failed: {le}")
                print(f"[WARN] {role} design file unparseable ({type(e).__name__}: {e}); "
                      f"reseeded to gen-0 seed — this role's evolution was reset "
                      f"(backup: {corrupt_backup})")
        # schema defaults + seed prompt; initial_config applies the non-empty
        # guard, so a missing/blank seed can no longer blank the prompt.
        cfg = initial_config(role)
        # Capability tools are optional but selected by default (evolvable
        # later); the single ``tools`` slot, name-keyed registry. BOTH roles
        # preselect their full registry at gen-0 (unification): the planner's
        # seed prompt promises the ctx_* faces, but an empty tools slot meant
        # the promise was false at gen-0 while the evaluator's was true.
        if role in ("planner", "evaluator"):
            from gan.registries.loader import load_registry_for_role
            reg = load_registry_for_role(role)
            if role == "evaluator":
                drop = set(drop_eval_points or [])
                # E-group ablation (docs/11): seed WITHOUT the dropped eval_points.
                # Only affects a MISSING design file; an existing design file is
                # authoritative and is never rewritten (change the drop list by
                # deleting the design file or deselecting manually).
                cfg["tools"] = [n for n in reg.names() if n not in drop]
            else:
                cfg["tools"] = reg.names()
        store.save(cfg, role)


def ensure_code_root(repo_root: str, output_dir: str) -> str:
    """Materialize the per-run code tree once (idempotent across re-entry).

    Raises when the tree was deleted externally (``.git`` gone while the code
    manifest is still present): silently re-materializing an initial tree would
    lose every evolution commit and pin invisible dead refs; the resume checkout
    would then fail silently and run on the wrong base. The operator must
    either restore the tree or explicitly reset the run.
    """
    from gan.framework import code_repo as code_repo_mod
    cr = paths.code_root(output_dir)
    manifest = paths.code_manifest(output_dir)
    if not os.path.isdir(os.path.join(cr, ".git")):
        if os.path.exists(manifest):
            raise RuntimeError(
                f"per-run code tree {cr} is missing (.git deleted) while {manifest} "
                f"still exists — refusing to silently re-materialize an initial tree "
                f"(evolution commits / task_* / outer_*_base refs would be lost and "
                f"resume would silently run on the wrong base). Restore the code tree "
                f"or delete the checkpoint + manifest to start over."
            )
        commit = code_repo_mod.materialize(repo_root, cr)
        code_repo_mod.write_manifest(output_dir, {
            "layout": "single",
            "commit": commit,
            "repo_root": os.path.abspath(repo_root),
        })
    return cr


def ensure_roots(repo_root: str, output_dir: str, layout: str = "single"):
    """Materialize the per-run code layout once (idempotent); single or split (docs/12)."""
    from gan.framework import code_repo as code_repo_mod
    from gan.framework.repo_roots import RepoRoots

    if layout == "split":
        base_dir = paths.base_root(output_dir)
        task_dir = paths.task_root(output_dir)
        roles_dir = paths.roles_root(output_dir)
        manifest = code_repo_mod.read_manifest(output_dir)
        task_git = os.path.join(task_dir, ".git")
        roles_git = os.path.join(roles_dir, ".git")
        if not (os.path.isdir(task_git) and os.path.isdir(roles_git)):
            if manifest.get("layout") == "split":
                raise RuntimeError(
                    f"split code repos missing ({task_dir} / {roles_dir}) while "
                    f"{paths.code_manifest(output_dir)} declares split layout — "
                    f"refusing to silently re-materialize. Restore the repos or "
                    f"delete the checkpoint + manifest to start over."
                )
            # Legacy single archive -> one-time migration (docs/12 §13.3): the
            # old single tree keeps its git history as the task repo; roles/base
            # are derived from it. Anything else materializes a fresh split tree.
            migrated = False
            if (manifest.get("layout") == "single"
                    and os.path.isdir(os.path.join(paths.code_root(output_dir), ".git"))):
                commits = code_repo_mod.migrate_single_to_split(repo_root, output_dir)
                migrated = True
            else:
                commits = code_repo_mod.materialize_split(repo_root, base_dir, task_dir, roles_dir)
            code_repo_mod.write_manifest(output_dir, {
                "layout": "split",
                "repo_root": os.path.abspath(repo_root),
                "base": {"path": base_dir},
                "task": {"commit": commits["task"]},
                "roles": {"commit": commits["roles"]},
                "planner": {"commit": commits["roles"]},
                "evaluator": {"commit": commits["roles"]},
            })
            if migrated:
                try:
                    from utils import trajectory_log as _tlog
                    _tlog.append(paths.events_path(output_dir), {
                        "type": "migration_event", "from_layout": "single",
                        "to_layout": "split", "task_commit": commits["task"],
                        "roles_commit": commits["roles"]})
                except Exception:  # noqa: BLE001 -- audit write: never fail the run
                    pass
        return RepoRoots(base=base_dir, task=task_dir, roles=roles_dir, layout="split")

    code_root = ensure_code_root(repo_root, output_dir)
    return RepoRoots.single(code_root)


def build_gan_loop(
    repo_root: str,
    output_dir: str,
    domains: List[str],
    subset: str = "_filtered_100_train",
    num_samples: int = 2,
    cfg_overrides: Optional[dict] = None,
    preflight: bool = False,
    code_repo: bool = True,
    layout: Optional[str] = None,
    sample_seed_base: Optional[int] = None,
    anchor_ids: Optional[list] = None,
    eval_anchor_ids: Optional[list] = None,
    eval_episode_ids: Optional[list] = None,
    eval_episodes_per_task: int = 0,
) -> GanLoop:
    cfg = load_gan_loop_config(cfg_overrides)
    # Domain shape checks: `domains` is required input with NO default (the only
    # default lives in scripts/run_gan.py). Empty/multi fail fast before anything
    # is materialized; multi-domain evaluation is not implemented yet.
    if not domains or not [d for d in domains if str(d).strip()]:
        raise ValueError(f"domains is required and must be non-empty (got {domains!r}); "
                         f"refusing to run without an explicit task domain")
    if len(domains) != 1:
        raise ValueError(f"domains accepts exactly one domain (got {domains}); "
                         f"multi-domain evaluation is not implemented yet")
    domain = str(domains[0]).strip()
    if not domain:
        raise ValueError(f"domains parses to an empty domain (got {domains!r})")
    challenge_enabled = bool(cfg.get("challenge.enabled", False)) \
        and domain == "imo_proof"
    if challenge_enabled and int(num_samples) > 0:
        from gan.framework.challenge_questions import challenge_limits
        challenge_max_k, challenge_random_min = challenge_limits(cfg, domain)
        if challenge_max_k < 1:
            raise ValueError("IMO challenge.max_k must be positive when enabled")
        base_anchor_k = len(dict.fromkeys(str(q) for q in (anchor_ids or [])))
        validate_challenge_sampling_capacity(
            num_samples, base_anchor_k, challenge_max_k * (2 if cfg.get("challenge.mode", "qid_replay") == "anchored_generation" else 1),
            random_min=max(0, challenge_random_min))
    repo_root = os.path.abspath(repo_root)

    # Per-domain token budgets (docs/10 §10): domains.yaml token_budget_per_gen
    # overrides the loop.yaml global (cost.token_budget_per_gen) -- resolved
    # ONCE here (build knows the single domain) and threaded explicitly to the
    # two consumers: the runner's reserved-key clamp ceiling and the loop's
    # cost-statement reference line. Per-question enforcement travels via the
    # runner's apply_domain_token_budget (domain_cfg is re-resolved there).
    from gan.framework.loader import load_registry as _load_registry
    from gan.framework.loader import resolve_domain as _resolve_domain
    from gan.framework.task_execution import effective_token_budget_per_gen
    _domain_cfg = _resolve_domain(_load_registry(), domain)
    token_budget_per_gen = effective_token_budget_per_gen(_domain_cfg, cfg)

    # Single source: gan/framework/models.yaml (no env, no fallback, no overrides).
    # resolve_entry() validates the call parameters at STARTUP (unknown
    # reasoning_effort values fail here, not as a mid-run gateway 400).
    t_entry = model_registry.resolve_entry("gan.task")
    p_entry = model_registry.resolve_entry("gan.planner")
    e_entry = model_registry.resolve_entry("gan.evaluator")
    t_model, t_effort = t_entry["model"], t_entry.get("reasoning_effort")
    p_model, p_effort = p_entry["model"], p_entry.get("reasoning_effort")
    e_model, e_effort = e_entry["model"], e_entry.get("reasoning_effort")

    os.makedirs(output_dir, exist_ok=True)
    # B46 step-1 gate (docs/7 appendix 26): one WriterToken per run, minted at
    # the single assembly point and threaded explicitly to every guarded
    # writer (scores / design stores / checkpoints). Never exported via env,
    # never stored module-global.
    from gan.framework.ledger import open_run as _ledger_open_run
    ledger_writer = _ledger_open_run(output_dir)
    _seed_self_designs(output_dir, drop_eval_points=list(
        cfg.get("ablation.evaluator_drop_eval_points") or []),
        ledger_writer=ledger_writer)

    code_root = None
    roots = None
    if code_repo:
        # Layout precedence: explicit arg > existing code manifest (resume
        # auto-detect) > loop.yaml code_layout > single. An explicit arg that
        # contradicts the persisted manifest is a hard error — the operator must
        # omit layout to resume the run as its manifest declares.
        from gan.framework import code_repo as code_repo_mod
        manifest_layout = code_repo_mod.read_manifest(output_dir).get("layout")
        if layout is None:
            layout = manifest_layout or cfg.get("loop.code_layout", "single")
        elif manifest_layout and manifest_layout != layout:
            raise ValueError(
                f"layout={layout!r} conflicts with the existing code manifest "
                f"(layout={manifest_layout!r}); omit layout to auto-detect")
        if layout not in ("single", "split"):
            raise ValueError(f"layout must be 'single' or 'split' (got {layout!r})")
        roots = ensure_roots(repo_root, output_dir, layout)
        if layout == "split":
            # The derived overlay is what role processes and the harness run on;
            # authoritative source lives in base/task/roles (see docs/12).
            from gan.framework.compose import build_composed_view
            code_root = paths.compose_root(output_dir)
            build_composed_view(roots.base, roots.task, roots.roles, code_root)
        else:
            code_root = roots.task

    # The loop owns the composed-view lifecycle (rebuild after each task/roles
    # commit or checkout), but the task runner applies the task patch INSIDE
    # its run; hand it a late-bound callback so the view is fresh before the
    # harness launches.
    loop_holder: dict = {}

    def _rebuild_view() -> None:
        lp = loop_holder.get("loop")
        if lp is not None:
            lp._rebuild_composed_view()

    # Fresh role instances per outer generation (design + tools + chat + workspace).
    # The loop's per-instantiation attempt id rides along so the role binds its
    # OUTER-level trajectory file to the attempt-keyed name at construction
    # (session content and stop records share one file; see loop._refresh_roles).
    # CM-03 L2-01 + P (docs/19 §12.57): seat-call inactivity watchdog.
    #
    # WHAT IT MEASURES: the parent's reader touches the watchdog on EVERY
    # child frame (traj_row / event / broker_call / error / result). The seat
    # child forwards every trajectory append as a `traj_row`, and the per-call
    # `llm_call` sidecar lives under the trajectory tree — so each LLM call
    # (successful OR failed) emits a frame, and so does each tool call.
    #
    # CORRECTION (2026-11-11): the frame-free stretch of an LLM call is NOT just
    # one attempt. The child writes the `llm_call` row only after the WHOLE
    # retry sequence finishes (measured: `attempts: 3, duration_s: 198`), so a
    # retrying call is frame-free for up to ``retry_budget + one attempt``.
    # Leaving the retry budget out of the bound was harmless only while it was
    # 120 s against a 300 s margin; once it became 300 s the omission would put
    # a legitimate retrying call exactly ON the watchdog. The bound therefore
    # names all three terms.
    #
    # Hence: retry budget + max(client budget, tool budget) + margin, DERIVED
    # instead of a magic 900, and an explicitly configured value below the
    # bound REFUSES the run — raising a budget above the watchdog used to
    # silently kill healthy sessions.
    _llm_budget = float(os.environ.get("GAN_LLM_TIMEOUT_S")
                        or cfg.get("loop.llm_client_timeout_s", 600))
    _tool_budget = float(cfg.get("loop.tool_call_timeout_s", 600))
    _min_inactivity = (_LLM_RETRY_BUDGET_S + max(_llm_budget, _tool_budget)
                       + _CM_INACTIVITY_MARGIN_S)
    _configured_inactivity = cfg.get("loop.role_inactivity_timeout_s")
    role_inactivity_timeout_s = (float(_configured_inactivity)
                                 if _configured_inactivity else _min_inactivity)
    if role_inactivity_timeout_s < _min_inactivity:
        raise ValueError(
            f"loop.role_inactivity_timeout_s={role_inactivity_timeout_s:g}s is "
            f"below the frame-free bound {_min_inactivity:g}s "
            f"(max(llm_client_timeout_s={_llm_budget:g}, "
            f"tool_call_timeout_s={_tool_budget:g}) + margin "
            f"{_CM_INACTIVITY_MARGIN_S:g}s): a single legitimate LLM or tool "
            f"call would be killed as a stalled seat. Raise the watchdog to at "
            f"least {_min_inactivity:g}s or lower the budgets (docs/19 §12.57).")

    def _planner_factory(outer: int, attempt: str, instance: Optional[str] = None):
        return RoleProcess("planner", p_model, output_dir,
                           instance=(instance or f"outer_{outer}"),
                           code_root=code_root, attempt_id=attempt,
                           reasoning_effort=p_effort,
                           inactivity_timeout_s=role_inactivity_timeout_s)

    def _evaluator_factory(outer: int, attempt: str, instance: Optional[str] = None, initial_seat=None):
        return RoleProcess("evaluator", e_model, output_dir, initial_seat=initial_seat,
                           instance=(instance or f"outer_{outer}"),
                           code_root=code_root, attempt_id=attempt,
                           reasoning_effort=e_effort,
                           inactivity_timeout_s=role_inactivity_timeout_s)

    runner = DomainTaskRunner(
        repo_root=repo_root,
        output_dir=output_dir,
        domain=domain,
        subset=subset,
        num_samples=num_samples,
        default_model=t_model,
        # Task-child transport: the effort rides the task env (single-purpose
        # process; mirrors GAN_LLM_TIMEOUT_S). Explicit allowlists in
        # gan/framework/task_execution.py, domains/harness.py and
        # domains/task_worker.py carry it into the sandbox.
        reasoning_effort=t_effort,
        code_root=code_root,
        task_repo=roots.task if (roots is not None and layout == "split") else None,
        rebuild_view=_rebuild_view,
        sample_seed_base=sample_seed_base,
        anchor_ids=anchor_ids,
        # Reserved cost-key ceiling (docs/10 §10): bounds the task design's
        # per-question token budget (clamped into the design snapshot by
        # DomainTaskRunner before persist; cost.token_budget_per_gen --
        # per-domain override resolved above).
        token_budget_per_gen=token_budget_per_gen,
        ledger_writer=ledger_writer,
    )
    # Dedicated runner for the fixed-root evaluation (docs/14 §5.5). It runs the
    # run-persistent EVALUATION question set: a held-out subset, fixed ids,
    # never re-sampled -- so every supernode's ``benchmark.val_mean`` is measured
    # on exactly the same questions and ``fitness_p`` compares like with like.
    # Without this set the evaluation falls back to the main-line runner, whose
    # question draw changes per eval genid (i.e. per outer, incomparable).
    eval_runner = None
    eval_ids = [str(q) for q in (eval_anchor_ids or [])]
    # EPISODE domains carry a second, mutually exclusive shape: a frozen list of
    # ``<task>#<seed>`` ids plus the PER-TASK episode count the harness must run
    # for every task. ``len(eval_episode_ids)`` is tasks x N, so it can NOT feed
    # ``num_samples`` the way a question list does (that would tell every
    # evaluation round to run N x tasks episodes per task).
    eval_ep_ids = [str(q) for q in (eval_episode_ids or [])]
    eval_per_task = int(eval_episodes_per_task or 0)
    eval_subset = str(cfg.get("eval.subset") or "") or subset
    if eval_ep_ids:
        if eval_per_task <= 0:
            raise ValueError(
                f"episode evaluation plan ({len(eval_ep_ids)} ids) needs "
                f"eval.episodes_per_task > 0 (got {eval_per_task})")
        eval_runner = DomainTaskRunner(
            repo_root=repo_root,
            output_dir=output_dir,
            domain=domain,
            subset=eval_subset,
            num_samples=eval_per_task,
            default_model=t_model,
            reasoning_effort=t_effort,
            code_root=code_root,
            task_repo=roots.task if (roots is not None and layout == "split") else None,
            rebuild_view=_rebuild_view,
            # No per-genid seed and no main-line anchors: the frozen episode plan
            # IS the selection rule (the broker replays it for eval_outer* scopes).
            sample_seed_base=None,
            anchor_ids=[],
            fixed_episode_ids=eval_ep_ids,
            fixed_episodes_per_task=eval_per_task,
            token_budget_per_gen=cfg.get("cost.token_budget_per_gen"),
            ledger_writer=ledger_writer,
        )
    elif eval_ids:
        if len(eval_ids) > int(num_samples):
            # The root-side task broker pins ``num_samples`` for every harness
            # launch and the harness re-slices a provided questions.csv by it,
            # so an over-sized evaluation set would be silently truncated.
            raise ValueError(
                f"evaluation question set ({len(eval_ids)}) is larger than "
                f"num_samples ({num_samples}): the harness would silently "
                f"truncate it. Raise num_samples or lower eval.anchor_k.")
        eval_runner = DomainTaskRunner(
            repo_root=repo_root,
            output_dir=output_dir,
            domain=domain,
            subset=eval_subset,
            num_samples=len(eval_ids),
            default_model=t_model,
            reasoning_effort=t_effort,
            code_root=code_root,
            task_repo=roots.task if (roots is not None and layout == "split") else None,
            rebuild_view=_rebuild_view,
            # No per-genid seed and no main-line anchors: the fixed id list IS
            # the selection rule (prepare_questions_by_ids bypasses sampling).
            sample_seed_base=None,
            anchor_ids=[],
            fixed_question_ids=eval_ids,
            token_budget_per_gen=cfg.get("cost.token_budget_per_gen"),
            ledger_writer=ledger_writer,
        )
    # Grants/diffs are against the per-run code baseline when code_repo is on;
    # only the parent harness receives repo_root for loading benchmark labels.
    broker = AccessBroker(
        code_root or repo_root, output_dir,
        deny_paths=frozen_deny_paths(),
        deny_deep=bool(cfg.get("source_access.deny_deep", False)),
        deep_view_only=bool(cfg.get("ablation.deep_view_only", False)),
        shallow_prompt_only=bool(cfg.get("ablation.shallow_prompt_only", False)),
        disable_shallow=bool(cfg.get("ablation.disable_shallow", False)),
        # R2 (design-write limit, not an ablation arm): a prompt write whose
        # SURVIVAL (matched chars / previous length) is below the threshold is a
        # wholesale rewrite and is refused. 0.0 = gate off. The legacy
        # ``min_similarity`` key is accepted as a fallback for older configs; the
        # growth cap (multiple of the previous length per single write, 0 = off)
        # makes the old ratio metric's implicit anti-bloat side effect explicit.
        prompt_rewrite_min_survival=float(
            cfg.get("design.prompt_rewrite_min_survival",
                    cfg.get("design.prompt_rewrite_min_similarity", 0.0)) or 0.0),
        prompt_rewrite_max_growth=float(
            cfg.get("design.prompt_rewrite_max_growth", 0.0) or 0.0),
        max_files=int(cfg.get("source_access.max_files_per_grant", 500)),
        max_bytes=int(cfg.get("source_access.max_bytes_per_grant", 50 * 1024 * 1024)),
        roots=roots,
    )
    loop = GanLoop(
        output_dir, domains, cfg,
        task_runner=runner,
        eval_runner=eval_runner,
        # Main-line anchor core (R4 stagnation metric): the only part of the
        # per-generation question sample that is identical across generations.
        anchor_ids=list(anchor_ids or []),
        broker=broker,
        planner_factory=_planner_factory,
        evaluator_factory=_evaluator_factory,
        code_root=code_root,
        ledger_writer=ledger_writer,
        roots=roots,
        token_budget_per_gen=token_budget_per_gen,
    )
    loop_holder["loop"] = loop
    # explicit runtime record of the model configuration actually used
    model_keys = ["gan.task", "gan.planner", "gan.evaluator"]
    if domain == "imo_proof" and cfg.get("challenge.enabled", False):
        model_keys.append("domains.imo_challenge_adjudication")
        if cfg.get("challenge.mode", "qid_replay") == "anchored_generation":
            model_keys.extend(["domains.imo_problem_verification", "domains.imo_probe_adjudication"])
    loop.log_event({"type": "model_config", **model_registry.describe(model_keys)})
    if code_root:
        loop.log_event({"type": "code_init", "code_root": code_root, "layout": layout})
    # Repair a persisted role design that names something the committed tree
    # cannot deliver (strip + forensic copy + report), BEFORE the integrity probe
    # so that probe sees the repaired tree. Non-fatal by design: the design file
    # is an agent-authored, losslessly repairable object, and it outlives the
    # session (aborting would refuse service without undoing anything).
    from gan.framework import preflight as preflight_mod
    design_repair = preflight_mod.repair_dangling_designs(
        paths.design_root(output_dir), code_root=code_root,
        writer=ledger_writer)
    if design_repair["stripped"] or design_repair["errors"]:
        loop.log_event({"type": "design_dangling_stripped", "stage": "preflight",
                        **design_repair})
        # the owning role learns about it in its next self receipt
        for s in design_repair["stripped"]:
            loop.preflight_design_stripped.setdefault(s["role"], []).append(s)
    # Registry/toolset integrity. Pure local check (filesystem + AST, no model calls),
    # so unlike the optional model probe it runs by default — a broken registry
    # otherwise degrades silently: invalid/orphan components are skipped by
    # selection/assembly/loading without any error. Set `loop.toolset_preflight: false`
    # to log-only (escape hatch for an already-dirty code tree). The
    # always-on files are checked too, split by owner: a broken FROZEN plumbing
    # file is fatal here, a role's own tool is reported and handed back to it.
    tool_results = preflight_mod.preflight_tools(code_root=code_root)
    loop.log_event({"type": "preflight_tools", "results": tool_results})
    if not preflight_mod.tools_ok(tool_results):
        if cfg.get("loop.toolset_preflight", True):
            raise RuntimeError(f"toolset preflight failed: {tool_results}")
        loop.log_event({"type": "preflight_tools_warning",
                        "hint": "loop.toolset_preflight=false; not failing fast"})
    if preflight:
        preflight_keys = ["gan.task", "gan.planner", "gan.evaluator"]
        if challenge_enabled and cfg.get("challenge.mode", "qid_replay") == "anchored_generation":
            preflight_keys.extend(["domains.imo_problem_verification", "domains.imo_probe_adjudication"])
        results = preflight_mod.preflight(preflight_keys)
        loop.log_event({"type": "preflight", "results": results})
        if not preflight_mod.all_ok(results):
            raise RuntimeError(f"model preflight failed: {results}")
    return loop
