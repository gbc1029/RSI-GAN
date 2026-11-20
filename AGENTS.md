# AGENTS.md

Guidance for AI coding agents working in this repository.

## Project

**RSI-GAN** — a GAN-inspired three-role self-evolution framework built on top of
**HyperAgents (DGM-H)**:

- `task_agent.py` — the task agent (the artifact being improved).
- `gan/roles/planner.py` — plans improvements to the task agent; self-improves.
- `gan/roles/evaluator.py` — judges process/result (finds benchmark-invisible
  problems); self-improves.

New framework code lives in `gan/`. The rest (`agent/`, `domains/`, `utils/`,
`task_agent.py`, `Dockerfile`) is the HyperAgents base, reused with minimal
adaptations. DGM-H-only entry scripts (`generate_loop.py`, `meta_agent.py`,
`run_meta_agent.py`, `run_task_agent.py`, `select_next_parent.py`, `ensemble.py`)
live under `scripts/dgmh/`.

## `gan/` layout (nature × mutability)

- `gan/framework/` — **frozen** (trust anchor): `loop.yaml` (hyperparams),
  `domains.yaml` (incl. per-domain `output_contract`), `models.yaml` + `models.py`
  (unified model config/resolution), `loader.py`, `frozen.py` (single source of
  the **per-role access allowlist**), `paths.py` (canonical output layout),
  `workspace.py` (edit/read confinement), `task_execution.py` (design persistence
  + harness glue + minimal run-dir copy), `task_runner.py`, `checkpoint.py`,
  `scores.py`, `trajectory.py`, `preflight.py`, `context.py`, `access.py`,
  `issue_keys.py` + `issue_ledger.py` + `issue_checks.py` (cross-outer issue
  continuity: the closed ``<domain>.<facet>`` vocabulary is the ONLY stable
  identity a defect has — ``issue_id`` is a per-round handle the framework
  prefixes with the generation (``g<genid>/i-1``), and every outer boundary folds
  raises / verdicts / stances into ``ckpt/issues/ledger.json``; the next round
  receives the open keys as an id-free, prescription-free ``carried_over`` block,
  so history survives while the incumbent evaluator re-diagnoses instead of
  re-issuing a stale fix. ``issue_checks.py`` supplies the PER-ISSUE mechanical
  truth (three states from recorded node facts) that ``verdict_stability``
  consumes),
  `loop.py`, `tree/`, `reward/`, `cm/` (context-management frozen core —
  block model, primitives, the per-turn seam (``assemble_turn`` DISPATCHES
  only; the pipeline itself is the baseline assembly ``assembly.py`` — one
  named preset per ``cm_mode``, composed over the session's frozen primitive
  methods; invariants live in the primitives, never in the pipeline source;
  the SENT TEXT of every form and the saving number are single-sourced in
  the session: ``view_text`` (context-free forms delegate to ``bake``; dedup /
  derived_host are session-anchored) and the accounting funnel books `saved`
  as a SIGNED TRANSITION delta from the previous rendered form (`cm_window_k`
  counts LLM CALLS — one call = assistant reply + its tool-output entry, so
  `k` = 2k entries; the window, the compaction tier and dedup all share ONE
  membership rule, `_window_kept_ids`, docs/19 §12.56; a dedup form that can
  no longer apply is DEMOTED to full with an exact refund rather than left
  claiming a substitution, docs/19 §12.58; every `cm_view` carries `view_seq`
  / `view_in_turn`, and a view rolled back by the fail-open replay is
  RETRACTED by its own `cm_view_retracted` event rather than rewritten, so
  `sum(saved_chars) - sum(retracted)` is the authoritative turn delta and "the
  last view" is decided by the ordinals, never by stream order, docs/19 §12.62) — primitives
  carry no ``saved``, a repeated/no-op op books 0, a restore refunds, and
  ``pin`` on an already-elided block restores it to FULL (dedup the only
  exempt non-full pinned form; docs/19 §12.40 — the P1 ``pinned_form``
  invariant is therefore enforced at the entry, never left for the
  reconcile to misattribute to an innocent module); a DERIVED node may be
  consumed ONCE (depth-N derivation is legal) and the consumption pin —
  which keeps the lineage a tree, ≤1 consumer per node — is EXEMPT from
  the reconcile's fourth question via the primitive's own `pinned`
  evidence set (docs/19 §12.52, N1); a block's ``msg_index`` is its RENDER
  ADDRESS whose ONLY legal domain is the turn's CANONICAL history — exactly
  (same length, same ``(role, text)`` per index): the framework registers the
  canonical itself at the turn boundary (``_open_turn``), a mismatching list
  from agent code is sent but never registered
  (``cm_register_history_refused``), and ``render``/``finalize_turn`` refuse to
  render a non-canonical list at all (``cm_render_off_canonical`` +
  ``cm_view.stats.send_unrendered`` + ``summary().send_unrendered_turns`` ⇒
  cost key ``cm_send_unrendered``); the address map rides the
  snapshot/restore, and the sixth reconcile question (``msg_index_moved``)
  allows only same-text / own-baked-form / unbound-binds-to-own-text moves
  (docs/19 §12.53, §12.55 — the old "canonical prefix + appended entries"
  allowance was removed because an appended entry never enters the next turn's
  canonical, so its address was a misaddress one turn later, finding C),
  and ``resolve()`` also loads the P2 NAMED agent-owned assembly (``cost.cm_assembly``
  design key → ``gan/components/<role>/cm/<stem>.py``, delivered as
  ``cm_assembly.py`` / policy as ``cm_policy.py`` under FIXED names so the
  child env pins are static; load-once per session, and the per-turn exec
  budget covers LOAD+execute — module-level code is agent code, so a
  top-level hang is a load-phase timeout, never a session hung outside
  every budget; failure semantics (docs/19 §12.17, UNIFORM for both
  agent-owned module kinds): load-once per session with the failure cached
  (a mid-session edit must not change the seam; load-once caches the
  MODULE — apply/assemble still run every turn), ONE strike disables the
  module for the session (load crash, load timeout, or run failure — a
  crash on byte-identical retries is deterministic), plus a loop-level
  kind-keyed fingerprint latch (clamped keys + module bytes, released when
  either changes; descriptor flags ``assembly_disabled``/``policy_disabled``,
  both ADDITIVE), fail-open to the preset — every fallback leaves durable
  events (with ``phase``) + ``degraded``/``assembly_disabled`` cm_view
  stats; policy failures ride ``policy_report`` → ``recent["cm_policy"]``
  into both self-improve prompts (mirror of the assembly report channel);
  the agent-owned assembly receives the P2 ``SessionPortal``
  (narrowed facade) and a per-turn BOUNDARY COPY of msgs (deepcopy; the
  canonical list is unreachable by construction and the fallback preset
  replay always runs on the pristine real list — docs/19 §12.36; the P1
  texts layer survives as the escape-tier tripwire, so
  ``canonical_mutated`` can no longer fire for named turns), and the
  portal's ``register_outgoing`` returns a SNAPSHOT copy of the block —
  the live universe object is unreachable by construction too, with the
  reconcile's fifth question (registration identity) as the escape-tier
  backstop and the overrun counters riding the P1 counters tuple
  (docs/19 §12.38) — and agent-owned turns are reconciled at turn end
  (P1 snapshot/reconcile/restore on BOTH the named-assembly branch and the
  custom policy tail — also the backstop for attribute-level escapes: a
  ``_s``-escape on the policy path is caught, restored, contract-struck;
  the baseline stages' refs are folded before the policy snapshot so the
  reconcile does not false-positive on their form changes — docs/19 §12.18);
  in-process p/e seats resolve the SAME named slots
  workspace-first at session build (``cm_wiring.resolve_named`` reached from
  ``loop._build_cm_session``, no sort-order discovery — an unresolved claim
  is a loud ``cm_module_unresolved`` and custom degrades to the slice preset
  with its keys rewritten), while DRIVER-mode p/e seats build the session in
  the CHILD from the parent-computed descriptor (``role_state.cm``,
  protocol 2 → ``cm_wiring.build_from_descriptor``; stems resolve
  child-side, workspace ``<instance>__<seat>`` first then committed), with
  per-path sys.modules keys
  for the parallel self-improve threads and a preflight pool gate; named
  modules may export a ``METHODS`` dict of custom methods (harvested
  all-or-nothing with ``cm_methods_refused``, assembly > policy shadowing,
  invoked same-level/same-callee via ``handle.call``/``session.call_method``
  — the caller's own privilege, never an escalation), fail-open policy
  runner, and ONE shared plan-seat wiring (``loop._plan_seat_cm_open/_close``)
  for BOTH the main plan seat AND the fixed-root evaluation's throwaway
  planner (``outer_<N>_eval``): design-clamped cost keys, the cm_mode stamp,
  the CM session/descriptor, the latch, and ``cost_keys_applied`` all apply
  there too — while evaluation stays cost-isolated (no ``cost_sessions``
  row); the latch/report tables are keyed ``(role, seat, scope)`` (main vs
  eval) and the fingerprint watches the EVAL seat's own workspace bytes,
  so the two seats can never release each other's latch (docs/19 §12.45),
  trajectory index (``materialize_traj`` snapshots the seat's visible
  trajectories as pinned ``traj_seg`` blocks — one scan per session WHEN
  the seat's sandbox can open the files; the read tools and the ``ctx_``
  faces share the same genid-qualified ADDRESS space, but the single-scan
  SERVING tier exists only where a materialization happened (a DRIVER-mode
  p/e seat has no task-trajectory mount — docs/19 §12.48: decision = no
  mount — so its ctx faces stay empty and ``read_trajectory`` serves Tier 2
  from the same visible files); the seat layer bounds what the budgets
  cannot (CM-03
  residual): an INACTIVITY watchdog (``loop.role_inactivity_timeout_s``,
  no-frame based — its duration is DERIVED as
  ``max(llm_client_timeout_s, tool_call_timeout_s) + 300s`` and an explicit
  value below that bound REFUSES the build, because the longest legitimate
  frame-free stretch is ONE LLM call or tool call, never the sum of two
  (docs/19 §12.57); the kill event names ``last_frame`` and converges as
  ``planner_failed``/``evaluator_failed`` and is deliberately NOT a CM latch
  signal) plus a post-session hygiene restart when the session summary reports
  leaked worker threads (``thread_leaks``/``thread_leak_delta`` — conditional
  fields, absence = clean; framework plumbing threads are excluded by NAME
  prefix ``rsi-gan-``/``f5-telemetry``/``role-inactivity-watchdog``/
  ``litellm-logging``, so the
  census only sees what an agent module actually spawned, docs/19 §12.59; the
  census also reports WHICH threads: ``thread_leak_names`` is the multiset
  difference against the build-time name baseline, so a thread already alive
  when the session opened is never blamed on it — a bare ``delta`` was
  unattributable and cost two rounds of "something leaked, unknown",
  docs/19 §12.67); the task seat latches a failed named assembly OR POLICY for the
  REST of the generation (harness-injected ``GAN_CM_ASSEMBLY_DISABLED`` /
  ``GAN_CM_POLICY_DISABLED`` — the agent child is per-question);
  STDLIB-ONLY import contract because it is
  snapshot-delivered into the task sandbox as top-level ``cm``).
- `gan/tools/` — **always-on** callables: `work/<role>/` (role behavior tools),
  `work/common/` (frozen plumbing: `edit_source`, `read_file`, `list_dir`, `grep`,
  `read_trajectory`, `read_session_trajectory`, `list_editable`, `list_components`),
  `design/` (shallow design
  operators incl. the read-only `get_config` design reader, TWO modes —
  no argument: the keys view (static/dynamic keys with type/enum/consumer,
  present vs unset) plus the framework-owned task output-contract field;
  keyed: that key's value — `prompt` adds the gen-0 seed and
  prompt_equals_seed, enum-typed dynamic keys add the allowed values), `deep/` (gated deep gate: `request_source_access` + `register_component` +
  `unregister_component` + `update_component`),
  `assembly.py`.
- `gan/components/` — **opt-in** tool implementations, one tree per role (batch 6):
  `task/` (tools + the curated `task/knowledge/*.md` base), `evaluator/`,
  `planner/` (self-authored knowledge/tools); each tree may carry a `cm/`
  pool of THIN context-management wrappers (``ctx_index``/`ctx_fetch`/
  `ctx_usage`/`ctx_pin`/`ctx_note`/`ctx_view` — task selects only
  `ctx_usage`/`ctx_note`; its trajectory access rides the
  `read_trajectory` slice front-end instead).
- `gan/registries/` — per-role tool catalog: **one single-writer `json` per role**
  (`task.json` / `planner.json` / `evaluator.json`; no shared file) + `loader.py`.
  Every entry is a TOOL (a callable `tool_info`/`tool_function` module); the legacy
  `kind` field (`skill`/`eval_point`) may still appear in content and is a
  descriptive tag only.
- `gan/design/` — **shallow, evolvable**: `schema.py`, `store.py`, `seeds/`. The
  seed files (`seeds/<role>.md`) are the framework-owned FACTORY DEFAULTS: in
  NO role's read or write roots (run-invariant, so the set_prompt seed-restore
  exemption cannot be moved from inside a session); the only agent-facing seed
  projection is `get_config`'s `seed` field. An existing design config is
  authoritative and never re-seeded.
- `gan/roles/`, `gan/build.py`, `gan/summary.py` — evolvable orchestration/glue.

## Setup

```bash
python3.12 -m venv venv_nat && source venv_nat/bin/activate
pip install -r requirements.txt
pip install -r requirements_dev.txt
```

Create `.env` (never commit it) with an OpenAI-compatible endpoint:

```ini
OPENAI_API_BASE=https://<endpoint>/v1
OPENAI_API_KEY=<key>
```

## Run

```bash
# GAN dual-loop (paper_review minimal) -- sandboxed driver ONLY: launch as a
# normal user via `sudo` with the three *_SANDBOX_USER env vars (see README
# "Environment deployment"); `--in-process` is disabled; one --domains per run.
sudo GAN_TASK_SANDBOX_USER=rsi_gan_task \
  GAN_PLANNER_SANDBOX_USER=rsi_gan_planner \
  GAN_EVALUATOR_SANDBOX_USER=rsi_gan_evaluator \
  venv_nat/bin/python scripts/run_gan.py --repo_root "$PWD" \
  --domains paper_review --subset _filtered_100_train \
  --num_samples 2 --outer 1 --inner 2 --eval-anchor-k 2 \
  --output_dir /opt/rsi-gan/runs/gan_paper_review

# original HyperAgents domain eval (model is explicit; resolved from models.yaml)
python -m domains.harness --domain paper_review --model openai/gpt-4o \
  --run_id demo --subset _filtered_100_train --num_samples 2
python -m domains.report  --domain paper_review --dname ./outputs/demo
```

Tests / verification scripts are kept locally under `scripts/local/` (gitignored).
The tool-management regression suites (per-role registries, deep gate, P→E
projections, ledger write gate) live there too: run `venv_nat/bin/python
scripts/local/run_tool_regression.py` before and after touching `gan/tools/`,
`gan/registries/`, `gan/framework/{access,task_execution,receipt,loop,
scores,checkpoint,ledger}.py`, `gan/design/store.py` or the
design operators — seven suites (deep gate / batch-6 unification / batch-8
isolation / c-dispatch / dynamic-keys / ledger-gate / session-universe), one subprocess each.

## Offline analysis tools (analysis/)

Two offline analyzers under `analysis/` read finished GAN run dirs (`scores.jsonl`,
`runs/<genid>/`, `logs/events.jsonl`, `ckpt/`) — **offline only** (no network,
no LLM calls), run with `venv_nat/bin/python`, and write artifacts into
`<run_dir>/score_analysis/`. The base `analysis/*.py` scripts consume the DGM-H
`archive.jsonl` + `gen_<id>/metadata.json` layout and do NOT fit GAN run dirs
directly; the sanctioned bridge is to reuse their computation/rendering cores
with a GAN-native data layer.

- **`gan_scores_extract.py` — score extraction + analysis** (per run:
  `scores_extract.csv` / `REPORT.md` / `significance.txt` / `progress.png`).
  Reuses `analysis/analysis_utils.py` (`save_significance_tests`,
  `compute_bootstrap_ci`) verbatim. ONE score per run (named exactly `score` —
  per-row 0/1 + a `method` provenance column), computed by the run's OWN
  online rule as self-described by `report.json.score_mode`:
  `docker_resolved` → the broker's container verdicts; `lenient` → verdict
  regex extraction via the SAME `gan.framework.verdict.parse_verdict`
  (paper_review; offline == online by construction); anything else
  (`strict`) → exact lowercase label match (search_arena and the other label
  domains, the current online rule). Undecided parses count as wrong; the
  denominator never shrinks. Because the offline score reuses the online
  rule, `report_crosscheck` (recomputed vs report.json `total_correct`) is a
  true offline==online probe — a mismatch means implementation drift, not a
  convention difference. Ground truth is auto-disambiguated by matching every
  observed `question_id` against the `domains/<domain>/dataset*.csv` files.
  Per-generation AND per-question tables (systematic-error localization),
  evaluator `predicted_score` calibration, and the significance file only
  include runs with n≥2 samples (n=1 runs are noise). The search_arena online
  rule change (regex extraction, paper-style) is DEFERRED — the draft cascade
  and landing steps are archived in `docs/17_polyglot小规模实验轮修复.md` §10.5;
  the offline tool needs NO change when it lands (score_mode dispatch follows
  the runtime self-description).
- **`gan_lineage_graph.py` — genealogy graphs + offline lineage audit** (per
  run: `lineage_inner_{lenient,strict}.png`, `lineage_outer_{lenient,strict}.png`,
  `lineage_audit.md`). Imports `analysis/visualize_archive.py:visualize_graph`
  UNCHANGED (colormap, valid_parent red/green borders, best-node diamond,
  dot layout); the data layer replays `events.jsonl` (`code_lineage` /
  `code_branch` / `inner_done` / `stagnation_break`). Border metadata reaches
  the renderer through a shim dir (`gen_<node>/metadata.json`); node ids encode
  代际 + marks (`g4·o3i1·nopatch·stag`). Git audit is read-only via
  `git -c safe.directory=<code_root>`: a generation with `applied:false`
  aliases its parent's commit (lineage expressed by ref equality, no new git
  parentage — reported as ALIAS, not MISMATCH); all refs resolving to one
  commit is reported as a degenerate tree, not an error.

## Conventions

### Design depth: shallow vs deep

- **Shallow design** = each agent's single config JSON in `gan/design/` (one `tools` slot per role; legacy aliases: `skills`, `eval_points`). Shallow operators may set **existing** keys, **declared dynamic keys**, or select/deselect **registered** tools.
- **Dynamic keys** are declared via `add_config_key` in `gan/design/schema_ext/<role>.json`, with the consumer registered in the SAME patch — declaration and consumer roll back together; undeclared/consumerless keys are stripped by the key-heal at persist. There is no `mint_operator`.
- **Depth classification** is by what a change touches:
  - *shallow* — edits the design config list only;
  - *deep delete* — removes the registry entry + source file via `unregister_component`;
  - *deep add/modify* — new tool or logic; must touch source via the gated `gan/tools/deep/request_source_access`.
- After a `modify` grant, planner/evaluator edit their granted copies with `edit_source`, confined to the instance workspace `src/`. Roles are never given raw `bash` (it cannot be confined). A repeated `request_source_access` on an already-granted path does NOT re-copy from `code_root` — in-scope edits survive; pass `refresh=true` to discard them and re-sync.
- **Deep-write recovery (6 layers, so a deep modification can actually land):**
  1. *copy* — `AccessBroker._safe_copy` writes a temp sibling + `os.replace` and only tries `copystat` best-effort, so a refresh can never fail with `Operation not permitted` just because the workspace copy belongs to another uid (the old `shutil.copy2` did).
  2. *backup* — every overwrite (`refresh=true`, session reset (parent-owned: `begin_session`+`end_session` of EVERY role call, so a new call's child never sees the previous copy), `clear_workspace` at an outer boundary) copies the actually-EDITED files to `workspaces/_backup/<role>/<instance>__<seat>/<seq>/` **outside** the purged tree, logs `workspace_backup{files,count,reason}`, and names the discarded files in the tool's answer. Nothing a session wrote is deleted silently any more; guard `scripts/local/test_workspace_cleanup.py` (21 checks: node key, both ends, quarantine).
  3. *merge* — each grant snapshots the baseline it copied FROM into `workspace/.gan_base/<rel>`. When the baseline has moved by commit time, `build_patch_from_workspace` runs `git merge-file -p <workspace> <grant-time base> <current repo>`: clean → the merged text becomes the b-side (the edit lands on top of the moved baseline); an unedited stale copy emits **no** diff (it used to emit a silent REVERT); a true same-line conflict REFUSES the patch and is reported (`patch_baseline_drift` event + `broker.last_patch_report`), and the session receives the refusal as a retryable reason ("refresh=true and redo") on BOTH seats instead of a silent empty patch.
  4. *visibility* — one unified diff per file means a registry JSON written by both `update_component` and `edit_source` lands only ONE write. `gan/patch.py:multi_writer_paths` derives that from the existing op records (no new IPC surface) and both receipts gain `multi_writer{path: [tools]}` + a `same_field_overwrite` event, so a lossy session is auditable.
  5. *EOL* — `_read_lines` reads in TEXT mode (universal newlines), so every diff line ends with LF while the working-tree file may hold CRLF bytes; `git apply` compares context BYTE-WISE and refuses each hunk with "patch does not apply". 168 of 253 tracked text files here are CRLF — including every `gan/registries/*.json` and `gan/design/schema_ext/*.json`, i.e. exactly what `register_component` / `unregister_component` / `add_config_key` must write (2026-11-01 `verify_deep_v2`: task-side patches to LF files landed 4/4, both planner self-improve registry patches were refused 0/2). `_file_eol` reads the terminator back from the BYTES and `_align_eol` re-terminates both diff sides with it (deletion hunks included), so the patch is byte-faithful without normalising the tree; guard `scripts/local/test_crlf_patch.py` (18 checks: the pre-fix diff is REFUSED, the aligned one applies).
  6. *ACL mask* — the workspace root carries a DEFAULT ACL for the role, but a default ACL is MASKED by the creating process's umask, and the driver's private umask is 0o077: `copyfile`'s 0666 then lands as 0600, the inherited `u:<role>:rwx` entry becomes `#effective:---`, and the role cannot even READ its own granted copy (measured 2026-11-02 `verify_deep_v3`: `_read_lines(b_file)` `PermissionError` killed BOTH planner self-improve seats before the patch was ever built — `sudo -u rsi_gan_planner head` on the live copy = Permission denied). `_safe_copy` re-asserts `0o660` AFTER `copystat` (chmod rewrites the ACL mask, never the ownership), so the inherited role entry stays effective; guard `scripts/local/test_ws_acl_mask.py` (11 checks).
- The task agent has **no always-on tools**; its capabilities are all opt-in tools.

### Ablation switches (`docs/11_消融实验设计.md` is the authority)

- Keys live in `gan/framework/loop.yaml`: the `ablation.*` block (A/B/C/D/E groups) plus `source_access.deny_deep` (B1). CLI: `--ablation KEY=VALUE` (repeatable; `deny_deep` is aliased to `source_access.deny_deep`). The driver forwards the merged section to `gan.outer_worker` as an explicit `--cfg-overrides` JSON argv arg (never env).
- Enforcement is **split across the process boundary** under the fix3 sandbox (see "Sandboxing & activation"): A1–A6 / C1–C4 / D / E are projections computed in `loop.py` before the role call and cross as plain args; B1 / B2 / B3(deep) are enforced by the root-side `AccessBroker` the child reaches via RPC; B3(shallow) / B4 are enforced by the design tools' `shallow_op_error()` **inside the child**, reading the flags mirrored onto `_RemoteBroker`. Moving a check from one side to the other without a cross-process test silently voids that arm.
- Guards: `scripts/local/verify_deny_deep.py` (19 assertions) and `scripts/local/test_b1_cross_process.py` (14, real IPC).

### Design healing (self-improve exit) — batch 35, B26 phase 2

- The role design file is written by the SESSION (`Role.save_self_config`, at
  session end, BEFORE the loop learns the patch outcome), so EVERY self-improve
  exit heals it against the **committed** tree: `loop._heal_self_design` runs on
  all four exits. Both directions are legality-only (never an effect
  review, so a deliberate shallow edit is never touched):
  - **forward** — `heal_design_keys` + `heal_design_slots` strip names/keys the
    committed tree cannot deliver (`design_dangling_stripped`,
    receipt `design_stripped`);
  - **reverse** — `heal_design_removals` puts a selection BACK when the session
    scheduled a deep removal (`unregister_component`), dropped the name, and the
    component is *still* committed (the removal never landed:
    `design_selection_restored`, receipt `design_restored`). A forward-only heal
    cannot see this: nothing is *dangling* when only the DECLARATION stops.
  - Evidence is structured only: the session `records` + the role design as it
    was BEFORE the sessions ran (`loop._self_design_pre`; without it a this-session
    `deselect_component` record is the only admissible evidence — absence alone
    never licenses adding a name back).
- `stage` names the EXIT (`self_improve_success` / `_exhausted` / `_no_patch` /
  `_apply_failed`), `outcome` its meaning; the patch loop DECLARES its stop as
  two booleans (`patch_repeated` / `patch_retries_spent`) → receipt
  `budget.kinds` (a LIST, never a precedence pick).
- **Convergent & idempotent** (nested / chained heal): both directions share ONE
  predicate ("does the committed tree resolve this name"), so forward pruning
  leaves `tools subset-of resolvable` and the reverse direction may only re-add a
  name it already resolved — no pass can manufacture a new dangling reference, a
  second pass is a no-op, and chaining into the next outer's startup
  `repair_dangling_designs` cannot oscillate. `loop._self_design_residue`
  re-runs all three stages on the persisted result as a tripwire: any second-pass
  change is reported (`design_heal_not_converged` + `design_heal.converged=false`).
- The DRAFT the session proposed is snapshotted before the heal overwrites the
  file (`ckpt/design_drafts/<role>/outer_<N>_draft.json`, audit / replay only,
  never a lineage parent): **draft = what the attempt proposed; `design/<role>/
  config.json` = the aligned state that becomes the next outer's parent**. The
  facts ride the self receipt (`design_stripped` / `design_restored` /
  `design_heal{stage,outcome,converged,draft_path,ckpt_path}`). `save_self_config`
  stays where it is — `DesignStore.save` is atomic (tmp + `os.replace`), so the
  heal's re-save opens no new torn-file window.

### Code base lineage (single layout: role commits ride the task tree; split: a separate repo)

- **Single layout only**: the *working* base is the selected node's commit plus
  the role self-improvements stacked directly above it: `loop._carry_role_commits`
  (split layout needs none of this — role code has its own repo and no task
  checkout can reach it). A self-improve commit belongs to the RUN, not to
  any task node, so returning the bare parent silently reverted every earlier
  self-upgrade at the next parent switch (measured 2026-11-02 `verify_deep_v4`:
  planner's `f5ad5a5` — a 125-line tool plus its registry entry — vanished in
  outer 2, which then produced a `no_code_patch` and the exit heal reported the
  name as "not registered"). Only `checkpoint.code.commit` was carrying it, and
  only the RESUME path reads that.
- **The lift is conditional, and the condition is what makes it safe**: a
  candidate tip is accepted only when it is a descendant of the parent AND every
  commit in `parent..tip` is a role commit (`_role_commits` or the
  `self-improve <role>` subject). Using the raw outer-entry HEAD would be wrong:
  LCB routinely selects an EARLIER node, and the entry HEAD then also carries
  the later task generations — a base that lineage says belongs to someone else.
  Unqualified ranges leave the base untouched, so this can only ADD role
  commits, never move backwards or mix sibling lines. Audited as
  `code_base_with_roles{parent_commit,base,role_commits}`; guard
  `scripts/local/test_role_base_carry.py` (18 checks incl. the gen0-selected
  leak and the sibling-line case).
- Node `meta["code_commit"]` still records the TASK commit only, so the lineage
  graph and ref reconciliation are unchanged by the carry.

### Knowledge base (pull-based)
- `gan/components/<role>/knowledge/*.md` are **data** — not registry entries, no `name=stem` contract, never executed.
- The planner authors task-side notes via the deep patch channel; the whole committed base is materialized into the task sandbox each generation (`.gan_runtime/knowledge` + `GAN_TASK_KNOWLEDGE_DIR`; per-note/total caps, skips reported).
- The task agent reads on demand via the opt-in `knowledge` tool. Planner/evaluator read their own (and task-side) notes through the normal access channel (`request_source_access(view)` + `list_dir`/`read_file`) — never an un-audited side door.

### Issue continuity across rounds and outers

- **Two identifiers, two jobs.** `issue_id` is a *per-round handle* (`i-1`, renumbered whenever a round has no parent list to continue — a fresh outer, a branch off `initial`). The framework prefixes it with the generation (`g<genid>/i-1`) in `loop._qualify_issue_ids`, so handles are globally unique; a bare `i-N` echoed by either role is normalized back to the parent's qualified id (`_normalize_issue_refs`) instead of silently becoming `unjudged`. `issue_key` is the *cross-round identity*, drawn from the CLOSED vocabulary in `gan/framework/issue_keys.py` (18 live `<domain>.<facet>` keys + 2 RETIRED names kept only so old ledgers fold unchanged, docs/20 §6.14–6.16; `other.new` is the only escape hatch). Measured: A0 re-raised the same cost defect ten times under `i-2, i-4, i-5, i-4, i-1, i-3, i-6, i-1, i-1, i-1`; A6 re-raised its access bug three times under `i-2, i-4, i-2`. Nothing could join those, so every outer re-discovered them.
- **Cross-outer issues are stripped, and NOT for budget reasons.** The live round-trip list is dropped when the selected parent comes from a different outer because the causal chain is broken there (evaluator's own design, restored parent design and code branch all changed) and its `suggested_fix` was written against that older state. What crosses the boundary is the ledger projection instead — **病史, not 处方**.
- **`ckpt/issues/ledger.json`** (`gan/framework/issue_ledger.py`, `WriterToken`-guarded) accumulates five observations per key — `raised`, `judged_fixed`, `judged_unfixed`, `stance`, `retracted` — joined in `loop._update_issue_ledger` (the only place that owns both parent and child nodes: the raise lands on the node, the verdict/stance lands on its child). Derived `status` = `open` / `fixed` / `not_actionable`; a raise after a fix **reopens** it.
- **`ckpt/issues/observations.jsonl` is the per-observation AUDIT TRAIL behind that ledger** (`paths.issues_observations_path`, written by `apply_round` from the SAME validated list it folds, under the same `WriterToken`). `ledger.json` is a derived aggregate — it can say `verdict_unsupported=4` but never which four — so each folded observation also lands as one JSONL row with a STABLE field set: `seq/ts/outer/genid/issue_id/key/kind/claimed/truth/unsupported/state_before/state_after/stance` (absent evidence = `null`, so "missing" is never confused with "not applicable"). Rules: one row per folded observation (the trail cannot disagree with the counters); a re-folded outer REPLACES its own block (resume never duplicates) and other outers are untouched; `seq` is unique and increasing across writes (a replaced block leaves a gap, never a reused number); an EMPTY fold leaves the file untouched (a resumed outer that finds nothing must not erase evidence); no free text. Read back with `issue_ledger.read_observations(output_dir, outer=/genid=/kind=)`; `summary()` exposes the row count as `observations`. Guard: `scripts/local/test_issue_observations.py` (40 assertions incl. the loop wiring that stamps the qualified `issue_id` and the checker's pair truth).
- **`carried_over`** (injected only when the live channel is empty, and suppressed by the C2/C4 text ablations) carries **no `issue_id`, no `description`, no `suggested_fix`**: the incumbent evaluator is told to re-detect and re-prescribe. `framework`-owned keys (`access.grant-broken`, `harness.infra`, `process.observability`) are never carried to the planner — it has no operator for them (A6's evaluator said so itself: "根源在文件访问/路径解析层，非 planner 的 prompt/config 算子可直接修复").
- **Per-domain key scope + meaning delivery (docs/20 §6.13).** A key is `(owner, meaning, scope)`, not a bare name. Two tag forms ONLY: `any` (universal) and `domain=<name>` (one registered domain; a key may list several). There is deliberately **no capability-class tag** (no "all label domains"): the four label domains share neither a label vocabulary (accept|reject / model_a|model_b / 4 ordinal levels / 0-7) nor a checkable fact (paper_review's `contract_ok` is computed AFTER the lenient verdict parse, the others before), and a class tag silently re-applies one domain's key to another's defect. Scope = "is the defect OBSERVABLE here", never "is it mechanically checked here": `policy.constant-output` is UNIVERSAL (identical output for every sample exists in every domain) even though its shipped checker reads `label_distribution` and therefore answers `UNKNOWN` elsewhere — that is the honest three-state answer, not a scope rule; `policy.overcorrection` is UNIVERSAL and ships NO checker at all ("a fix overshot and now breaks what used to pass" is a regression claim every domain can exhibit, and no mechanical fact decides it — the old PAIRED criterion's need for a binary decision rule, not the phenomenon, is what had pinned it to one domain, docs/20 §6.15). `process.dead-end` is the same shape: its mechanically decidable half was SPLIT OUT as `process.repeat-loop` (docs/20 §6.17) instead of narrowing the old key, because a narrowed meaning retroactively re-judges history. Adjudicated today: `policy.{accept,reject}-bias` / `policy.under-discrimination` = `paper_review` only (accept/reject is ONE domain's vocabulary; `search_arena`'s "always model_a" is a position bias, not leniency); `design.contract-format` = the exact four `contract_ok` domains, listed by name; `delivery.contract-violation` = `polyglot` while `delivery.incomplete` (coverage<1: some question produced nothing gradeable) is universal, docs/20 §6.16; **a domain may legitimately have ZERO domain-specific keys** (`imo_proof`, both `balrog_*`) — it gets the universal set and is told so, and a domain-shaped defect with no key goes to `other.new`. Resolution needs the domain NAME only (never the config): `keys_for_domain(domain)` = universal + that domain's keys, `None`/unknown → universal set, and the ingest gate is INERT without a stamped domain (legacy/unstamped sessions unchanged). Measured reason: in the polyglot-only corpus (79 runs / 243 issues) `policy.accept-bias` (22) and `design.contract-format` (29) were the two most-misused keys, both permanently undecidable there, because the evaluator was handed bare names (`vocabulary_text` had zero callers). DELIVERED as text — `issue_keys.prompt_block` into BOTH evaluator phases (blind + reveal) and a `Keys in play` glossary of only the keys in play for the planner — and ENFORCED at ingest: `report_issue` records an out-of-domain key as `other.new` with the applicable list (a finding is never dropped), while `amend_issue` REFUSES an out-of-domain re-key with the same list. `validate_issue_key` stays domain-BLIND (a resumed run must fold history written under another scope); the two scope fields are instance-private on `EvalContext` (not dataclass fields → `asdict` / IPC validation untouched); the build-time choice is logged as `issue_scope{domain,kind,keys,universal,specific}`. Guard: `scripts/local/test_issue_vocabulary.py`.
- **Issue board + retraction (docs/20 §6).** The evaluator's three sets have two views: **J** (previous-round issues) is injected and judgeable in BOTH phases, **C** (`carried_over`) is blind-only context, **R** (this round) is read/write in both (`amend_issue` / `retract_issue`). `judge_fix` and the delivered issue list are FINAL VALUES — `EvalContext.add_fix_verdict` upserts by `issue_id` (a re-judge replaces, never double-counts the ledger). A retraction is filtered at ONE seam (`loop._delivered_issues`, feeding `make_feedback`), so the planner, the next judging set and the ledger's `raised` never see it, while `eval.json` keeps the full list + `retract_reason` as the audit trail. Reporting hygiene (`retracted` vs `disputed` vs `declined`, two rates, never summed) rides `recent["issue_hygiene"]` into the evaluator's self-improve and is deliberately NOT a fitness term.

- **Stopping the loop.** `issues.not_actionable_stances` declined stances (`out_of_scope`/`disputed`) with zero confirmed fixes mark a key `not_actionable`, and it stops being injected. Config: `issues.{ledger_enabled,carried_limit,not_actionable_stances}` in `loop.yaml`.
- **`verdict_stability` = per-issue mechanical truth (2026-10 v2).** `hits / verified`, where each judged issue's truth comes from `gan/framework/issue_checks.py` — three states (`PRESENT`/`ABSENT`/`UNKNOWN`) computed from node facts the framework already records (`report_summary`, `toolset_report`, `harness_rc`, `cost_tokens`, the grant-time readability self-check, the archived task trajectory's stop records), paired as "present in the parent → absent in the child". Bound by `issue_key`, never by a predicate the evaluator writes. Ten SINGLE-generation checkers ship: `cost.tokens`, `cost.truncation` (the child trajectory's cap records — `token_budget_stop`/`tool_budget_stop`; a `tool_repeat_break` is a repetition fact, not a budget one), `harness.infra`, `design.contract-format`, `access.grant-broken`, `policy.{accept,reject}-bias`, `policy.constant-output`, `delivery.incomplete`, `process.repeat-loop` (the repetition profile recomputed from the archived rows, threshold = the run's own `loop.tool_repeat_limit`). NO pair checker ships (its one user was deleted; the branch is retained, unused, docs/20 §6.15). `UNKNOWN` on either side is excluded (never a miss); a defect already `ABSENT` in the parent is `unsupported` and excluded too. `verified == 0` → `None`, neutral in `F_e`. The old definition — one outer's whole verdict vector against the single shared bit "did the mean score rise?" — is GONE: it scored an honest evaluator 0.0 on A1 (planner disabled, so 19/20 `false` claims were correct, but the score rose anyway). Old supernodes keep an unrecomputable old value, told apart offline by `evaluator_stats.verdict_stability_basis` (`"issue_key_checks"` = new). Diagnostics only, not consumed by fitness: `verdict_verified` / `verdict_hits` / `verdict_unsupported`.
- **Checker thresholds (`issues.check.*`)** are calibrated, not arbitrary: `bias_share=0.65` (the pilot's real leniency cases sat at 0.67–0.70 accept against a 0.50 truth share, so 0.75 called a real defect fabricated); `min_samples=10` for DISTRIBUTION claims (at n=2 shares are {0,½,1} — noise, so `UNKNOWN` is the honest answer); `constant_min_samples=6` for `policy.constant-output`; `repeat_min=3` only for a run whose breaker is off (otherwise the run's `loop.tool_repeat_limit` rules); the old `acc_tol` died with the overcorrection criterion (docs/20 §6.15).
- **Ordering invariant**: at an outer boundary `_update_issue_ledger` MUST run before `_record_supernode` — the supernode reads `verdict_stability` back from the ledger that call just wrote.

### Instances & scheduling

- *instance* = role + workspace + trajectory. The task agent refreshes every **inner** generation (per `genid`); planner/evaluator every **outer** generation (`loop.py:_refresh_roles`, `*_factory` args from `build.py`).
- Each instance gets `toolsets/<role>/<inst>/` and `trajectory/outer_<O>/...jsonl`; tooling is re-assembled with `clear=True`, so deselected components actually disappear.
- The source workspace is keyed by role instance (per outer): `workspaces/<role>/outer_<O>/src`, shared by that outer's plan/evaluate/self-improve passes, and cleared at each outer start.
- Single-chain: no accept/reject and no parent selection for planner/evaluator. Each outer saves a checkpoint; the next outer starts from the previous checkpoint's design. `outer_improved` is logged, not enforced.
- The two role self-improve sessions inside one outer run in **parallel threads**; their write surfaces are seat-disjoint by `frozen.SEAT_WRITE`. Only the fast patch apply+commit serializes on `code_repo._TREE_LOCK`, staging exactly the patch's own files (attribution-clean).
- Credentials travel as an explicit `api_key` argument and the toolset load-report sink as an explicit parameter — never process-global `os.environ` swaps; `AccessBroker.last_result` is thread-local.

### Output layout — `gan/framework/paths.py` is the single source

| path | contents |
|---|---|
| `ckpt/` | recovery; per-run git tree `code/`; `code.json` manifest; `design/`; `design_drafts/<role>/outer_<N>_draft.json` (audit-only pre-heal self-design snapshots) |
| `logs/` | `events.log`, `*_tree.log`, `*.log` |
| `trajectory/outer_<O>/…` | role trajectories; the outer root label is INSTANCE-DERIVED (`outer_` + instance suffix: main `outer_N` → `outer_N`, outer-select eval instances `outer_N_eval` → their own tree — one rule shared by `BaseRole.traj_outer`, `role_process._prepare_paths` and the role broker's ACL write root); outer-level files are attempt-keyed `<role>__<attempt>.log` (one per loop instance, assigned at role construction so content + stop records share one file; directly-constructed roles use `<role>.log`; readers merge canonical + attempt siblings, newest first; outer-select eval rounds archive the evaluated task child through the same `collect` pipeline as `trajectory/outer_<N>_eval/eval_outer<N>_s<M>/task.jsonl` (+ sidecar), advisory on failure) |
| `scores/scores.jsonl` | decision records (JSONL, one per row) |
| `runs/<genid>/` | small evidence: `packet.json`, `eval.json`, `feedback_digest.md`, `patch_receipt.json`, `patch_proposed.diff` |
| `work/<genid>/` | ephemeral, pruned (`utils/prune.safe_rmtree`: best-effort sweep, failures RECORDED — `rmtree_failed` event with the survivor list — never raised; root-phase payload extraction normalizes ownership to the run owner so the tree stays cleanable) |
| `workspaces/<role>/outer_<O>/` | per-role workspaces |

`ckpt/checkpoint.json` = the latest checkpoint, overwritten atomically; outer boundaries also write an immutable `ckpt/outer_<N>.json` (archived as `ckpt/outer_<N>_<ms>.json` when the same outer re-runs). `restore_trees` appends an `op=reset` event instead of truncating the log.

### Trajectory access

- Every agent writes structured **JSONL** (one file per instance) via shared `utils/trajectory_log.py`; `gan/framework/trajectory.py` (frozen — redaction is part of the trust anchor) archives + redacts task trajectories and also redacts role sessions (`Role.run`).
- The visible set is explicit: `AccessContext.trajectory_genids` (evaluator = current + parent; planner = parent; self-improvement = this outer's generations + the direct parent). `read_trajectory` reads visible task generations; `read_session_trajectory` reads the role's own sessions over the declared `AccessContext.session_outers` (self seat: this outer + the previous; other seats never reach it — labels: genid-qualified for the current, `outer_<O>/`-prefixed for extras, ONE rule shared by materialization and the tool fallback).
- The current generation's task trajectory is archived **before** evaluation; the fixed-root eval round's task trajectory is archived through the same `collect` pipeline when the round completes, under the eval round's OWN tree (`trajectory/outer_<N>_eval/` — planner sessions included), advisory on failure — it is not a decision generation.
- Rendered decision views mark their cap explicitly (`...[render truncated at max_chars=N]`): a capped VIEW is distinguishable from a short archive (field audit small_1030_095410 — a default-cap read was misread as truncated files). `ts` is authoritative; `time` is UTC for every writer (driver/loop/sandbox TZ views differ by design).

### Sandboxing & activation

- Each generation runs in a **minimal allowlist copy** `work/<genid>/repo` (agent runtime + domain package, datasets excluded; patched inside the copy when a deep patch exists). Benchmark labels are read by the harness from `repo_root`, passed only via the CLI `--dataset_root` argument to the parent harness — never written into the task child's env/payload; `GAN_DATASET_ROOT` is scrubbed from every child env.
- **Secure sandbox boundary (fix3-main-sync)**: the GAN loop runs ONLY through the sandboxed driver (`scripts/run_gan.py` / `gan.driver.run_gan_driver`, launched via `sudo` as a normal user with the three `*_SANDBOX_USER` env vars — see README "Environment deployment"); the legacy `--in-process` option is hard-disabled and only ONE `--domains` value is accepted. Every worker is dropped to a dedicated UID (`setpriv --bounding-set=-all --no-new-privs`) inside a bubblewrap namespace (`--unshare-all --unshare-net --cap-drop ALL`, a synthetic credential-free `/etc` from `gan/framework/sandbox_etc.py` — which also projects package-owned `/etc` subtrees (such as `/etc/java-*-openjdk` so OpenJDK's `conf/security` symlinks resolve, and the Debian `alternatives` registry so `/usr/bin/cc` — rustc's linker driver — resolves through the sandbox's read-only `/usr` view)), with role/seat-scoped write roots granted and reclaimed via POSIX ACL (root-side brokers reconcile stale ACLs after a crash). Provider credentials never leave the root-side `ParentLLMProxy`: children get scoped `sk-gan-` tokens delivered as sealed memfds (never argv/env), planner/evaluator run as separate seat processes hosted by `gan/framework/role_process.py` (the one sanctioned framework→roles import). Per-domain sandbox profiles in `domains.yaml` are fail-closed (missing/disabled profile or `gpu != none` refuses the run). Resource budgets (cgroup/CPU/mem/pid/disk, #7) remain deferred.
- **Cross-process contract (role seat ↔ broker, fix3)**: because a role session runs in a child and its tools call back over IPC, three things are NOT automatic — (a) `role_process._validated_result` validates each role method's return dict by **exact field set**, so a field added to `planner.plan()` / `base_role.self_improve()` / `EvalContext` must be mirrored there or *every* result is rejected (plan -> `planner_failed`/`inner_invalid` with a null score; self-improve -> `self_improve_error` degrading to `kept`, i.e. the role never evolves); (b) `_RemoteBroker` must mirror the broker's ablation flags (`deny_deep`/`deep_view_only`/`shallow_prompt_only`/`disable_shallow`, carried in `broker_info`) or the child's tool-layer checks see all-false and B3/B4 silently no-op; (c) an exception raised in the broker reaches the child only if `_RemoteBroker._rpc`'s name→type map knows it, else it degrades to a generic `RuntimeError` the catcher misses (this is how B1's `SourceAccessDisabled` broke).
- **Activation**: always-on → `gan/tools/`; opt-in → `gan/components/` (registered, selected by design config). Plumbing (`deep/`, `design/`, `work/common/`) is frozen; only `work/<role>/` and the task components/registry are evolvable.

### Model config

- **Model config**: single source is `gan/framework/models.yaml`, read only by `gan/framework/models.py` (`resolve`/`resolve_entry`/`resolve_section`/`describe`) — pure lookup, no env, no fallback, no precedence chain. Sections: `gan.{task,planner,evaluator}`, `dgmh.{meta,task}`, `domains.<role>` (non-task domain roles only). Entry = plain model string or mapping `{model, reasoning_effort}`; `resolve()` returns the model STRING; `resolve_entry()` returns the normalized entry and validates at startup (unknown keys / unknown `reasoning_effort` fail before any run). `reasoning_effort` contract: `low|high|max` (NOT the OpenAI enum; defined as `agent.llm.REASONING_EFFORTS`), travels EXPLICITLY as function/CLI argument — never env: roles threaded `build factories -> Role -> chat_with_agent -> get_response_from_llm`; task child `DomainTaskRunner -> run_harness_and_report -> domains.harness --model/--reasoning_effort -> stdin payload -> TaskAgent` (broker mode: fixed in root-side broker config, same models.yaml entry). **The task agent shares the driver's model** (explicit `domains.harness --model` arg). Effective config recorded at runtime (`events.jsonl: model_config` for GAN, `[model_config]` log line for DGM-H, `Node.meta["model"]` per generation; proxy audit adds caller's `reasoning_effort` per call). Do not read `models.yaml` anywhere else.

### Write path, ledger, and audit

- **Front-loaded write policy**: `edit_source` is the only official source-edit entry and uses the centralized frozen authorization helper before mutation. Dispatch validates declared `edit_source` inputs before invoking tool code. Commit and load/preflight layers also apply a conservative AST policy rejecting raw writes, subprocesses, and dynamic execution in agent-owned Python. Framework plumbing is explicitly exempt because it legitimately writes state; the AST policy is defense in depth, not a replacement for a real sandbox.
- **Ledger write gate (B46 step-1)**: decision-grade artifacts (`scores/scores.jsonl`, design configs, checkpoints) are written only through guarded framework entry points that require the per-run `WriterToken` (`gan/framework/ledger.py`, minted once in `build_gan_loop` and threaded explicitly — never env, never module-global). Unguarded writes raise `LedgerError`; agent-owned source importing a guarded writer module (`gan.framework.scores` / `gan.design.store` / `gan.framework.checkpoint`) is refused at the registry and commit gate via the same AST issues channel (`observed_ledger_writer`). The token is an identity, not a secret — file-level tamper DETECTION is deferred step 2 (hash chain, unchanged trigger); step 2's role (batch 4): the detection compensation for application-step BYPASS — the write side's existence control (grants / AST gate / `WriterToken`) is strong but heuristic, the read side's is absolute. Regression suite: `scripts/local/regress_ledger_gate.py`.

### Data flow and boundaries

- **Permissions = capability by existence (batch 4 axiom)**: reads are physical absence without a grant; writes are not applied without capability. Enforced by what the framework MOVES (`AccessContext` role+seat; REQUIRED no-default on `set_access_context` / `frozen.write_roots` / `frozen.is_allowed` / `AccessBroker.grant` / `AccessBroker.check_patch` / `code_repo.apply_*`; no `legacy` seat; `frozen.any_seat_allows` is the only deliberate union query — classification, never authorization; `AccessBroker` refuses repo-root / self-containing / oversized grants; local check: `scripts/local/test_frozen.py`).
- **Split layout: derived view ≠ authority (docs/12, docs/20 §8)** — the DEFAULT for new runs (`--layout` / a run's manifest decide; an inferred mismatch is refused, an explicit one needs `--migrate-layout`). `code_root` is one tree in single layout but the DERIVED composed overlay (base+task+roles, no `.git`) in split: fine for a plain `open()`, NEVER for git-backed, write-locating or role-namespace work — those resolve the OWNER repo via `RepoRoots.repo_dir` (`AccessBroker.check_patch`, `_resync_workspace`, `role_broker._copy_runtime_projection`; `gan/design/schema_ext/<role>.json` is the one cross-layer file, taken from the roles repo). Wrong slot ⇒ `RepoIntegrityError` or a silent revert diff. outer-select restores + self-checks the (design, roles-commit) pair (guards in `scripts/local/`).
- **Reserved cost keys & context-management seam (docs/10 phases C/D)**: authority is `gan/framework/cost_keys.py` (`validate_cost_config` shared by schema/set, `effective_all` the ONLY clamp, `cost_keys_applied` events); task budget keys ride the harness stdin payload (never env). Phase-D seam: `agent/llm_withtools._counting_llm` is the single per-turn assembly point — `CMSession` (per-seat, snapshot-loaded) rewrites only what is SENT; per-entry copies keep canonical history + raw trajectory rows untouched; the canonical rebuild is gated by `seam_applied` (never the sent-view length), so a legally EMPTY sent view still preserves the prior canonical history (docs/19 §12.42); modes `passthrough` (kill switch) / `slice` / `compact_conservative` / `custom`; audit via `cm_violation` / `cm_*` events and the `cm_events.jsonl` sidecar; runtime `cm` savings are DERIVED, never billing. The runtime CM numbers are FOUR separate calibers (docs/19 §12.46, §12.54): the view STATE (`substituted`), the view-transition FLOW split by SOURCE (`saved_chars` per turn is seam-only; `est_chars_saved` is the total, with the agent tool-face half exported as the conditional `agent_saved_chars` / `est_saved_agent` — the two never mix), the SHAPER of the send (conditional `send_source`: `identity` = passthrough sent the raw history, `author` = a named assembly returned its own history, ABSENCE = the framework post segment rendered the send), and the SEND FACT — claim vs wire (`cm_send_fact`, one per LLM call: the widths the render PROMISED against the widths the client actually built, with a conditional signed `drift` + per-entry `mismatch` only on disagreement and `compare:false` where the framework produced no claim). It exists because a rendered view could be dropped between the seam and the provider while every other number stayed healthy — the silent no-op of docs/19 §12.54-C. History entries carry ONE text carrier, `content`; the rendered form of a send copy is the framework-private projection `_cm_sent` (written only by `render`, consumed and stripped only by the payload builder in `agent/llm.py`, deliberately absent from the assembly portal surface) — so "raw" and "rendered" are two keys with two meanings instead of one key with two. The OP-REFUSAL family is split by `cm_violation.source` (`policy_face` | `seam_record`), and the AGENT tool face rides its own UNCOUNTED `cm_face_violation` (`face="agent"`, docs/19 §12.47) — it is outside the `count_ops` universe, so it never moves `violations`/`ops_refused`; scanners must subscribe to both event types. One `_turn_stats` builder feeds both the normal and the synthetic `cm_view`, so their calibers cannot drift. The cost-record `cm` node keeps three facts distinct by construction (docs/19 §12.43): a failure is a STRIKE event, a disabled flag is a STATE (bool), an overrun is ADVISORY — never summed together; the refusal/breach families stay separate keys too (`cm_violations` = the counted op-refusal half, `cm_face_violations` = the agent-face half — audit-only, never degradation, docs/19 §12.50 — and `cm_*_violations` = contract breaches). The cost row's `cm` node is ONE pure transform (`loop._cm_cost_node`) gated on "a session exists" — never on `turns`, so a 0-turn session's `policy_disabled`/`assembly_disabled` facts are not mistaken for "CM was never wired", and the whitelist's two-way coverage (no dropped field, no dead entry) is tested against a session that can report everything (docs/19 §12.64). The evaluator's receipt `budget` (and its reduced `cm`) is a NAMED projection with explicit allowlists (docs/19 §12.44), and the task child's CM degradation reaches both roles once each (planner `budget.task_cm_degraded`, evaluator `run_summary.task_cm_degraded`) — covering RUNTIME strikes/disabled AND the BUILD-time `cm_session_degraded` fact (docs/19 §12.47.7).
- **Planner→evaluator isolation**: every evaluator-facing channel is a NAMED PROJECTION (explicit allowlist transform) — summary is ops-only (files exited; changed files are an outcome fact owned by `meta_view.agent_code_patch.files`, grant facts ride `ops[].paths`), receipt exposes only outcomes (`receipt.design.ops`), run summary exposes only `run_summary.meta`/`run_summary.receipt` (no `rejected_reason` full text, which quotes the planner's artifacts), feedback digest exposes only `issue_id`/`accepted`/`stance`. A NEW meta key or receipt field is invisible to the evaluator until its projection is extended on purpose (default-deny, mirroring the role access allowlist). The planner responds to issues with a REQUIRED structured stance (`response_kind`: acted / acted_differently / out_of_scope / disputed / deferred) — the evaluator calibrates on decisions, never on persuasion. `accepted` is the planner's ACKNOWLEDGEMENT of a finding (a claim by an interested party, never a ruling): `acted*` / `deferred` / `out_of_scope` all accept, only `disputed` denies — so the `accepted_*` cells mean "he admitted it", not "it is real" (docs/20 §7). The agent-code patch pipeline is ONE named object (`meta_view.agent_code_patch.outcome` ∈ `applied`/`rejected`/`no_patch`) rather than the old `patch_applied` boolean, which read as "the solution never landed" and could not separate "no patch proposed" from "proposed and rejected"; `no_patch` is normal and delivery is a DIFFERENT fact (`report_summary.solution_patch_summary` / `delivery_audit`).
- **Artifact vs rationale (B29, batch 16)**: the ARTIFACT under evolution gets structural facts; the planner's RATIONALE gets nothing. `set_prompt` / `set_config(key="prompt")` record `prompt_change_facts` (chars/lines/prev_*/added_lines/removed_lines/similarity/char_similarity/char_survival/changed_from_to/sha256_12/empty/equals_seed — numbers and hashes only, never text), and `DesignContext.record` stamps `target_role` for every design record (framework-owned, written after the caller's fields so it cannot be shadowed). Those facts are whitelisted into `build_diff_summary` and `receipt.design.ops`. The prompt TEXT is deliberately not projected: it is audit evidence the evaluator may fetch from the task trajectory (`read_trajectory` archives the child's input message verbatim, redacted only for benchmark/score strings), never an assertion pushed into its decision surface — the isolation is on the PROMPT surface, not on the read surface; the AUTHOR side reads its own draft via `get_config` (same object the R2 gate compares against). This does NOT relax the `respond_issue.feedback` rule: its derived statistics stay banned.
- Evaluator feedback is **text** (a digest), not a numeric reward; the evaluator must not fit the benchmark score (blind score first, then reveal).
- **Framework output contract (F4/C1)**: every domain declares the final-answer requirement either structurally (`domains.yaml` `output_contract`, e.g. label vocabulary) or by prediction source (polyglot: the workspace diff is the deliverable; imo_proof: the response IS the proof). `derive_response_contract` reduces that to ONE sentence with THREE consumers — an explicitly labeled "Output contract" section in the task child's instruction (assembled AFTER the role-authored design prompt; travels via `GAN_RESPONSE_CONTRACT`), the format-repair turn's requirement, and a framework-owned `output_contract` field in `get_config`'s keys view (stamped onto the design context by the loop, so the planner SEES the contract at the point of rewriting the task prompt). `GAN_RESPONSE_CONTRACT` must be listed in ALL THREE `_TASK_ENV_NAMES` whitelists it crosses (`gan/framework/task_execution.py` source + the `domains/harness.py` and `domains/task_worker.py` child hops) — an unmirrored key dies silently at that hop (observed live; guard `scripts/local/test_task_env_mirror.py`). The injection is immutable by construction — the contract is not a `set_config` key and lives in no writable surface; a role rewriting a DIFFERENT contract inside its own prompt is NOT blocked (soft constraint: the author has seen the contract, and online scoring always follows the framework rule, so a competing contract is self-defeating).

## Driver-mode field lessons (v5.1 real-API round)

Lessons from the first driver-mode rounds run end-to-end against a real
OpenAI-compatible gateway — each was invisible to the offline smokes:

- **Latency-dependent transport bugs need slow fakes.** `LocalLLMRelay` held a
  10s socket timeout across its whole pump lifetime: every response slower than
  10s was silently dropped while the proxy still completed and audited it
  (`llm_call 200`), and the C1 dispatch timeout (600s) then abandoned and
  retried into the same wall — an infinite loop in which only <10s calls ever
  landed. Fixed by lifting the timeout after connect. Offline smokes passed
  because the fake upstream answers in ~0ms; smoke transports against a
  deliberately SLOW fake (e.g. 15s) too.
- **`driver_done` must be exercised, not assumed.** The first round ever to
  reach `outer_done` then died at the final teardown line (`relay.close()` did
  not exist; rc=1 AFTER every artifact — boundary snapshot, checkpoint, scores,
  receipts, lineage refs — was durably written). Judge a round by its events
  through `outer_done`, not by the exit code alone.
- **Trajectory attempt-keying is construction-time.** Role instances receive
  the loop's per-instantiation attempt id at construction (factory arg), so all
  outer-level writers (session content, stop records, redaction) resolve ONE
  `<role>__<attempt>.jsonl`; `read_session` merges canonical + attempt siblings
  newest-first. Before the fix, construction bound the canonical name while
  session content resolved the attempt name — one session's record split across
  two files.
- **Deployment constraints that fail fast:** `output_dir` must be owned by the
  post-drop caller uid, outside `/tmp` (tmpfs shadowing) and outside the repo
  tree; symlink-based venvs (python → /usr/bin/…) fail the trusted-interpreter
  realpath check (conda or `--copies` venvs pass).
- **`score: null` with an invalid prediction is a task-quality outcome**, not an
  infrastructure failure — the lineage machinery records an auditable dead
  branch and the next outer plans from the parent's commit.

## Field lessons for AI agents (tool-channel discipline)

Lessons from a coding round that briefly concluded "the tool channel is
untrustworthy" — the session log later proved every anomaly was
self-inflicted. Recorded so the failure pattern is recognizable and
non-repeatable:

- **An unexpected tool result is a hypothesis to test, never a verdict.** The
  correct reaction to output that contradicts expectations is a SECOND
  INDEPENDENT CHANNEL (write command output to a log file and `read` it;
  re-run; grep the session log), not escalating to "the environment
  fabricates". A wrong verdict built on one channel then poisons every
  downstream decision.
- **Relative and absolute paths are the same file.** Edit results show
  workspace-relative paths, reads show absolute ones (`gan/...` vs
  `/root/HyperAgents/gan/...`). A path-display difference is not evidence of
  "two different file states"; neither is seeing the same path twice.
- **Do not cite your own memory as evidence about files.** Several
  "contradictions" resolved the same way: the memory of what was just written
  was wrong, the file was right. The previous turn's recollection is not
  ground truth — re-read the file (or `git diff`) instead.
- **Own your typos and hallucinated APIs.** A mistyped command name, a wrong
  function signature, or an invented script path executed faithfully by the
  tool is still your bug; blaming the channel doubles the error and blocks
  the real diagnosis (which, in every checked case, was ordinary: an extra
  brace, a miscounted fixture, an assertion reading the wrong channel).
- **Before declaring an output "foreign", compare its fingerprint with what
  you wrote** — suite prefixes, assertion names, diff stats (`git status
  --short` + `git diff --stat` names exactly which files changed). The
  confabulation risk peaks exactly when tired reasoning meets a long tool
  transcript; the check costs one command.

## Do NOT

- Do not commit `.env`, secrets, `venv_nat/`, `outputs/`, or large datasets
  (see `.gitignore`).
- Do not upload local-only test scripts (`scripts/local/`).
- Do not commit model-generated code from runs without review.

## Where things are

- **Current entry point (integrated)**: `docs/整合_框架简述和细节决策记录.md`
  (current-state framework + per-topic decision record), `docs/整合_待办记录.md`
  (open-todo ledger), `docs/整合_已办留档.md` (done archive + item→batch closure map).
- Historical record docs (archived 2026-10 under `docs/archive/`, content unchanged
  apart from in-place erratum annotations): `1_DGMH部署记录.md`, `2_GAN_plan.md`,
  `3_GAN深入设计说明.md`, `4_v1实现和v2改动.md`, `5_v3改动.md`, `6_v5改动.md`,
  `7_遗留问题与待办.md`, `8_工具待办与已办.md`, plus the tool-line audit trail
  (`工具管理审查.md`, `工具管理复核报告.md`, `工具管理线复核报告_2.md`,
  `gan_tools_*.md`, `注释审查报告.md`). Line-number citations to "docs/N L…" in the
  integrated docs refer to these archived files.
- Active design docs outside that consolidation: `docs/9_多域评测设计.md`,
  `docs/10_成本反馈闭环设计.md`, `docs/11_消融实验设计.md` (ablation matrix +
  switch→consumer authority, incl. §3.1 new-sandbox execution-position map)
  (and `docs/cost_tem.md`); `docs/19_CM问题与解决.md` (CM audit ledger +
  §12 batch records — the authority for CM done/open status; the `outer=2`
  real-round acceptance is PASSED (§12.22); still open there:
  T3 process isolation deferred (F5 — audit-stream write authority +
  parent-side hash chain — has since landed in §12.28, see below);
  CM-08 trajectory seat reads CLOSED in §12.24 (segment index/query RPC,
  offset/fetch/tail/head/grep, per-request 120k cap); CM-06 CLOSED in
  §12.25 — usage face renamed ctx_budget→ctx_usage (budget = runtime cap,
  usage = meter) + tokens split input/output/reasoning (absent when
  unreported), ⑥ ctx_view stats ruled won't-fix); the CM permission-surface
  batch CLOSED in §12.27 — make_face_tool param boundary (spec params
  enforced, keyword-only, no internal-name leaks), load_policy runs the
  guarded-cm import gate, POLICY_FACES narrowed to read+shrink (D8 ruled
  direction (b) thorough: no pin/unpin/note on the policy face; protection
  = agent ctx_pin/presets, creation = ctx_note; policy-turn pinned delta
  caught by the reconcile's fourth question); F5 audit-stream write
  authority moved to the parent (§12.28 — seat trajectory rows arrive as
  protocol messages, task child forwards over the telemetry socket,
  role_broker no longer grants the trajectory dir, parent-side hash chain
  in gan/framework/traj_chain.py, offline verifier verify_stream); the
  §12.40 F1+F2 batch (2026-11-05 deep-audit follow-up) closed the
  pin-semantics hole and the saving caliber: ctx_pin on an elided block
  restores FULL (dedup the only exempt form; entry-level convergence, so
  `pinned_form` no longer misattributes an innocent module), and
  `saved` is the SIGNED TRANSITION width delta from the single
  `CMSession.view_text` source (primitives carry no `saved`; dedup /
  derived_host anchored forms + stale-reference re-points are included;
  C.1's small-block widening is recorded honestly instead of clamped).
  The F4/F5 description-face items (agent-facing registry descriptions /
  params_schema, the `_cm_latch_scan` docstring) and the doc/comment
  errata are closed by the TEXT-ONLY batch (§12.41 — zero behavior change);
  the §12.42 F3 batch closed the seam empty-history hole: the canonical
  rebuild is gated by `seam_applied` (never by the sent-view LENGTH), so a
  named assembly that legally returns `[]` no longer replaces the prior
  conversation; `n_viewed` is only the offset into the client's rebuilt
  history, and canonical stays AS-SENT (user turns keep the per-turn
  tool-use header; no dedup marker ever enters it). F6 (cost aggregation
  caliber) is closed by §12.43: `cm_*_failures` counts STRIKE events only,
  `cm_*_disabled` is a BOOL state (disabled/latched/cm_view stats merged),
  `cm_*_overruns` is the ADVISORY counter (never a failure),
  `cm_*_violations` is its own family, and both transports share ONE
  mapping helper (`_cm_node`). F7 is closed by §12.44: the evaluator's
  receipt `budget` is now a NAMED projection (explicit allowlist +
  reduced cm node with `cm_degraded`, never the planner's module report /
  `last_error` / `where`), both roles get the task child's CM degradation
  once each (plan receipt `budget.task_cm_degraded` / evaluator
  `run_summary.task_cm_degraded`), the cost record's `cm` whitelist
  carries the violation/overrun families + `thread_leaks_live` +
  `substituted`, and `substituted` is the NON-FULL form count in BOTH
  `summary()` and `cm_view.stats` (`violations` is documented as the
  `ops_refused` alias). F5 (the fixed-root evaluation's plan seat ran without
  any CM/cost-key wiring) is closed by §12.45: the main plan seat's wiring was
  extracted into one helper used by BOTH seats, and the latch/report tables
  became `(role, seat, scope)`-keyed (closing the F4 instance blind spot) —
  evaluation still writes no `cost_sessions` row.
- Environment/deployment record: `docs/archive/1_DGMH部署记录.md` and `README.md`

## Base license

HyperAgents base code is under `LICENSE.md` (CC BY-NC-SA 4.0); keep attribution.
