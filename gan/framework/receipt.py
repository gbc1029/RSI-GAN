"""Round receipt (FRAMEWORK, frozen).

A deterministic, structured summary of what a session/round changed -- used to
tell the *next* round both what succeeded (shallow design changes that DID take
effect) and what failed (a rejected code patch + why), plus budget state and
pointers to the attempt's evidence. No LLM involved.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


# The STRUCTURAL vocabulary of a prompt rewrite. Deliberately
# numbers/hashes only -- never text, never a substring, never a reversible
# encoding. This is the *artifact* being evolved (like source code, for which
# `files`/diffstat are already exposed), NOT the planner's rationale: the rule
# that even derived statistics of `respond_issue.feedback` stay out is NOT
# relaxed by this list.
PROMPT_FACT_KEYS = (
    "target_role", "changed", "chars", "prev_chars", "lines", "prev_lines",
    "added_lines", "removed_lines", "similarity", "char_similarity",
    "char_survival",
    "changed_from", "changed_to", "sha256_12", "prev_sha256_12", "empty",
    "equals_seed",
)

# Named projections for the EVALUATOR's receipt (docs/19 §12.44): default-deny,
# so a new budget/summary field is INVISIBLE until it is listed here on
# purpose (mirrors the role access allowlist). ``budget.cm`` is a REDUCED
# summary: counters describing the seam's health, never the planner's module
# report (``policy_report``/``assembly_report`` carry ``last_error`` text and
# the module's file:line ``where`` -- the same class the receipt already
# strips from ``code_patch.rejected_reason``).
EVALUATOR_BUDGET_KEYS = ("exhausted", "kinds", "attempts", "truncated",
                         "token_budget_exhausted")
EVALUATOR_CM_KEYS = ("mode", "turns", "blocks", "policy_failures",
                     "policy_disabled", "violations", "assembly_active",
                     "assembly_failures", "assembly_disabled",
                     "est_chars_saved")

# ``budget.kinds`` -- every cause of a budget stop, in this DECLARED order.
# A LIST, not a precedence pick: causes are independent facts that co-occur in
# a real round (a rejected task patch in a session that ALSO hit the tool-call
# cap; a repeated submission on the last allowed retry), and the old scalar
# ``kind`` silently dropped every cause but the first one that matched.
# Each cause is listed only when its OWN declared fact fired -- never
# reconstructed here (or anywhere downstream) from ``attempts``, from
# ``attempts >= patch_retry_k``, or from any other number: the retry loop that
# observed the stop is the only party that knows WHY it stopped, so it declares
# it and this module just collects the declarations.
#
# ``repeated_identical`` and ``retries_spent`` are the patch loop's two
# DIFFERENT stories: "the same patch (or the same build refusal) came back and
# was rejected again, so retrying it could not change the outcome" versus "the
# retry budget itself is used up". Both can be true at once, and the role's
# result dict carries them as two independent booleans
# (``patch_repeated`` / ``patch_retries_spent``).
#
# CM degradation is deliberately NOT a kind: it is a degradation STATE, not a
# spent budget (it never sets ``exhausted``), it is already carried by
# ``budget.cm``, and the old ``kind="cm"`` branch was unreachable in the
# renderer (which keyed on ``exhausted``) -- the planner's own CM state is
# rendered from ``budget.cm`` instead.
BUDGET_KINDS = ("repeated_identical", "retries_spent", "max_tool_calls",
                "token_budget")


def budget_kinds(*, repeated_identical: bool = False,
                 retries_spent: bool = False,
                 max_tool_calls: bool = False,
                 token_budget: bool = False) -> List[str]:
    """Every exhaustion cause that fired, in ``BUDGET_KINDS`` order.

    Empty list means "nothing stopped the session early" (a normal round).
    Ordering is declaration order, so two rounds with the same causes render
    the same way regardless of the order the caller discovered them.
    """
    fired = {"repeated_identical": repeated_identical,
             "retries_spent": retries_spent,
             "max_tool_calls": max_tool_calls,
             "token_budget": token_budget}
    return [k for k in BUDGET_KINDS if fired[k]]


# What each cause means, in the words the NEXT session needs (it must be able
# to tell "I ran out of tries" from "I repeated myself", because only the second
# one says the idea was exhausted rather than the budget). ``{attempts}`` is
# formatted from ``budget.attempts`` by the renderer.
_BUDGET_STOP_TEXT = {
    "repeated_identical":
        "your last submission repeated the one already rejected (identical "
        "patch, or an identical build refusal), so the retry stopped instead "
        "of asking again — a different change is required, not a retry",
    "retries_spent":
        "the patch retry budget was spent ({attempts} retries after the first "
        "attempt) and validation still rejects the patch",
    "max_tool_calls":
        "the session hit its tool-call cap — the work may be incomplete "
        "(incomplete is not the same as wrong)",
    "token_budget":
        "the session spent its token budget",
}


def project_budget_for_evaluator(budget: Optional[Dict[str, Any]]
                                 ) -> Dict[str, Any]:
    """The evaluator's budget projection (docs/19 §12.44).

    Explicit field allowlists: unknown/future keys never ride along, because
    nothing added to ``_make_receipt``'s budget should reach the evaluator by
    default. ``cm`` is reduced to ``EVALUATOR_CM_KEYS`` + a derived
    ``cm_degraded`` bool (the seam's health, not its diagnostics)."""
    if not isinstance(budget, dict):
        return {}
    out = {k: budget[k] for k in EVALUATOR_BUDGET_KEYS if k in budget}
    cm = budget.get("cm")
    if isinstance(cm, dict):
        reduced = {k: cm[k] for k in EVALUATOR_CM_KEYS if k in cm}
        reduced["cm_degraded"] = bool(
            cm.get("policy_disabled") or cm.get("policy_failures")
            or cm.get("assembly_disabled") or cm.get("assembly_failures"))
        out["cm"] = reduced
    return out


def prompt_change_facts(prev: Any, new: Any, seed: Any = None) -> Dict[str, Any]:
    """Structural facts of a prompt rewrite.

    Computed AT RECORD TIME on purpose: the projections only receive ``records``
    (no design config, no previous value), so the facts must be self-contained.
    ``prev`` is the value in the session's design draft before the operator
    overwrote it -- exactly the inherited prompt.

    No text leaves this function. See ``PROMPT_FACT_KEYS`` for why that line is
    drawn here and not at ``respond_issue.feedback``.

    ``changed_from``/``changed_to`` are 1-based line numbers on the **old** prompt
    (``0`` = no change). A pure insertion has an EMPTY span: ``changed_to ==
    changed_from - 1`` (e.g. appending after line 3 reports ``from=4, to=3``) --
    that is the honest reading "inserted after line 3", not a claim that a line
    changed. ``equals_seed`` is ``None`` when the caller did not supply the seed
    (unknown, never a false ``False``).
    """
    import difflib
    import hashlib

    def _sha12(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]

    a_s, b_s = str(prev or ""), str(new or "")
    a, b = a_s.splitlines(), b_s.splitlines()
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    # CHARACTER-level ratio alongside the line-level one. The line-level measure
    # is blind to the case that matters most here: a seed prompt written as ONE
    # long line scores ratio 0.0 for ANY edit (1 line vs 1 different line), so it
    # cannot distinguish "fixed a typo" from "replaced the whole prompt". The
    # prompt-rewrite gate (set_prompt.prompt_rewrite_error) reads this one.
    char_sm = difflib.SequenceMatcher(a=a_s, b=b_s, autojunk=False)
    # SURVIVAL = matched chars / previous length: what fraction of the text
    # being replaced survives into the new prompt. This is the number the R2
    # gate judges (the symmetric ``ratio`` additionally penalises pure GROWTH,
    # which is exactly the sanctioned "append" operation). Recorded so receipts
    # show the same quantity the gate decided on.
    char_matched = sum(blk.size for blk in char_sm.get_matching_blocks())
    char_survival = (round(char_matched / len(a_s), 4) if a_s else 1.0)
    added = removed = 0
    first = last = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
        if first == 0:
            first = i1 + 1          # 1-based; 0 = no change
        last = max(last, i2)
    seed_s = None if seed is None else str(seed)
    return {
        "changed": a_s != b_s,
        "chars": len(b_s), "prev_chars": len(a_s),
        "lines": len(b), "prev_lines": len(a),
        "added_lines": added, "removed_lines": removed,
        "similarity": (round(sm.ratio(), 2) if (a or b) else 1.0),
        "char_similarity": (round(char_sm.ratio(), 2) if (a_s or b_s) else 1.0),
        "char_survival": char_survival,
        "changed_from": first, "changed_to": last,
        "sha256_12": _sha12(b_s), "prev_sha256_12": _sha12(a_s),
        "empty": not b_s.strip(),
        "equals_seed": (None if seed_s is None else (b_s == seed_s)),
    }


def _ops_summary(records: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out = []
    for r in records or []:
        if not isinstance(r, dict):
            continue
        op = r.get("op")
        entry: Dict[str, Any] = {"op": op}
        for k in ("slot", "name", "key", "intent", "paths", "value_type", "consumer", "value"):
            if k in r:
                entry[k] = r[k]
        # Prompt facts are copied ONLY when a producer recorded them
        # (default-deny by presence, like every other projection here)
        for k in PROMPT_FACT_KEYS:
            if k in r:
                entry[k] = r[k]
        out.append(entry)
    return out


# Grants ride into the receipt WITHOUT agent-authored free text.
# The allowlist of structural fields kept for the receipt's consumers.
_GRANT_KEYS_FOR_RECEIPT = ("role", "paths", "skipped", "missing", "intent")


def _grants_summary(grants: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Grants WITHOUT the agent-authored free text ``reason`` (audit-only field).

    ``reason`` serves human authorization audit in ``events.jsonl`` and must not
    ride back into any decision context: the receipt is persisted per node
    (``patch_receipt.json`` / ``child.meta["receipt"]``) and its renderer feeds
    the planner's next prompt. Structural facts (paths/intent/skipped/missing)
    stay: the agent needs them to know what it can still touch. Mirror of
    ``_ops_summary`` (rationale stripped) and ``build_diff_summary`` (reason
    stripped). ``denied`` is dropped as well — its reasons were never surfaced
    to agents.
    """
    out: List[Dict[str, Any]] = []
    for g in grants or []:
        if not isinstance(g, dict):
            continue
        out.append({k: g.get(k) for k in _GRANT_KEYS_FOR_RECEIPT if k in g})
    return out


def _design_diff(config: Optional[Dict[str, Any]], parent_config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg = config if isinstance(config, dict) else {}
    par = parent_config if isinstance(parent_config, dict) else {}
    # One ``tools`` slot per role; accept the legacy keys so a diff
    # against an older run's parent config still reports its selections
    def _tools(d):
        v = d.get("tools")
        if isinstance(v, (list, tuple)) and v:
            return set(str(x) for x in v)
        v = (d.get("skills") or []) + (d.get("eval_points") or [])
        return set(str(x) for x in v)
    before, after = _tools(par), _tools(cfg)
    # Reserved cost-key slot (docs/10 §10): a FIXED schema slot, not a dynamic
    # key — it must not appear in dynamic_keys_added; its per-key changes get
    # their own structured projection (numbers only, planner-facing receipt).
    cost_before = par.get("cost") if isinstance(par.get("cost"), dict) else {}
    cost_after = cfg.get("cost") if isinstance(cfg.get("cost"), dict) else {}
    cost_changed = {
        str(k): {"from": cost_before.get(k), "to": cost_after.get(k)}
        for k in sorted(set(cost_before) | set(cost_after))
        if cost_before.get(k) != cost_after.get(k)
    }
    return {
        "prompt_changed": (cfg.get("prompt") != par.get("prompt")),
        "tools_added": sorted(after - before),
        "tools_removed": sorted(before - after),
        "dynamic_keys_added": sorted(set(cfg) - set(par)
                                     - {"prompt", "tools", "params",
                                        "skills", "eval_points", "cost"}),
        "cost_keys_changed": (cost_changed or None),
    }


def _next_hint(reason: Optional[str]) -> str:
    r = (reason or "").lower()
    if not r:
        return ""
    if "module" in r and ("missing required field" in r or "module file not found" in r):
        return ("A component entry is invalid: add the missing 'module' field and the module "
                "file under gan/components/, or use `unregister_component` to remove it.")
    if "new invalid component" in r:
        return "Fix the newly-invalid component(s) or `unregister_component` them."
    if "unparseable" in r:
        return "The registry JSON is not parseable; restore valid JSON."
    if "schema extension" in r:
        return "Fix the schema_ext JSON declaration: valid key specs only, then retry the patch."
    if "dynamic key" in r or "config key" in r:
        return "Use add_config_key for a declared key, or add_config_value only for an enum key."
    if "compile" in r or "syntax" in r:
        return "Fix the compile/syntax error in the changed files."
    if "non-editable" in r:
        return "The patch touched a path you may not modify; only edit your editable roots."
    return "Fix the reported problem, then stop; do not repeat the same action."


def build_receipt(
    *,
    genid: Any = None,
    role: str = "planner",
    stage: str = "plan",
    records: Optional[List[Dict[str, Any]]] = None,
    config: Optional[Dict[str, Any]] = None,
    parent_config: Optional[Dict[str, Any]] = None,
    patch: str = "",
    patch_applied: bool = False,
    commit: Optional[str] = None,
    rejected_reason: Optional[str] = None,
    budget: Optional[Dict[str, Any]] = None,
    cost: Optional[Dict[str, Any]] = None,
    grants: Optional[List[Dict[str, Any]]] = None,
    trajectory_refs: Optional[List[str]] = None,
    toolset: Optional[Dict[str, Any]] = None,
    design_stripped: Optional[List[Dict[str, Any]]] = None,
    design_restored: Optional[List[Dict[str, Any]]] = None,
    design_heal: Optional[Dict[str, Any]] = None,
    component_drift: Optional[List[Dict[str, Any]]] = None,
    catalog_stale: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    design = _design_diff(config, parent_config)
    design["applied"] = bool(records)
    design["ops"] = _ops_summary(records)
    return {
        "genid": str(genid) if genid is not None else None,
        "role": role,
        "stage": stage,
        "design": design,
        "toolset": toolset or {},
        # Catalog bookkeeping for the role that can act on it.
        # Deliberately NOT in _receipt_for_evaluator: a stale description cannot
        # change this generation's capability or score, so it is not a task fact.
        "component_drift": list(component_drift or []),
        "catalog_stale": list(catalog_stale or []),
        # Slot names the framework removed from the design
        # right before persisting, because the committed tree cannot deliver them
        # (a patch that was rejected, or an inherited dangling reference).
        "design_stripped": design_stripped or [],
        # The mirror image: component selections the framework put BACK because
        # the session dropped them for a removal that never landed (the
        # component is still committed). Separate from design_stripped so an
        # audit can tell "removed" from "restored" without parsing prose.
        "design_restored": design_restored or [],
        # Which exit healed, and where the two design versions live: the DRAFT
        # the self-improve session proposed (audit / replay only, never a
        # lineage parent) vs the FINAL config.json the next outer inherits.
        "design_heal": design_heal or {},
        "code_patch": {
            "proposed": bool((patch or "").strip()),
            "applied": bool(patch_applied),
            "commit": commit,
            "rejected_reason": rejected_reason,
        },
        "budget": budget or {},
        # Cost facts of the round (framework-measured; see cost_ledger).
        # ``task`` = the task child's proxy-audit cost; ``planner_plan`` = the
        # planner's OWN session record. The evaluator's session cost is
        # deliberately absent (it must not reach the planner — docs/10 §4),
        # and _receipt_for_evaluator re-projects ``task`` only.
        "cost": cost or {},
        "grants": _grants_summary(grants),
        "trajectory_refs": trajectory_refs or [],
        "next_hint": _next_hint(rejected_reason),
    }


def render_receipt(receipt: Optional[Dict[str, Any]], max_chars: int = 1500) -> str:
    """Compact text form for injection into a prompt; empty if nothing to say."""
    if not receipt:
        return ""
    design = receipt.get("design") or {}
    cp = receipt.get("code_patch") or {}
    budget = receipt.get("budget") or {}
    parts: List[str] = []
    if design.get("applied"):
        ops = ", ".join(sorted({str(o.get("op")) for o in design.get("ops") or [] if o.get("op")}))
        parts.append(f"applied design changes: {ops or 'yes'}")
        if design.get("prompt_changed"):
            parts.append("prompt changed")
        for o in (design.get("ops") or []):
            if o.get("op") in ("set_prompt", "set_config") and o.get("changed"):
                parts.append(
                    f"prompt rewritten: {o.get('prev_lines')}->{o.get('lines')} lines, "
                    f"+{o.get('added_lines')}/-{o.get('removed_lines')}, "
                    f"similarity {o.get('similarity')}"
                    + (f" (reset to the {o.get('target_role')} seed)"
                       if o.get("equals_seed") else ""))
                break
        if design.get("tools_added"):
            parts.append(f"tools added: {design['tools_added']}")
        if design.get("tools_removed"):
            parts.append(f"tools removed: {design['tools_removed']}")
        if design.get("dynamic_keys_added"):
            parts.append(f"config keys added: {design['dynamic_keys_added']}")
    # Code-patch outcome: FOUR distinct states, each stated as itself. The
    # session/round must never have to infer "nothing landed" from an absent
    # line, and a committed patch must name its commit (the self receipt used
    # to pass no commit at all, so a landed patch rendered "commit None").
    applied = bool(cp.get("applied"))
    reason = cp.get("rejected_reason")
    if applied:
        parts.append(f"code patch applied (commit {str(cp.get('commit'))[:8]})")
    elif reason:
        # A rejected patch is NOT a half-applied one: the tree was rolled back
        # to the commit it started from, so saying so is a fact, not advice.
        parts.append("code patch REJECTED (nothing was committed; the committed "
                     f"tree is unchanged): {reason}")
    elif receipt.get("patch_rejected"):
        # The evaluator's projection carries the OUTCOME and withholds the
        # planner's reason text (docs/19 §12.44) -- so render the outcome only.
        parts.append("code patch REJECTED (the proposed task patch did not "
                     "land; its rejection detail is the planner's own record)")
    elif cp.get("proposed"):
        # A patch was built and validated, and still no commit landed (apply
        # refusal, or a run whose code repo cannot take commits). The old
        # ``patch_applied=bool(patch)`` claim rendered this state as "applied".
        parts.append("code patch NOT COMMITTED (nothing landed)")
    else:
        parts.append("no code patch was proposed")
    # Budget stops: one line per DECLARED cause (``budget.kinds``), never a
    # collapsed label. ``attempts`` is the retry count the role reports, so the
    # retry-budget case can be read without re-deriving it.
    attempts = budget.get("attempts", 0)
    for kind in (budget.get("kinds") or []):
        text = _BUDGET_STOP_TEXT.get(kind)
        if text:
            parts.append(f"budget stop ({kind}): {text.format(attempts=attempts)}")
    cm = budget.get("cm") or {}
    cm_why = [n for n in ("policy_disabled", "policy_failures",
                          "assembly_disabled", "assembly_failures") if cm.get(n)]
    if cm_why:
        # The seam's own health (docs/10 §12 / docs/19 §B1): the old
        # ``kind="cm"`` was the only channel for it and never rendered, so a
        # role whose context-manager was disabled saw a healthy receipt.
        parts.append("your session's context manager degraded ("
                     + ", ".join(cm_why) + ") — the framework fell back to the "
                     "baseline context assembly for that session")
    if budget.get("task_cm_degraded"):
        # Task-side CM fact (docs/19 §12.44 D3): the planner owns the task
        # agent's cm code/prompt, so the receipt is where this must show up.
        parts.append("task session context-manager degraded "
                     "(see cost.json task_cm)")
    cost = receipt.get("cost") or {}
    task_cost = cost.get("task") or {}
    if isinstance(task_cost.get("cost_tokens"), (int, float)):
        line = (f"cost (this round): task child {int(task_cost['cost_tokens']):,} tokens"
                + (f", {float(task_cost['cost_wallclock_s']):.1f}s wall"
                   if isinstance(task_cost.get("cost_wallclock_s"), (int, float)) else ""))
        parts.append(line)
    plan_cost = cost.get("planner_plan") or {}
    if isinstance(plan_cost.get("total_tokens"), (int, float)):
        line = (f"cost (this round): your plan session {int(plan_cost['total_tokens']):,} tokens"
                + (f", {int(plan_cost['tool_calls'])} tool calls"
                   if isinstance(plan_cost.get("tool_calls"), (int, float)) else ""))
        parts.append(line)
    ts = receipt.get("toolset") or {}
    skipped = ts.get("skipped") or []
    if skipped:
        # The role must see the design-vs-assembly gap in the channel it
        # consumes every decision round — the receipt.
        names = ", ".join(f"'{s.get('name')}' ({str(s.get('reason'))[:60]})"
                          for s in skipped)
        parts.append(f"capability note: design-selected tools SKIPPED at assembly: {names} "
                     f"— inspect with list_components; fix via register_component / "
                     f"select_component / deselect_component")
    stripped = receipt.get("design_stripped") or []
    restored = receipt.get("design_restored") or []
    heal = receipt.get("design_heal") or {}
    # Which exit healed (successful commit vs exhausted/rejected vs empty
    # patch): without it an operator cannot tell "cleaned up after a landed
    # commit" from "aligned after a failed attempt" -- two different stories.
    heal_tag = ""
    if heal.get("stage") or heal.get("outcome"):
        heal_tag = (f" [heal: {heal.get('stage')}"
                    + (f"/{heal.get('outcome')}" if heal.get("outcome") else "") + "]")
    if stripped:
        # The design must never keep claiming what the tree cannot
        # deliver; the role sees exactly what was dropped and why.
        # Covers BOTH heal dimensions: dangling slot names (tools) and
        # config keys no longer declared by the schema catalog.
        snames = ", ".join(f"'{s.get('name')}' ({str(s.get('reason'))[:60]})"
                           for s in stripped)
        parts.append(f"design note: dangling design entries STRIPPED before persist: {snames} "
                     f"— re-add tools only after the component is committed "
                     f"(register_component + patch); re-declare keys via add_config_key "
                     f"(with a committed consumer){heal_tag}")
    if restored:
        # Reverse direction: the exit heal put these selections BACK -- the
        # session dropped them for a removal (unregister_component) that never
        # landed, so the component is still in the committed tree. Otherwise the
        # design would silently stop declaring something that still exists.
        rnames = ", ".join(f"'{s.get('name')}' ({str(s.get('reason'))[:60]})"
                           for s in restored)
        parts.append(f"design note: selections RESTORED before persist: {rnames} "
                     f"-- the scheduled removal never landed (the component is still "
                     f"committed); redo it as one change (unregister_component THEN "
                     f"deselect_component in the SAME accepted patch){heal_tag}")
    drift = receipt.get("component_drift") or []
    if drift:
        names = ", ".join(
            f"'{d.get('name')}'" + ("" if d.get("description_stale_after") is False
                                    else " (catalog description now stale)")
            for d in drift)
        parts.append(f"catalog note: this patch changed registered component(s) {names} "
                     f"— call update_component if the change is user-visible "
                     f"(otherwise the description keeps describing the old behavior)")
    elif receipt.get("catalog_stale"):
        parts.append(f"catalog note: {len(receipt['catalog_stale'])} component(s) have a "
                     f"STALE catalog description (module changed after the description "
                     f"was written) — update_component refreshes it")
    load_failed = (ts.get("load") or {}).get("failed") or []
    fixable = [f for f in load_failed
               if f.get("kind") in ("component", "always_on_owned")]
    frozen = [f for f in load_failed if f.get("kind") == "always_on_frozen"]
    if fixable:
        # Runtime load failures belong in the same per-decision channel as the
        # capability note — otherwise the design can look intact while the tool
        # is absent, and the agent misdiagnoses "registration/selection lost"
        # when the real cause is module code.
        names = ", ".join(f"'{f.get('name')}' ({str(f.get('reason'))[:60]})"
                          for f in fixable)
        parts.append(f"toolset note: design-selected tools DID NOT LOAD at runtime: "
                     f"{names} — registry/design are consistent; the cause is the "
                     f"module code (import error / broken tool_info), not a lost "
                     f"registration: inspect via list_components + read_file, "
                     f"fix with edit_source, it takes effect next session")
    if frozen:
        parts.append(f"framework note: {len(frozen)} FROZEN tool(s) failed to load "
                     f"— escalated to framework owners; do NOT attempt to repair, "
                     f"selection/registration changes cannot help")
    # The hint is a REJECTION remedy -- only a session that actually proposed a
    # patch can carry one. Belt-and-braces against a future producer
    # re-conflating "no patch proposed" with "rejected" (the producer gate is
    # task_runner.task_patch_rejection); build_receipt's next_hint data field is
    # untouched. Mirrors the `proposed` gate the "code patch REJECTED"
    # line above already had.
    if receipt.get("next_hint") and (receipt.get("code_patch") or {}).get("proposed"):
        parts.append(f"hint: {receipt['next_hint']}")
    if not parts:
        return ""
    return "## Previous round receipt\n- " + "\n- ".join(parts)
