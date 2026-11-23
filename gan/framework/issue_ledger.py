"""Cross-outer issue ledger (FRAMEWORK, frozen): ``ckpt/issues/ledger.json``.

Why it exists
-------------
The evaluator's issue round-trip is per-round state: issues live on a node's
``meta.feedback`` and are consumed by the next round. At an outer boundary the
loop strips them (a parent selected from a DIFFERENT outer would otherwise carry
ids that collide with this outer's fresh ones), and a node's feedback only ever
holds ONE round's list -- so "what is still unfixed after six outers" had no
carrier at all. Every outer re-discovered the same defects.

This ledger is that carrier. It is keyed by the CLOSED vocabulary in
``gan/framework/issue_keys.py`` (not by ``issue_id``, which is a per-round
handle) and accumulates five observation kinds:

    raised          the evaluator reported this key in a round
    judged_fixed    a judge_fix verdict said the parent's issue was fixed
    judged_unfixed  ... said it was not
    stance          the planner's structured response_kind to the parent's issue
    retracted       the evaluator WITHDREW its own report before delivery

``retracted`` is a pure hygiene counter (docs/20 §6): a retracted issue is never
delivered, so it contributes no ``raised`` -- the key cannot be "kept alive" by a
self-admitted false report. It never moves ``status``.

Persistence is a guarded write (B46 step 1): decision-adjacent state goes
through the per-run ``WriterToken``, exactly like the supernode records.

Two derived facts matter downstream
-----------------------------------
``status`` is a pure reducer over the accumulated evidence:

* ``fixed``        -- the last judgement said fixed and nothing re-raised it;
* ``not_actionable`` -- enough ``out_of_scope``/``disputed`` stances with zero
  confirmed fixes. Re-routing such a key to the planner every round is what
  produced the ten-times-repeated cost issue in A0: it burns ``respond_issue``
  budget and teaches the evaluator that its findings are ignored;
* ``open``         -- everything else (the only thing carried forward).

``carried_over`` renders the open keys as a bounded, read-only block. It is not
a second judging channel: the carried rows deliberately carry no ``issue_id``,
no ``description`` and no ``suggested_fix`` -- the incumbent evaluator is
expected to re-detect the defect and write a FRESH prescription, because the old
one was written against an older design and older code.

Truth accounting
----------------
Judged observations may carry ``truth`` (from ``gan/framework/issue_checks.py``)
and ``claimed``. ``apply_round`` folds them into per-key ``verified`` / ``hits``
counters and into ``outer_stats[<outer>]``, which is what
``verdict_stability = hits / verified`` reads. ``unsupported`` counts issues
raised about a defect that was ALREADY absent in the parent (the finding was not
real); they are excluded from the ratio so a fabricated issue cannot buy a free
"correct: not fixed" hit.

Per-observation audit trail
---------------------------
``ledger.json`` is a DERIVED aggregate: it answers "how many verdicts hit" and
nothing else. Before this trail existed, the per-issue evidence behind those
counters -- which issue, what it claimed, what the checker saw on each side of
the pair, and whether the raise was ``unsupported`` -- was computed in
``loop._update_issue_ledger`` and then DISCARDED, so a run could report
``verdict_unsupported=4`` with no way to say which four, or on what facts.

``ckpt/issues/observations.jsonl`` (``paths.issues_observations_path``) is that
evidence: one JSONL row per FOLDED observation, written under the same
``WriterToken`` as the ledger. Rules:

* **one row per observation actually folded** -- the trail is emitted from the
  same validated list ``apply_round`` accumulates, so the two can never disagree
  about what was folded;
* **stable field set** (``_OBS_FIELDS``; absent value = ``null``) so an offline
  reader never has to guess: ``seq`` / ``ts`` / ``outer`` / ``genid`` /
  ``issue_id`` / ``key`` / ``kind`` / ``claimed`` / ``truth`` / ``unsupported``
  / ``state_before`` / ``state_after`` / ``stance``;
* **resume-safe by block replacement**: a re-folded outer replaces its OWN rows
  (never appends a second copy) while other outers' rows are preserved;
* **an empty fold never erases history**: ``apply_round`` with no valid
  observation leaves the file untouched -- a resumed outer that found nothing
  must not wipe the evidence it wrote before;
* **no free text** -- structured facts only, exactly like the ledger.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, Iterable, List, Optional

from gan.framework import paths
from gan.framework.issue_keys import (OWNER_FRAMEWORK, OTHER_KEY, is_retired,
                                      owner_of)
from gan.framework.ledger import guard_writer

LEDGER_VERSION = 1

_KIND_RAISED = "raised"
_KIND_FIXED = "judged_fixed"
_KIND_UNFIXED = "judged_unfixed"
_KIND_STANCE = "stance"
_KIND_RETRACTED = "retracted"
_KINDS = (_KIND_RAISED, _KIND_FIXED, _KIND_UNFIXED, _KIND_STANCE, _KIND_RETRACTED)

STATUS_OPEN = "open"
STATUS_FIXED = "fixed"
STATUS_NOT_ACTIONABLE = "not_actionable"

#: Stable field set of one observation row (JSONL). Every row carries ALL of
#: these keys (absent evidence is ``null``) so an offline reader never has to
#: tell "field missing" from "field not applicable". ``detail`` explains an
#: UNDECIDED row (``truth: null``): which side was unreadable and why
#: (``issue_checks.pair_note``), capped so the trail stays one line per row.
_OBS_FIELDS = ("seq", "ts", "outer", "genid", "issue_id", "key", "kind",
               "claimed", "truth", "unsupported", "state_before",
               "state_after", "stance", "detail")
_OBS_DETAIL_MAX = 240

_EMPTY: Dict[str, Any] = {"version": LEDGER_VERSION, "keys": {}}


# -- persistence -------------------------------------------------------------
def load(output_dir: str) -> Dict[str, Any]:
    """Read the ledger (an empty skeleton when absent or unreadable)."""
    p = paths.issues_ledger_path(output_dir)
    if not os.path.isfile(p):
        return {"version": LEDGER_VERSION, "keys": {}}
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001 -- a corrupt ledger must not kill the run
        return {"version": LEDGER_VERSION, "keys": {}}
    if not isinstance(data, dict) or not isinstance(data.get("keys"), dict):
        return {"version": LEDGER_VERSION, "keys": {}}
    data.setdefault("version", LEDGER_VERSION)
    return data


def _save(output_dir: str, data: Dict[str, Any], writer: Any) -> None:
    guard_writer(writer, "issue ledger")
    p = paths.issues_ledger_path(output_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


# -- per-observation audit trail ---------------------------------------------
def _read_observation_rows(path: str) -> List[Dict[str, Any]]:
    """Rows of the audit trail (a torn/foreign line is skipped, never fatal)."""
    rows: List[Dict[str, Any]] = []
    if not os.path.isfile(path):
        return rows
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001 -- audit sink, skip the line
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:  # noqa: BLE001 -- an unreadable trail is an empty trail
        return []
    return rows


def _obs_row(seq: int, ts: float, outer: Any, obs: Dict[str, Any]) -> Dict[str, Any]:
    """One audit row: the folded observation, normalised to ``_OBS_FIELDS``."""
    truth = obs.get("truth")
    row = {
        "seq": int(seq),
        "ts": round(float(ts), 3),
        "outer": outer,
        "genid": (str(obs["genid"]) if obs.get("genid") is not None else None),
        "issue_id": (str(obs["issue_id"]) if obs.get("issue_id") else None),
        "key": str(obs.get("key") or ""),
        "kind": str(obs.get("kind") or ""),
        # ``claimed`` / ``truth`` exist only on judged observations; a verdict
        # that the checker could NOT decide keeps ``truth: null`` and is still
        # written -- "unverifiable" is evidence too, and dropping it would make
        # the trail disagree with ``judged``.
        "claimed": (bool(obs["claimed"]) if "claimed" in obs
                    and obs.get("claimed") is not None else None),
        "truth": (bool(truth) if isinstance(truth, bool) else None),
        "unsupported": bool(obs.get("unsupported")),
        "state_before": obs.get("state_before"),
        "state_after": obs.get("state_after"),
        "stance": (str(obs["stance"]) if obs.get("stance") else None),
        # Only undecided rows carry text (see _OBS_FIELDS); compared verdicts
        # already say everything with state_before/state_after.
        "detail": (str(obs["detail"])[:_OBS_DETAIL_MAX]
                   if obs.get("detail") else None),
    }
    return {k: row.get(k) for k in _OBS_FIELDS}


def _log_observations(output_dir: str, *, outer: Any,
                      observations: List[Dict[str, Any]], writer: Any) -> int:
    """Append this outer's observations to the trail (block-replace per outer).

    The outer's OWN rows are replaced rather than appended: a resumed/retried
    outer folds its observations again, and a duplicate block would double-count
    every audit query. Other outers' rows are preserved untouched, so ``seq``
    stays monotonic across the run (it is the WRITE order; a replaced block moves
    to the tail).

    Returns the number of rows the file holds afterwards (0 when nothing was
    written and no trail existed).
    """
    guard_writer(writer, "issue observations")
    p = paths.issues_observations_path(output_dir)
    if not observations:
        # Nothing folded -> nothing to say. NEVER rewrite: an empty fold on a
        # resumed outer must not erase the evidence written by the first pass.
        return len(_read_observation_rows(p))
    rows = [r for r in _read_observation_rows(p)
            if str(r.get("outer")) != str(outer)]
    seq = max((int(r.get("seq") or 0) for r in rows), default=0)
    ts = time.time()
    for obs in observations:
        seq += 1
        rows.append(_obs_row(seq, ts, outer, obs))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, sort_keys=False) + "\n")
    os.replace(tmp, p)
    return len(rows)


def read_observations(output_dir: str, *, outer: Any = None, genid: Any = None,
                      kind: Any = None) -> List[Dict[str, Any]]:
    """Read the audit trail, optionally filtered (offline analysis / guards).

    Filters are equality on the stringified values, so ``outer=1`` and
    ``genid="g1/i-2"`` both work without the caller having to know the stored
    type. An absent/foreign/torn file reads as an empty list -- this is evidence
    recovery, never a hard gate.
    """
    rows = _read_observation_rows(paths.issues_observations_path(output_dir))
    if outer is not None:
        rows = [r for r in rows if str(r.get("outer")) == str(outer)]
    if genid is not None:
        rows = [r for r in rows if str(r.get("genid")) == str(genid)]
    if kind is not None:
        rows = [r for r in rows if str(r.get("kind")) == str(kind)]
    return rows


# -- accumulation ------------------------------------------------------------
def _blank(key: str) -> Dict[str, Any]:
    return {
        "key": key,
        "owner": owner_of(key),
        "raised": 0,
        # Self-admitted false reports (withdrawn before delivery). Hygiene
        # counter only -- it never feeds ``status`` and never counts as raised.
        "retracted": 0,
        "judged": 0,
        "judged_fixed": 0,
        # Truth accounting (gan/framework/issue_checks.py): ``verified`` counts
        # the judged pairs whose defect state could be mechanically decided on
        # BOTH sides; ``hits`` counts those where the evaluator's claim matched.
        # ``unsupported`` counts issues raised about a defect that was already
        # absent in the parent -- excluded from the metric on purpose.
        "verified": 0,
        "hits": 0,
        "unsupported": 0,
        "stances": {},
        "first_outer": None,
        "last_outer": None,
        "last_genid": None,
        "last_verdict": None,
        "status": STATUS_OPEN,
        "not_actionable_reason": None,
    }


def _apply_one(rec: Dict[str, Any], obs: Dict[str, Any], outer: Any) -> None:
    kind = str(obs.get("kind") or "").strip()
    genid = obs.get("genid")
    if genid is not None:
        rec["last_genid"] = str(genid)
    if outer is not None:
        rec["last_outer"] = outer
        if rec["first_outer"] is None:
            rec["first_outer"] = outer
    if kind == _KIND_RAISED:
        rec["raised"] = int(rec.get("raised") or 0) + 1
        # A re-raise AFTER a confirmed fix means the fix did not hold.
        if rec.get("last_verdict") == "fixed":
            rec["last_verdict"] = "reopened"
    elif kind == _KIND_FIXED:
        rec["judged"] = int(rec.get("judged") or 0) + 1
        rec["judged_fixed"] = int(rec.get("judged_fixed") or 0) + 1
        rec["last_verdict"] = "fixed"
    elif kind == _KIND_UNFIXED:
        rec["judged"] = int(rec.get("judged") or 0) + 1
        rec["last_verdict"] = "unfixed"
    elif kind == _KIND_RETRACTED:
        # Hygiene only: a withdrawn report is NOT a raise (the issue never
        # reached the planner) and must not move ``status``.
        rec["retracted"] = int(rec.get("retracted") or 0) + 1
    elif kind == _KIND_STANCE:
        stance = str(obs.get("stance") or "unspecified")
        stances = rec.get("stances")
        if not isinstance(stances, dict):
            stances = {}
        stances[stance] = int(stances.get(stance) or 0) + 1
        rec["stances"] = stances
    # Truth accounting rides the judged observations (the caller supplies it
    # from gan/framework/issue_checks.py; a missing ``truth`` stays unverified).
    if kind in (_KIND_FIXED, _KIND_UNFIXED):
        if obs.get("unsupported"):
            rec["unsupported"] = int(rec.get("unsupported") or 0) + 1
        truth = obs.get("truth")
        if isinstance(truth, bool):
            rec["verified"] = int(rec.get("verified") or 0) + 1
            if bool(obs.get("claimed")) == truth:
                rec["hits"] = int(rec.get("hits") or 0) + 1


def _classify(rec: Dict[str, Any], not_actionable_stances: int) -> None:
    """Derive ``status`` (a pure function of the accumulated counters)."""
    stances = rec.get("stances") or {}
    declined = int(stances.get("out_of_scope") or 0) + int(stances.get("disputed") or 0)
    raised = int(rec.get("raised") or 0)
    fixed = int(rec.get("judged_fixed") or 0)
    if declined >= int(not_actionable_stances) and fixed == 0 and raised >= 2:
        rec["status"] = STATUS_NOT_ACTIONABLE
        rec["not_actionable_reason"] = (
            f"{declined} declined stance(s) (out_of_scope/disputed) and no confirmed fix "
            f"after {raised} raise(s)")
    elif fixed > 0 and rec.get("last_verdict") == "fixed":
        rec["status"] = STATUS_FIXED
        rec["not_actionable_reason"] = None
    else:
        rec["status"] = STATUS_OPEN
        rec["not_actionable_reason"] = None


def apply_round(output_dir: str, *, outer: Any, observations: Iterable[Dict[str, Any]],
                writer: Any, not_actionable_stances: int = 2) -> Dict[str, Any]:
    """Fold one outer's observations into the ledger and persist it.

    ``observations`` are already JOINED by the caller (the loop owns the tree, so
    it is the only place that can resolve a verdict's ``issue_id`` back to the
    parent issue's key). Each item: ``{"key", "kind", "genid"[, "stance"]}``;
    unknown kinds and blank keys are ignored rather than raising, because this is
    an advisory sink -- a malformed observation must never kill a round.
    """
    data = load(output_dir)
    keys = data.setdefault("keys", {})
    touched: List[str] = []
    # The VALIDATED observations, in fold order: the audit trail is emitted from
    # this very list (not from the caller's input), so "what the trail says" and
    # "what the counters counted" are the same set by construction.
    folded: List[Dict[str, Any]] = []
    # Per-outer truth accounting. Kept in the ledger (not in memory) so a
    # resumed run and an offline audit read the SAME numbers the supernode got.
    stats = {"verified": 0, "hits": 0, "unsupported": 0,
             "judged": 0, "keys": []}
    for obs in observations or ():
        if not isinstance(obs, dict):
            continue
        key = str(obs.get("key") or "").strip()
        if not key or str(obs.get("kind") or "") not in _KINDS:
            continue
        folded.append({**obs, "key": key})
        rec = keys.get(key)
        if not isinstance(rec, dict):
            rec = _blank(key)
            keys[key] = rec
        rec["owner"] = owner_of(key)
        kind = str(obs.get("kind") or "")
        if kind in (_KIND_FIXED, _KIND_UNFIXED):
            stats["judged"] += 1
            if obs.get("unsupported"):
                stats["unsupported"] += 1
            if isinstance(obs.get("truth"), bool):
                stats["verified"] += 1
                if bool(obs.get("claimed")) == obs["truth"]:
                    stats["hits"] += 1
            if key not in stats["keys"]:
                stats["keys"].append(key)
        _apply_one(rec, obs, outer)
        touched.append(key)
    for key in set(touched):
        _classify(keys[key], not_actionable_stances)
    data["version"] = LEDGER_VERSION
    outer_stats = data.setdefault("outer_stats", {})
    if not isinstance(outer_stats, dict):
        outer_stats = {}
        data["outer_stats"] = outer_stats
    prev = outer_stats.get(str(outer)) or {}
    if isinstance(prev, dict):
        # A resumed outer re-folds its observations: keep the larger counts so a
        # partial replay can never shrink a bucket.
        for f in ("verified", "hits", "unsupported", "judged"):
            stats[f] = max(int(stats[f]), int(prev.get(f) or 0))
    outer_stats[str(outer)] = stats
    # Evidence BEFORE the aggregate: if the ledger write fails, the raw rows are
    # already durable and the next fold reproduces the same counters.
    _log_observations(output_dir, outer=outer, observations=folded, writer=writer)
    _save(output_dir, data, writer)
    return data


# -- projections -------------------------------------------------------------
def status_of(rec: Dict[str, Any]) -> str:
    return str(rec.get("status") or STATUS_OPEN)


def carried_over(output_dir: str, *, limit: int = 6,
                 audience: str = "planner") -> List[Dict[str, Any]]:
    """Open keys as a bounded, id-free list for the next round's context.

    ``audience="planner"`` drops ``framework``-owned keys: the planner has no
    operator that can fix an access/harness defect, so carrying them only burns
    ``respond_issue`` budget. ``audience="evaluator"`` keeps them (they are
    legitimate context for its own calibration).

    Rows carry NO ``issue_id``, ``description`` or ``suggested_fix`` on purpose
    -- see the module docstring.
    """
    data = load(output_dir)
    rows: List[Dict[str, Any]] = []
    for key, rec in (data.get("keys") or {}).items():
        if not isinstance(rec, dict):
            continue
        if status_of(rec) != STATUS_OPEN:
            continue
        # A key whose only observations are ``retracted`` (and/or a verdict)
        # was never actually raised: carrying it would resurrect a withdrawn
        # finding as "still open" (docs/20 §6).
        if int(rec.get("raised") or 0) <= 0:
            continue
        # A RETIRED key is no longer reportable: it stays in the ledger as
        # history, but carrying it would hand either role a defect whose route
        # is gone (``calibration.*`` -- the framework measures it; the planner
        # had no operator, the evaluator gets the numbers in its digest).
        if is_retired(key):
            continue
        owner = owner_of(key)
        if audience == "planner" and owner == OWNER_FRAMEWORK:
            continue
        stances = rec.get("stances") or {}
        last_stance = None
        if isinstance(stances, dict) and stances:
            last_stance = max(
                stances.items(),
                key=lambda kv: (int(kv[1] or 0), str(kv[0])))[0]
        rows.append({
            "issue_key": key,
            "owner": owner,
            "raised": int(rec.get("raised") or 0),
            "judged_fixed": int(rec.get("judged_fixed") or 0),
            "last_verdict": rec.get("last_verdict"),
            "last_stance": last_stance,
            "first_outer": rec.get("first_outer"),
            "last_outer": rec.get("last_outer"),
        })
    rows.sort(key=lambda r: (-r["raised"], -(r["last_outer"] or 0), r["issue_key"]))
    if limit and limit > 0:
        rows = rows[: int(limit)]
    return rows


def summary(output_dir: str) -> Dict[str, Any]:
    """Counters for the ``issue_ledger_updated`` event (audit, not decisions)."""
    data = load(output_dir)
    keys = data.get("keys") or {}
    by_status: Dict[str, int] = {}
    by_owner: Dict[str, int] = {}
    retracted = 0
    for key, rec in keys.items():
        if not isinstance(rec, dict):
            continue
        by_status[status_of(rec)] = by_status.get(status_of(rec), 0) + 1
        retracted += int(rec.get("retracted") or 0)
        owner = owner_of(key)
        by_owner[owner] = by_owner.get(owner, 0) + 1
    return {"keys": len(keys), "by_status": by_status, "by_owner": by_owner,
            "retracted": retracted,
            # Rows in the per-observation audit trail (evidence behind the
            # counters above); 0 for a run that predates the trail.
            "observations": len(_read_observation_rows(
                paths.issues_observations_path(output_dir)))}


def not_actionable_keys(output_dir: str) -> List[str]:
    data = load(output_dir)
    return sorted(k for k, rec in (data.get("keys") or {}).items()
                  if isinstance(rec, dict) and status_of(rec) == STATUS_NOT_ACTIONABLE)


def outer_verdict_stats(output_dir: str, outer: Any) -> Dict[str, Any]:
    """This outer's per-issue truth accounting, as ``verdict_stability`` input.

    ``verdict_stability = hits / verified`` -- the fraction of judged issues
    whose mechanical truth (``gan/framework/issue_checks.py``) matched the
    evaluator's ``fixed`` claim. ``None`` when nothing was verifiable this
    outer; ``fitness_e`` treats ``None`` as neutral (term skipped), never as a
    below-average hit-rate.
    """
    data = load(output_dir)
    stats = ((data.get("outer_stats") or {}).get(str(outer)) or {})
    verified = int(stats.get("verified") or 0)
    hits = int(stats.get("hits") or 0)
    return {
        "verdict_stability": (hits / verified) if verified > 0 else None,
        "verified": verified,
        "hits": hits,
        "unsupported": int(stats.get("unsupported") or 0),
        "judged": int(stats.get("judged") or 0),
    }


__all__ = [
    "LEDGER_VERSION", "STATUS_OPEN", "STATUS_FIXED", "STATUS_NOT_ACTIONABLE",
    "apply_round", "carried_over", "load", "not_actionable_keys",
    "outer_verdict_stats", "read_observations", "status_of", "summary",
    "OTHER_KEY",
]
