"""Canonical output-directory layout (FRAMEWORK, frozen).

Everything a run writes lives under ONE of the main buckets:

    <output_dir>/
      ckpt/        recovery + state
        checkpoint.json            latest snapshot (overwritten, atomic)
        outer_<N>.json             immutable per-outer snapshot (canonical; a RE-RUN
                                   of the same outer archives outer_<N>_<ms>.json)
        issues/ledger.json         cross-outer issue ledger keyed by the closed
                                   issue_key vocabulary (see issue_ledger)
        code/                      per-run git working tree holding the evolvable code
        code.json                  code-tree manifest (see code_repo)
        design/                    role designs (the evolvable *state*)
          planner/config.json
          evaluator/config.json
          task/<genid>/config.json
        design_drafts/             AUDIT-ONLY snapshots of each outer's
          <role>/outer_<N>_draft.json
                                   self-improve design DRAFT as the session
                                   ended (taken before the exit heal); NEVER a
                                   lineage parent -- the aligned state is
                                   design/<role>/config.json
      logs/        append-only logs
        events.jsonl
        task_tree.jsonl / planner_tree.jsonl / evaluator_tree.jsonl
        task_runner.log
      trajectory/  conversation / execution traces (JSONL, per instance)
        outer_<O>/
          planner.jsonl            (outer-level self-improvement; on a RE-RUN keyed
          evaluator.jsonl           by attempt: <role>__<attempt>.jsonl)
          <inner_genid>/
            task.jsonl
            planner.jsonl
            evaluator.jsonl
      scores/      quick score index
        scores.jsonl
      runs/<genid>/   small evidence (packet.json, eval.json, feedback_digest.md,
                      patch_receipt.json, patch_proposed.diff)
      work/<genid>/   EPHEMERAL run dir (repo copy, with .gan_runtime/{tools,knowledge,cm}
                      + cm_events.jsonl — the task child's seam-audit sidecar,
                      folded into logs/events.jsonl by DomainTaskRunner, §11.5)
                      -> pruned after run
      workspaces/<role>/...  granted source copies (cleared per outer)

This module is the single place that knows these paths; other framework modules
must go through it.
"""
from __future__ import annotations

import os
from typing import Optional


# -- ckpt -------------------------------------------------------------------
def ckpt_dir(output_dir: str) -> str:
    return os.path.join(output_dir, "ckpt")


def code_root(output_dir: str) -> str:
    """Per-run git working tree holding the evolvable code (see code_repo)."""
    return os.path.join(ckpt_dir(output_dir), "code")


def code_manifest(output_dir: str) -> str:
    return os.path.join(ckpt_dir(output_dir), "code.json")


def code_dir(output_dir: str) -> str:
    """Container of the per-run code roots (single tree, or base/task/roles)."""
    return os.path.join(ckpt_dir(output_dir), "code")


def compose_root(output_dir: str) -> str:
    """Split layout (docs/12): derived overlay base+task+roles (the composed view)."""
    return os.path.join(ckpt_dir(output_dir), "composed")


def base_root(output_dir: str) -> str:
    """Split layout (docs/12): read-only frozen base snapshot."""
    return os.path.join(code_dir(output_dir), "base")


def task_root(output_dir: str) -> str:
    """Split layout (docs/12): task-owned git repo."""
    return os.path.join(code_dir(output_dir), "task")


def roles_root(output_dir: str) -> str:
    """Split layout (docs/12): role-owned git repo (planner + evaluator)."""
    return os.path.join(code_dir(output_dir), "roles")


def supernodes_dir(output_dir: str) -> str:
    """Per-outer supernode records (docs/13)."""
    return os.path.join(ckpt_dir(output_dir), "supernodes")


def supernode_path(output_dir: str, outer: int | str) -> str:
    return os.path.join(supernodes_dir(output_dir), f"outer_{outer}.json")


def archive_dir(output_dir: str) -> str:
    """MOME archive (docs/14 §3.2): derived index over supernodes."""
    return os.path.join(ckpt_dir(output_dir), "archive")


def archive_path(output_dir: str) -> str:
    return os.path.join(archive_dir(output_dir), "mome.json")


def issues_dir(output_dir: str) -> str:
    """Cross-outer issue ledger (see gan/framework/issue_ledger.py)."""
    return os.path.join(ckpt_dir(output_dir), "issues")


def issues_ledger_path(output_dir: str) -> str:
    return os.path.join(issues_dir(output_dir), "ledger.json")


def challenges_dir(output_dir: str) -> str:
    """Framework-owned challenge ledger directory (docs/21 §8.1)."""
    return os.path.join(ckpt_dir(output_dir), "challenges")


def challenge_ledger_path(output_dir: str) -> str:
    return os.path.join(challenges_dir(output_dir), "ledger.json")


def checkpoint_latest(output_dir: str) -> str:
    return os.path.join(ckpt_dir(output_dir), "checkpoint.json")


def checkpoint_outer(output_dir: str, index: int) -> str:
    return os.path.join(ckpt_dir(output_dir), f"outer_{index}.json")


def design_root(output_dir: str) -> str:
    return os.path.join(ckpt_dir(output_dir), "design")


def design_drafts_dir(output_dir: str) -> str:
    """Audit-only design-draft snapshots (see ``design_draft_path``)."""
    return os.path.join(ckpt_dir(output_dir), "design_drafts")


def design_draft_path(output_dir: str, role: str, outer: int | str) -> str:
    """The self-improve design DRAFT of one outer, as the session left it.

    Written by the loop at the outer-exit heal (``GanLoop._heal_self_design``),
    which copies the role's design file BEFORE healing it. The two are the SAME
    bytes at that moment (nothing writes a role design between the session end
    and the exit heal), but only the healed ``design/<role>/config.json`` is
    inherited by the next outer. This snapshot answers "what did this
    self-improve attempt actually propose, and what did the heal then
    strip/restore?" -- audit / replay only, never loaded as a lineage parent.
    """
    return os.path.join(design_drafts_dir(output_dir), role,
                        f"outer_{outer}_draft.json")


# -- logs -------------------------------------------------------------------
def logs_dir(output_dir: str) -> str:
    return os.path.join(output_dir, "logs")


def events_path(output_dir: str) -> str:
    return os.path.join(logs_dir(output_dir), "events.jsonl")


def cost_sessions_path(output_dir: str) -> str:
    """Append-only per-session cost records (see gan/framework/cost_ledger.py).

    One line per recorded session (role/seat/outer/genid + usage sums). The
    per-generation evidence card is ``runs/<genid>/cost.json`` (written by the
    loop); this file is the append-only stream the cost statements read back
    ("your last <seat> session")."""
    return os.path.join(logs_dir(output_dir), "cost_sessions.jsonl")


# The task child's CM seam sidecar name. FIXED: the broker pins the child env
# statically and the harness binds it as ``/workspace/cm_events.jsonl``.
CM_EVENTS_NAME = "cm_events.jsonl"


def task_cm_events_path(run_dir: str, run_id: str) -> str:
    """Host path of the task child's CM seam-event sidecar (docs/10 §11.5).

    It lives in the harness OUTPUT tree (``<run_dir>/outputs/<run_id>/``),
    not next to the run-dir inputs, and that placement is FORCED by the
    sandbox: inside the harness namespace the run dir is a ``--ro-bind``
    while the output tree is a rw ``--bind``. The harness stages the sidecar
    (owned by the sandbox uid), binds it at ``/workspace/cm_events.jsonl``,
    and appends the child's lines back HERE after every question. Writing
    them next to the run dir was impossible by construction — the write
    failed with EROFS and the failure was invisible because the harness's
    stderr is discarded on a successful question (CM-02).

    Lives and dies with the pruned work dir; excluded from every patch
    (``_RUNTIME_SIDECARS``) because the output tree is the polyglot workspace.
    """
    return os.path.join(run_dir, "outputs", run_id, CM_EVENTS_NAME)


def tree_path(output_dir: str, name: str) -> str:
    return os.path.join(logs_dir(output_dir), f"{name}_tree.jsonl")


def log_file(output_dir: str, name: str) -> str:
    return os.path.join(logs_dir(output_dir), name)


# -- scores -----------------------------------------------------------------
def scores_path(output_dir: str) -> str:
    return os.path.join(output_dir, "scores", "scores.jsonl")


# -- trajectory -------------------------------------------------------------
def trajectory_root(output_dir: str) -> str:
    return os.path.join(output_dir, "trajectory")


def outer_traj_dir(output_dir: str, outer) -> str:
    return os.path.join(trajectory_root(output_dir), f"outer_{outer}")


def role_traj_dir(output_dir: str, outer, role: str, seat: str) -> str:
    return os.path.join(outer_traj_dir(output_dir, outer), "roles", role, seat)


def session_traj_file(output_dir: str, outer, genid: Optional[object], role: str,
                      attempt: Optional[str] = None,
                      seat: Optional[str] = None) -> str:
    """Path of one session's JSONL trajectory, creating its directory.

    Per-generation files are keyed by ``genid`` (unique across re-runs because the
    gen counter is restored from checkpoints). OUTER-level files (``genid=None``,
    i.e. the role's own plan/evaluate/self-improvement sessions) are keyed by the
    loop instantiation's ``attempt`` id -- passed to the role at CONSTRUCTION so
    every writer (session content, stop records, redaction) resolves one file --
    so re-running an outer never truncates or mixes a previous attempt's trace.
    It is a sibling FILE (not a directory) so ``outer_session_index`` (which
    treats every subdirectory of outer_<O> as a genid) is not polluted; readers
    (trajectory.read_session) merge the canonical and attempt-keyed siblings,
    newest first. Directly-constructed roles (no attempt id) keep the bare
    ``<role>.jsonl`` name.
    """
    if role != "task" and seat:
        base = role_traj_dir(output_dir, outer, role, seat)
        name = ((f"gen_{genid}.jsonl" if genid is not None else
                 f"outer__{attempt}.jsonl" if attempt else "outer.jsonl"))
        os.makedirs(base, exist_ok=True)
        return os.path.join(base, name)
    base = outer_traj_dir(output_dir, outer)
    if genid is not None:
        base = os.path.join(base, str(genid))
        name = f"{role}.jsonl"
    elif attempt:
        name = f"{role}__{attempt}.jsonl"
    else:
        name = f"{role}.jsonl"
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, name)


# -- generated mathematics --------------------------------------------------
def generated_questions_dir(output_dir: str) -> str:
    return os.path.join(ckpt_dir(output_dir), "generated_questions")

def generated_question_index_path(output_dir: str) -> str:
    return os.path.join(generated_questions_dir(output_dir), "index.json")

def generated_question_path(output_dir: str, qid: str) -> str:
    if not qid or os.path.basename(qid) != qid or ".." in qid:
        raise ValueError("invalid generated question id")
    return os.path.join(generated_questions_dir(output_dir), qid + ".json")

def challenge_generations_dir(output_dir: str) -> str:
    return os.path.join(ckpt_dir(output_dir), "challenge_generations")

def challenge_generation_path(output_dir: str, request_id: str) -> str:
    if not request_id or os.path.basename(request_id) != request_id or ".." in request_id:
        raise ValueError("invalid generation request id")
    return os.path.join(challenge_generations_dir(output_dir), request_id + ".json")

# -- other ------------------------------------------------------------------
def runs_dir(output_dir: str, genid: Optional[object] = None) -> str:
    base = os.path.join(output_dir, "runs")
    return os.path.join(base, str(genid)) if genid is not None else base


def work_dir(output_dir: str, genid: object) -> str:
    return os.path.join(output_dir, "work", str(genid))


def workspaces_dir(output_dir: str) -> str:
    return os.path.join(output_dir, "workspaces")


def role_logs_dir(output_dir: str, role: str, instance: str, seat: str) -> str:
    return os.path.join(output_dir, "logs", "roles", role, instance, seat)


def ensure(output_dir: str) -> None:
    os.makedirs(output_dir, exist_ok=True)
