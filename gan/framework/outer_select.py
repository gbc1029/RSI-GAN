"""Outer-level parent selection (docs/14 §5.2, §5.6).

Two-level sampling tournament over the MOME archive, followed by a
restore→heal→amplitude-check loop: the selected supernode's designs are written
back, healed against the current roles HEAD, and rejected (rolled back) when
healing strips too many of the parent's components — with a bounded retry and a
chain-fallback (return None) when nothing applies.
"""
from __future__ import annotations

import random
from copy import deepcopy
from typing import Any, Dict, List, Optional

from gan.framework import paths
from gan.framework.archive import MomeArchive
from gan.framework.supernode import load_supernode


def role_code_compatibility(supernode: Optional[Dict[str, Any]],
                             roles_root: Optional[str]) -> tuple[bool, Dict[str, Any]]:
    """Check that archived role designs belong to the current role code HEAD."""
    if not roles_root:
        return True, {"checked": False, "reason": "no_roles_root"}
    commits = (supernode or {}).get("code_commits")
    if not isinstance(commits, dict):
        return False, {"checked": True, "reason": "missing_code_commits"}
    expected = {
        role: str(commits.get(role) or "")
        for role in ("planner", "evaluator")
    }
    if any(not value for value in expected.values()):
        return False, {"checked": True, "reason": "missing_role_commit",
                       "expected": expected}
    try:
        from gan.framework import code_repo
        current = str(code_repo.current_commit(roles_root))
    except Exception as exc:  # noqa: BLE001 -- incompatible is safer than guessing
        return False, {"checked": True, "reason": "current_role_commit_unavailable",
                       "error": str(exc)[:300], "expected": expected}
    mismatches = {role: {"archived": value, "current": current}
                  for role, value in expected.items() if value != current}
    if mismatches:
        # In the legacy single-tree layout task commits and role commits share
        # one HEAD. A descendant containing only task commits is compatible:
        # ownership rules guarantee it did not change role source. Any
        # self-improve commit, or a broken/non-ancestor history, remains
        # incompatible and is rejected conservatively.
        if (str((supernode or {}).get("code_layout") or "") == "single"
                and len(set(expected.values())) == 1):
            archived = next(iter(expected.values()))
            try:
                from gan.framework import code_repo
                if code_repo.is_ancestor(roles_root, archived, current):
                    history = code_repo.rev_range_with_subject(
                        roles_root, archived, current)
                    if history and all(
                            not str(subject).startswith("self-improve ")
                            for _sha, subject in history):
                        return True, {"checked": True, "current": current,
                                      "mode": "single_task_descendant",
                                      "archived": archived}
            except Exception:  # noqa: BLE001 -- compatibility must fail closed
                pass
        return False, {"checked": True, "reason": "role_code_commit_mismatch",
                       "mismatches": mismatches}
    return True, {"checked": True, "current": current,
                  "planner": expected["planner"],
                  "evaluator": expected["evaluator"]}


def select_parent(archive: MomeArchive, rng: random.Random,
                  tournament_k: int = 3,
                  exclude: Optional[set] = None,
                  evaluator_fitness: Optional[Dict[int, float]] = None
                  ) -> Optional[Dict[str, Any]]:
    """Two-level sampling tournament (docs/14 §5.2).

    Level 1 draws a uniformly-random non-empty cell; level 2 draws a random
    elite from that cell's Pareto frontier. The highest $F_p$ (tie-break $F_e$)
    over ``tournament_k`` draws wins. Returns the entry (with ``cell``) or None.

    ``exclude`` = set of outer ids in the cooldown window (漏洞 10): those
    elites are skipped; if that empties the pool, the exclusion is relaxed.
    """
    exclude = set(exclude or [])
    cells = archive.nonempty_cells()
    candidates = []
    for ck in cells:
        elite = [e for e in archive.cells[ck]["elite"]
                 if e.get("outer") not in exclude]
        if elite:
            candidates.append((ck, elite))
    if not candidates:
        # relax: every candidate is in cooldown -> allow reuse
        candidates = [(ck, archive.cells[ck]["elite"]) for ck in cells]
    if not candidates:
        return None
    picked = []
    for _ in range(int(tournament_k)):
        ck, elite = rng.choice(candidates)
        picked.append({**rng.choice(elite), "cell": ck})
    evaluator_fitness = evaluator_fitness or {}
    def evaluator_score(entry: Dict[str, Any]) -> float:
        value = evaluator_fitness.get(int(entry.get("outer")), entry.get("fitness_e"))
        return float(value) if isinstance(value, (int, float)) else float("-inf")
    return max(picked, key=lambda e: (
        e.get("fitness_p") if e.get("fitness_p") is not None else float("-inf"),
        evaluator_score(e) if e.get("outer") is not None else float("-inf"),
    ))


def restore_role_design(output_dir: str, role: str, cfg: Optional[Dict[str, Any]],
                        roles_root: Optional[str], writer: Any,
                        tool_overlap_threshold: float = 0.5) -> Optional[Dict[str, Any]]:
    """Restore + heal one role's design (docs/14 §5.6); returns a report or None.

    The report carries ``stripped`` (heal removals), ``tool_overlap`` (Jaccard
    of the parent's component list surviving the heal) and ``too_divergent``.
    The restored+healed design is persisted (ledger-guarded) BEFORE the verdict,
    so the caller must roll back on ``too_divergent`` (see ``select_and_restore``).
    """
    if not isinstance(cfg, dict):
        return None
    from gan.design.store import DesignStore
    from gan.framework import task_execution as tx

    store = DesignStore(paths.design_root(output_dir), writer=writer)
    cfg = deepcopy(cfg)
    store.save(cfg, role)  # ledger-guarded; raises -> caller rolls back
    before_tools = list(cfg.get("tools") or [])
    stripped = (tx.heal_design_keys(cfg, role, roles_root)
                + tx.heal_design_slots(cfg, role, roles_root))
    if stripped:
        store.save(cfg, role)  # persist the healed design
    after_tools = list(cfg.get("tools") or [])
    if before_tools:
        overlap = len(set(before_tools) & set(after_tools)) / len(before_tools)
    else:
        overlap = 1.0
    too_divergent = bool(stripped) and overlap < tool_overlap_threshold
    return {"role": role, "stripped": stripped, "tool_overlap": overlap,
            "too_divergent": too_divergent}


def select_and_restore(output_dir: str, archive: MomeArchive,
                       roles_root: Optional[str], writer: Any,
                       rng: random.Random, tournament_k: int = 3,
                       max_tries: int = 3, tool_overlap_threshold: float = 0.5,
                       exclude: Optional[set] = None,
                       apply_candidate: Optional[Any] = None,
                       rollback_candidate: Optional[Any] = None,
                       evaluator_fitness: Optional[Dict[int, float]] = None) -> tuple:
    """Pick a parent and restore its designs; returns (supernode, report).

    ``report`` = {"outer", "reports", "tries"}; the returned supernode is None
    on cold start / all-divergent (chain fallback). A divergent candidate is
    rolled back to the pre-attempt designs before the next try. ``exclude`` =
    cooldown outer ids passed through to the tournament.

    ``apply_candidate(sn, outer) -> bool`` runs BEFORE the heal and is how the
    caller switches the role CODE to the candidate's commit (split layout,
    docs/20 §8.6): healing must see the tree the design was written against.
    It must be atomic — False means "this candidate has no usable code" and
    nothing was changed. ``rollback_candidate()`` undoes the last successful
    apply whenever the candidate is rejected (divergent) or selection gives up,
    so code and design can never be left from different outers.

    ``evaluator_fitness`` is the delayed challenge credit recomputed by the
    caller at selection time; it is a ranking input only (the second key of
    ``select_parent``), unrelated to the code-pairing policy.

    Pairing policy by layout: SPLIT passes ``apply_candidate`` and switches the
    role code to the candidate's commit, so ``role_code_compatibility`` MUST NOT
    also reject the candidate (its "first edition, design-only" check is the
    SINGLE-layout fallback); SINGLE passes no callback and keeps the rejection.
    """
    from gan.design.store import DesignStore

    store = DesignStore(paths.design_root(output_dir), writer=writer)
    backup: Dict[str, Optional[Dict[str, Any]]] = {}
    for role in ("planner", "evaluator"):
        try:
            backup[role] = store.load(role)
        except Exception:  # noqa: BLE001 -- advisory
            backup[role] = None

    # Tracks whether a candidate's CODE half is currently applied, so the
    # give-up path cannot roll back a state that was never entered (the loop
    # also holds its own guard; this keeps the CONTRACT here explicit).
    applied = {"code": False}

    def rollback() -> None:
        for role, cfg in backup.items():
            if cfg is not None:
                try:
                    store.save(cfg, role)
                except Exception:  # noqa: BLE001 -- advisory
                    pass
        # Code is rolled back AFTER the designs (reverse of the apply order:
        # code first, then the heal). Never let a missing callback leave the
        # design from one outer and the code from another — and never fire it
        # twice for one candidate.
        if applied["code"] and rollback_candidate is not None:
            applied["code"] = False
            try:
                rollback_candidate()
            except Exception:  # noqa: BLE001 -- advisory, verdict still stands
                pass

    tried: List[Dict[str, Any]] = []
    attempted_outers = set(exclude or set())
    attempted_candidates = set()
    for _ in range(int(max_tries)):
        entry = select_parent(
            archive, rng, tournament_k, exclude=attempted_outers,
            evaluator_fitness=evaluator_fitness)
        if entry is None:
            rollback()
            return None, {"outer": None, "reports": [], "tries": tried,
                          "reason": "no_candidate"}
        if entry["outer"] in attempted_candidates:
            break
        attempted_candidates.add(entry["outer"])
        attempted_outers.add(entry["outer"])
        sn = load_supernode(output_dir, entry["outer"])
        # Single layout (no independent role repo) cannot switch code: keep the
        # conservative "design-only" compatibility gate. Split layout supplies
        # apply_candidate, which checks out the candidate's role commit before
        # the heal, so the pre-switch check would reject every cross-outer
        # candidate before the code can be aligned. Never let both block.
        if apply_candidate is None:
            compatible, compatibility = role_code_compatibility(sn, roles_root)
            if not compatible:
                tried.append({"outer": entry["outer"],
                              "reason": compatibility.get("reason", "incompatible_code"),
                              "code_compatibility": compatibility})
                continue
        else:
            compatibility = {"checked": False,
                             "reason": "code_switched_by_apply_candidate"}
        designs = (sn or {}).get("designs")
        if not isinstance(designs, dict) or not isinstance(designs.get("planner"), dict):
            tried.append({"outer": entry["outer"], "reason": "no designs"})
            continue
        # Switch the role CODE first (split layout) so the heal below judges the
        # design against the tree it was actually written for. A candidate whose
        # code is unavailable is skipped without touching the designs.
        if apply_candidate is not None:
            reason = None
            try:
                usable = bool(apply_candidate(sn, entry["outer"]))
            except Exception as e:  # noqa: BLE001 -- a candidate problem, not a run one
                usable = False
                reason = f"code_error: {type(e).__name__}: {e}"[:200]
            if not usable:
                tried.append({"outer": entry["outer"],
                              "reason": reason or "code_unavailable"})
                continue
            applied["code"] = True
        reports = []
        ok = True
        for role in ("planner", "evaluator"):
            rep = restore_role_design(output_dir, role, designs.get(role),
                                      roles_root, writer, tool_overlap_threshold)
            if rep is None:
                ok = False
                reports.append({"role": role, "reason": "no design"})
            else:
                reports.append(rep)
                if rep.get("too_divergent"):
                    ok = False
        if ok:
            return sn, {"outer": entry["outer"], "reports": reports,
                        "tries": tried, "code_compatibility": compatibility}
        tried.append({"outer": entry["outer"], "reason": "divergent", "reports": reports})
        rollback()
    rollback()
    reasons = {str(item.get("reason")) for item in tried}
    reason = ("all_incompatible_code" if tried and reasons <= {
        "missing_code_commits", "missing_role_commit",
        "current_role_commit_unavailable", "role_code_commit_mismatch"
    } else "all_divergent")
    return None, {"outer": None, "reports": [], "tries": tried,
                  "reason": reason}
