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
  `issue_keys.py`, `issue_ledger.py`, `issue_checks.py` (closed-key continuity and
  per-issue mechanical verdicts; details in `docs/20_运行时边界、评估准入与Issue治理.md` §6),
  `loop.py`, `tree/`, `reward/`, `cm/` — frozen context-management core. The seam may rewrite only the sent view; agent-owned assembly/policy modules are untrusted, bounded, audited, and fail-open. Detailed contracts and current status: `docs/19_CM问题与解决.md`.)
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

Tests / verification scripts are **machine-local** under `scripts/local/`
(gitignored): they exist only on the machines that authored them, so this file
never cites them by name or quotes check counts. The standing rule: before and
after touching `gan/tools/`, `gan/registries/`,
`gan/framework/{access,task_execution,receipt,loop,scores,checkpoint,ledger}.py`,
`gan/design/store.py` or the design operators, run the tool-management
regression suites (deep gate / batch-6 unification / batch-8 isolation /
c-dispatch / dynamic-keys / ledger-gate / session-universe, one subprocess
each) **if your checkout has their runner** — if it does not, treat the change
as unverified and say so explicitly.

## Offline analysis tools (analysis/)

Two offline analyzers read finished GAN run dirs (`scores.jsonl`, `runs/<genid>/`,
`logs/events.jsonl`, `ckpt/`) — **offline only** (no network, no LLM calls),
run with `venv_nat/bin/python`, artifacts into `<run_dir>/score_analysis/`:
`analysis/gan_scores_extract.py` (per-run score extraction + analysis, incl.
the balrog episode branch) and `analysis/gan_lineage_graph.py` (genealogy
graphs + offline lineage audit). **Their contracts — the `score_mode` dispatch,
the offline==online crosschecks, the episode branch and the lineage audit — are
documented in `docs/22_离线分析工具.md` (a migration record, NOT a new
implementation); do not duplicate them here.** The DGM-H-era `analysis/*.py`
base scripts consume `archive.jsonl` and do NOT fit GAN run dirs directly; the
sanctioned bridge reuses their computation/rendering cores with a GAN-native
data layer.

## Conventions

### Design depth: shallow vs deep

- **Shallow design** = each agent's single config JSON in `gan/design/` (one `tools` slot per role; legacy aliases: `skills`, `eval_points`). Shallow operators may set **existing** keys, **declared dynamic keys**, or select/deselect **registered** tools.
- **Dynamic keys** are declared via `add_config_key` in `gan/design/schema_ext/<role>.json`, with the consumer registered in the SAME patch — declaration and consumer roll back together; undeclared/consumerless keys are stripped by the key-heal at persist. There is no `mint_operator`.
- **Depth classification** is by what a change touches:
  - *shallow* — edits the design config list only;
  - *deep delete* — removes the registry entry + source file via `unregister_component`;
  - *deep add/modify* — new tool or logic; must touch source via the gated `gan/tools/deep/request_source_access`.
- After a `modify` grant, planner/evaluator edit their granted copies with `edit_source`, confined to the instance workspace `src/`. Roles are never given raw `bash` (it cannot be confined). A repeated `request_source_access` on an already-granted path does NOT re-copy from `code_root` — in-scope edits survive; pass `refresh=true` to discard them and re-sync.
- **Shallow first, then ESCALATE (2026-11-11, `gan/design/seeds/planner.md` rule 4).**
  Escalate to depth 2 in the SAME round — instead of re-editing the prompt — when
  the evaluator says the prompt/config rule is ineffective or was never followed,
  when the same `issue_key` is `judged_unfixed` two rounds in a row, or when
  `report_summary.behavior` shows the config edits changed nothing. It is
  explicitly an ESCALATION rule, not "always patch source": with no such evidence
  the shallow path stays first, otherwise the shallow-evolution axis (`B3`
  shallow_prompt_only / `B1` deny_deep) stops being meaningful. (Origin measured
  on the first evolution round: `docs/20_L1行为事实与死局判据改造.md` §2.4.)
- **Deep-write recovery (7 layers, so a deep modification can actually land; the
  incident chain — EOL / ACL mask / carry, measured 2026-11-01/02 — is recorded
  in `docs/20_运行时边界、评估准入与Issue治理.md` §11):**
  1. *copy* — `AccessBroker._safe_copy` writes a temp sibling + `os.replace` and only tries `copystat` best-effort, so a refresh can never fail with `Operation not permitted` just because the workspace copy belongs to another uid (the old `shutil.copy2` did).
  2. *backup* — every overwrite (`refresh=true`, session reset (parent-owned: `begin_session`+`end_session` of EVERY role call, so a new call's child never sees the previous copy), `clear_workspace` at an outer boundary) copies the actually-EDITED files to `workspaces/_backup/<role>/<instance>__<seat>/<seq>/` **outside** the purged tree, logs `workspace_backup{files,count,reason}`, and names the discarded files in the tool's answer. Nothing a session wrote is deleted silently any more.
  3. *merge* — each grant snapshots the baseline it copied FROM into `workspace/.gan_base/<rel>`. When the baseline has moved by commit time, `build_patch_from_workspace` runs `git merge-file -p <workspace> <grant-time base> <current repo>`: clean → the merged text becomes the b-side (the edit lands on top of the moved baseline); an unedited stale copy emits **no** diff (it used to emit a silent REVERT); a true same-line conflict REFUSES the patch and is reported (`patch_baseline_drift` event + `broker.last_patch_report`), and the session receives the refusal as a retryable reason ("refresh=true and redo") on BOTH seats instead of a silent empty patch.
  4. *visibility* — one unified diff per file means a registry JSON written by both `update_component` and `edit_source` lands only ONE write. `gan/patch.py:multi_writer_paths` derives that from the existing op records (no new IPC surface) and both receipts gain `multi_writer{path: [tools]}` + a `same_field_overwrite` event, so a lossy session is auditable.
  5. *EOL* — `_read_lines` reads in TEXT mode (universal newlines), so every diff line ends with LF, while the tree's own line endings are whatever the checkout made them — never assume CRLF or LF (they change with platform, `core.autocrlf` and editors), and `git apply` compares context BYTE-WISE, so a mismatched hunk is refused with "patch does not apply". `_file_eol` reads the terminator back from the BYTES and `_align_eol` re-terminates both diff sides with it (deletion hunks included), so the patch is byte-faithful to the target file without normalising the tree.
  6. *ACL mask* — the workspace root carries a DEFAULT ACL for the role, but a default ACL is MASKED by the creating process's umask, and the driver's private umask is 0o077: `copyfile`'s 0666 then lands as 0600, the inherited `u:<role>:rwx` entry becomes `#effective:---`, and the role cannot even READ its own granted copy (2026-11-02 `verify_deep_v3`: the `PermissionError` killed BOTH planner self-improve seats before the patch was ever built — `docs/20_运行时边界、评估准入与Issue治理.md` §11.2). `_safe_copy` re-asserts `0o660` AFTER `copystat` (chmod rewrites the ACL mask, never the ownership), so the inherited role entry stays effective.
  7. *DIRECTORY modes + parent-owned purge* — layer 6 fixed FILE modes; DIRECTORIES were still created by `os.makedirs` under the same umask `0o077` → 0700 owned by the driver uid, and a 0700 dir made the worker's clean-up walk raise inside its `finally`, REPLACING the already-computed result (2 of 9 generations voided, measured 2026-11-22, docs/21 §20). Two standing fixes: `AccessBroker.ensure_traversable(root, mode=0o770)` runs at the end of `grant()` **before** `_unreadable_grants` (count `dirs_traversable`; 0o770 not 0o750 because the inherited role ACL entry is masked by the GROUP bits), and workspace cleanup is PARENT-OWNED: the child NEVER purges its seat workspace (a no-backup purge there runs before `end_session`'s backup and would silently destroy unlanded deep edits; the c5117eb regression — a reinstated child purge that lost its `import stat` — is recorded as the erratum in `docs/20_运行时边界、评估准入与Issue治理.md` §1.1); `_reset_session` / `clear_workspace` back up edited files first (`workspace_backup`), purge fail-soft, and QUARANTINE what they cannot delete (`workspace_cleanup_failed` + rename to `workspaces/_quarantine/`), never leaving grants/scopes dangling. **Rule: a clean-up path must never be able to fail a round** — delete less, report more.
- The task agent has **no always-on tools**; its capabilities are all opt-in tools.

### Ablation switches (`docs/11_消融实验设计.md` is the authority)

- Keys live in `gan/framework/loop.yaml`: the `ablation.*` block (A/B/C/D groups) plus `source_access.deny_deep` (B1). CLI: `--ablation KEY=VALUE` (repeatable; `deny_deep` is aliased to `source_access.deny_deep`); a key the block does not declare is REFUSED at the CLI. The driver forwards the merged section to `gan.outer_worker` as an explicit `--cfg-overrides` JSON argv arg (never env). The E group (eval-point add/remove) was retired with the eval-point channel on 2026-11-26 — see the endnote in `docs/11_消融实验设计.md` and `docs/20_运行时边界、评估准入与Issue治理.md` §6.25.
- Enforcement is **split across the process boundary** under the fix3 sandbox (see "Sandboxing & activation"): A1–A6 / C1–C4 / D are projections computed in `loop.py` before the role call and cross as plain args; B1 / B2 / B3(deep) are enforced by the root-side `AccessBroker` the child reaches via RPC; B3(shallow) / B4 are enforced by the design tools' `shallow_op_error()` **inside the child**, reading the flags mirrored onto `_RemoteBroker`. Per-switch classification and the mirroring contract: `docs/11_消融实验设计.md` §3.1. Moving a check from one side to the other without a cross-process test silently voids that arm.

### Design healing (self-improve exit)

> Line record: phase 1 (batch 13 / B26-1, 2026-09-28) → `docs/archive/8_工具待办与已办.md` L27; phase 2 (batch 35 / B26-2, 2026-10-16) → `docs/整合_已办留档.md` 第 35 批; phase 3 (2026-11-13: exit four-states + `budget.kinds`) → `docs/13_实现计划_outer_supernode.md` §7 — **its values supersede the phase-2 record**.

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
  self-upgrade at the next parent switch (the 2026-11-02 `verify_deep_v4`
  incident — planner's `f5ad5a5` vanished in outer 2 → `no_code_patch`; only
  `checkpoint.code.commit` carried it and only the RESUME path read that;
  record: `docs/20_运行时边界、评估准入与Issue治理.md` §11.3).
- **The lift is conditional, and the condition is what makes it safe**: a
  candidate tip is accepted only when it is a descendant of the parent AND every
  commit in `parent..tip` is a role commit (`_role_commits` or the
  `self-improve <role>` subject). Using the raw outer-entry HEAD would be wrong:
  LCB routinely selects an EARLIER node, and the entry HEAD then also carries
  the later task generations — a base that lineage says belongs to someone else.
  Unqualified ranges leave the base untouched, so this can only ADD role
  commits, never move backwards or mix sibling lines. Audited as
  `code_base_with_roles{parent_commit,base,role_commits}`.
- Node `meta["code_commit"]` still records the TASK commit only, so the lineage
  graph and ref reconciliation are unchanged by the carry.

### Knowledge base (pull-based)
- `gan/components/<role>/knowledge/*.md` are **data** — not registry entries, no `name=stem` contract, never executed.
- The planner authors task-side notes via the deep patch channel; the whole committed base is materialized into the task sandbox each generation (`.gan_runtime/knowledge` + `GAN_TASK_KNOWLEDGE_DIR`; per-note/total caps, skips reported).
- The task agent reads on demand via the opt-in `knowledge` tool. Planner/evaluator read their own (and task-side) notes through the normal access channel (`request_source_access(view)` + `list_dir`/`read_file`) — never an un-audited side door.

### Issue continuity across rounds and outers

- `issue_id` is a per-round handle qualified by generation; `issue_key` is the closed cross-round identity. Carry history, never an old prescription.
- Preserve the ledger contract: only open, actionable keys are carried; carry-over is id-free and prescription-free, and framework-owned issues are not routed to the planner. `issue_id` normalization, issue board, state reducer, audit trail, key scopes/checkers, and configuration are documented in `docs/20_运行时边界、评估准入与Issue治理.md` §6.
- **Ordering invariant:** at each outer boundary update the issue ledger before recording the supernode; the latter reads `verdict_stability` from that update. See the same document §6.18.
- **`verdict_stability` = per-issue mechanical truth.** `hits / verified`, where each judged issue's truth comes from `gan/framework/issue_checks.py` — three states (`PRESENT`/`ABSENT`/`UNKNOWN`) computed from node facts the framework already records, paired as "present in the parent → absent in the child". Bound by `issue_key`, never by a predicate the evaluator writes. `UNKNOWN` on either side is excluded (never a miss); a defect already `ABSENT` in the parent is `unsupported` and excluded too; `verified == 0` → `None`, neutral in `F_e`. The old definition — one outer's whole verdict vector against the single shared bit "did the mean score rise?" — is GONE: it scored an honest evaluator 0.0 on A1; old supernodes keep an unrecomputable old value, told apart offline by `evaluator_stats.verdict_stability_basis` (`"issue_key_checks"` = new). Diagnostics only, not consumed by fitness: `verdict_verified` / `verdict_hits` / `verdict_unsupported`.
- **Checker inventory & thresholds are governed elsewhere — this file must not duplicate them.** Which keys have mechanical checkers, which are retired or re-homed, and the calibrated `issues.check.*` values (declared in `gan/framework/loop.yaml`) are documented in `docs/20_运行时边界、评估准入与Issue治理.md` §6.13–§6.30 and `docs/21_balrog出题式挑战_设计与实施计划.md` §17 (checkers) + §21 (P1-B projection and `process.step-exhaustion`); per-key rationale lives in `gan/framework/issue_checks.py` header comments (including the 2026-11-26 rehoming of the archive-integrity checker onto the planner-owned `process.missing-record`, threshold `min_rows_per_step=1.0`, and the 2026-11-27 pair `delivery.patch-unusable` — the gate's refused diffs with the prose population subtracted — plus the truth-relative half of `policy.*-bias`, `bias_margin`). Removed keys (`dead_end_repeat_share`, `cost_ratio`, `acc_tol`) are no longer read: drop them from override files.
- **Corpus evidence rule.** The run dirs on disk predate the current vocabulary and checkers, so their issue/ledger statistics are DESCRIPTIVE only ("what those runs did") and never evidence that the current code is wrong. A framework defect must be shown by code reading, a synthetic fixture, or a fresh run; calibration and motivation are the only licensed uses of old data (`docs/20` §6.28).
- **Blind-leak audit (2026-11-24, challenge line; docs/21 §23).** The evaluator's own transcript from run `a0_o3i3n2` shows the blind phase could read `episodes_solved` / `mean_progression` (P1-9 fields that `_report_view_for_evaluator`'s exact-key filter missed): the model wrote "10 played, 8 solved → 80% success rate" into its own reasoning. `_report_view_for_evaluator` is now a TWO-LAYER filter over the three-layer vocabulary in `gan/framework/trajectory.py` (`_SENSITIVE` substrings for `redact`, `_SENSITIVE_KEYS` exact top-level keys, `_SENSITIVE_NESTED` for the outcome-bearing `behavior` sub-keys). The projection is prompt-only — checkers still read the FULL `node.meta["report_summary"]`. Because of the leak, every ARCHIVED blind-vs-actual comparison (including any calibration-style reading) is CONTAMINATED and must be re-derived on post-fix data; how a comparability gate attaches to the framework-measured `calibration_error` path is the pending 3b decision (the per-issue `calibration.*` checkers stay retired per the ruling above — do not resurrect them from the merged remote narrative, whose checker inventory reflects the challenge line, not this tree).

### Instances & scheduling

- *instance* = role + workspace + trajectory. The task agent refreshes every **inner** generation (per `genid`); planner/evaluator every **outer** generation (`loop.py:_refresh_roles`, `*_factory` args from `build.py`).
- Each instance gets `toolsets/<role>/<inst>/` and `trajectory/outer_<O>/...jsonl`; tooling is re-assembled with `clear=True`, so deselected components actually disappear.
- The source workspace is keyed by role instance (per outer): `workspaces/<role>/outer_<O>/src`, shared by that outer's plan/evaluate/self-improve passes, and cleared at each outer start.
- Single-chain: no accept/reject and no parent selection for planner/evaluator. Each outer saves a checkpoint; the next outer starts from the previous checkpoint's design. `outer_improved` is logged, not enforced.
- The two role self-improve sessions inside one outer run in **parallel threads**; their write surfaces are seat-disjoint by `frozen.SEAT_WRITE`. Only the fast patch apply+commit serializes on `code_repo._TREE_LOCK`, staging exactly the patch's own files (attribution-clean).
- Credentials travel as an explicit `api_key` argument and the toolset load-report sink as an explicit parameter — never process-global `os.environ` swaps; `AccessBroker.last_result` is thread-local.

### Episode sampling (episode-based domains: balrog)

- A balrog "question" is an **episode** identified by `<task>#<seed>`;
  `utils/episode_seed.py` is the ONE definition (stdlib-only — `utils/` is
  copied into every sandboxed harness run). Three sampling layers — **anchor**
  (frozen per run in `ckpt/sample_seed.json.anchor_ids`; what the LCB parent
  selector reads), **rotate** (per genid, `derive_sample_seed`), **eval**
  (frozen, `EVAL_KIND`). Seeds/ids never reach an agent face: the transcript
  qid stays `env__task__epNN`, `report_summary` carries no episode ids.
- **The balrog harness contracts & mechanisms are documented in
  `docs/21_balrog出题式挑战_设计与实施计划.md` §22 — do not duplicate them
  here**: the sampling base, plan transport and `episode_plan.json`; the
  runnable-domain gate (P1-8, `task_execution.domain_runnable_error`); the
  declared report scale (P1-7, `families.balrog.score_divisor`); the action
  output contract and its derived objective facts (P1-9); the plan-denominator
  report (P2-14/15); `fixed_eval_plan_mismatch` and the
  `--anchor_ids`/`--sample_seed` independence (fixed-root design:
  `docs/14_outer选择算法.md` §5.5); episode-level failure isolation
  (`_record_aborted`); the parallel-episode declared budget (P2-16,
  `harness_episode_workers` → `--episode_workers`); the gym-lineage contract
  (P2-17); executed-action semantics; the aborted-round guard (P2-16b,
  `max_aborted_ratio`); the cross-step memory window (`history_messages`).
- **Per-episode cost ATTRIBUTION (P2-18; transports detailed in
  `docs/16_LLM调用记录设计.md` and `docs/19_CM问题与解决.md` §12.28).**
  `agent/llm_withtools.py` writes its per-call rows to a sidecar SIBLING of the
  transcript; since the F5 telemetry rewrite the rows STREAM to the trusted
  harness tagged `stream: "llm_calls"` and are written hash-chained there — the
  child holds no write path to its own accounting. `archive_episode_trajectory`
  mirrors the sidecar into `agent_evals/` and
  `trajectory._collect_llm_calls_sidecar` folds it into the archived sidecar with
  `qid=<env>__<task>__epNN`; the report adds `episodes[].llm_calls`,
  `episodes_sidecar_missing[]`, `llm_calls_total`. **Attribution only**: the
  child counts its own calls, the root-side proxy meters usage — money/tokens
  stay the proxy audit's numbers and the two are never summed.
- **Every STEP of an episode reaches the archive (2026-11-08; transport reworked
  in `docs/19_CM问题与解决.md` §12.28).** The task agent truncates its transcript
  at construction (`agent/base_agent.py`: `trajectory_log.reset`), so a
  multi-step episode kept only its LAST step. The parent (trusted side) decides:
  `_telemetry_reset_allowed(msg, trajectory_reset)` DROPS a transcript reset from
  a child that is ONE STEP of an episode while always honouring an `llm_calls`
  reset (that sidecar IS per step child) — a child that changed its own logging
  behaviour cannot re-truncate the archive.
- **The CM seam sidecar of a balrog round (2026-11-10; details
  `docs/19_CM问题与解决.md`).** `task_runner` ingests exactly ONE path per round
  (`paths.task_cm_events_path`); the per-step balrog path gets it via
  `_SandboxedBalrogAgentFactory.set_cm_events_target()` (called once by
  `harness_balrog` after `output_dir` is final; the in-process `AgentFactory`
  has no setter). Appends are serialized on `harness._CM_SIDECAR_LOCK` — an
  interleaved partial line would be skipped as torn by the ingest. Acceptance:
  the next balrog round shows `cm_events_ingested events=N`. NOTE: a generation
  runs from the STAGED copy (`work/<genid>/repo`, snapshotted at generation
  start), so the proof must come from a run STARTED after the edit.
- **Behaviour facts in the report (L1, 2026-11-11; design, calibration and
  acceptance in `docs/20_L1行为事实与死局判据改造.md`).** The loop's improvement
  verdict reads the SOLVED RATE only (quantum 0.1 on a 10-episode generation),
  so process measurements ride `report.json`: per episode `distinct_obs_states`
  / `obs_repeat_steps` and the derived `zero_displacement`
  (`distinct_obs_states <= 2`); `behavior` aggregates over TRACED episodes only
  (an aborted episode has no trace — absence, not zero) and
  `compute_report_summary` forwards it; it carries no ground truth, so it is
  blind-phase safe. **`zero_displacement` is deliberately the gameable-resistant
  one**: inaction cannot lower it (sitting still IS two states) — use it, never
  the go-forward share, if a behaviour term is ever added to the improvement
  gate.
- **Cycle facts + action classes (2026-11-17; design, calibration and stage-4
  acceptance in `docs/20_L1行为事实与死局判据改造.md` §§2, 8–10).**
  `obs_repeat_steps` measured INFORMATION change, not progress — the state key
  carries the facing, so its sign is INVERTED and it is no longer a verdict
  input. Evidence-only additions: per episode `revisit_steps` / `revisit_share`
  (a CYCLE detector over `(state, action)` pairs within the SAME episode) and
  `no_progress_action_counts`; both families are ABSENT (never 0) when the
  action trace is missing or length-mismatched. `behavior.action_class_shares`
  / `behavior.no_progress_class_counts` derive from the domain's declared
  `output_contract.action_classes`, which must be an exact PARTITION of
  `allowed_labels` (`task_execution.validate_action_classes`): babyai
  `turn/forward/interact`, babaisai `move/idle` — the split is deliberate (an
  always-zero `interact` share must not read as "never manipulates").
  `process.dead-end` keys on `zero_displacement_share` OR
  `episodes_degenerate_revisit_share >= 0.4`; healthy `deg` measured 0.20–0.30,
  so if a healthy arm ever reaches 0.40, raise the threshold instead of
  re-labelling that generation.
- **P1-B: the projection of facts that were already computed (2026-11-23; field
  contract in `docs/21_balrog出题式挑战_设计与实施计划.md` §21).** Each episode row
  carries `stop_reason` (`env_done` / `step_cap` / `loop_stop`, and `aborted`
  for an infrastructure drop), `env_done`, `step_cap`, `action_counts`,
  `no_progress_action_counts`; `behavior` gains `stop_reason_counts`,
  `outcome_decided_episodes`, `episodes_step_exhausted`, `step_exhausted_share`.
  `stop_reason` is what the LOOP did, `progression` is the OUTCOME — "ran out of
  budget" and "failed" are different defects and only the pair separates them;
  an aborted episode is NEVER `step_cap`, so an infra drop is never blamed on
  the agent.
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
- **Secure sandbox boundary (fix3-main-sync)**: the GAN loop runs ONLY through
  the sandboxed driver (`scripts/run_gan.py` / `gan.driver.run_gan_driver`,
  launched via `sudo` as a normal user with the three `*_SANDBOX_USER` env vars
  — see README "Environment deployment"; design history:
  `docs/archive/1_DGMH部署记录.md` §10); the legacy `--in-process` option is
  hard-disabled and only ONE `--domains` value is accepted. Every worker is
  dropped to a dedicated UID (`setpriv --bounding-set=-all --no-new-privs`)
  inside a bubblewrap namespace (`--unshare-all --unshare-net --cap-drop ALL`)
  with a synthetic credential-free `/etc` from `gan/framework/sandbox_etc.py`,
  and role/seat-scoped write roots granted and reclaimed via POSIX ACL
  (root-side brokers reconcile stale ACLs after a crash). Provider credentials
  never leave the root-side `ParentLLMProxy`: children get scoped `sk-gan-`
  tokens delivered as sealed memfds (never argv/env); planner/evaluator run as
  separate seat processes hosted by `gan/framework/role_process.py` (the one
  sanctioned framework→roles import). Per-domain sandbox profiles in
  `domains.yaml` are fail-closed (missing/disabled profile or `gpu != none`
  refuses the run). Resource budgets (cgroup/CPU/mem/pid/disk, #7) remain
  deferred.
- **Cross-process contract (role seat ↔ broker, fix3)**: because a role session runs in a child and its tools call back over IPC, three things are NOT automatic — (a) `role_process._validated_result` validates each role method's return dict by **exact field set**, so a field added to `planner.plan()` / `base_role.self_improve()` / `EvalContext` must be mirrored there or *every* result is rejected (plan -> `planner_failed`/`inner_invalid` with a null score; self-improve -> `self_improve_error` degrading to `kept`, i.e. the role never evolves); (b) `_RemoteBroker` must mirror the broker's ablation flags (`deny_deep`/`deep_view_only`/`shallow_prompt_only`/`disable_shallow`, carried in `broker_info`) or the child's tool-layer checks see all-false and B3/B4 silently no-op; (c) an exception raised in the broker reaches the child only if `_RemoteBroker._rpc`'s name→type map knows it, else it degrades to a generic `RuntimeError` the catcher misses (this is how B1's `SourceAccessDisabled` broke).
- **Activation**: always-on → `gan/tools/`; opt-in → `gan/components/` (registered, selected by design config). Plumbing (`deep/`, `design/`, `work/common/`) is frozen; only `work/<role>/` and the task components/registry are evolvable.

### Model config

- **Model config**: single source is `gan/framework/models.yaml`, read only by
  `gan/framework/models.py` (`resolve`/`resolve_entry`/`resolve_section`/
  `describe`) — pure lookup, no env, no fallback, no precedence chain. Sections:
  `gan.{task,planner,evaluator}`, `dgmh.{meta,task}`, `domains.<role>` (non-task
  domain roles only). Entry = plain model string or mapping
  `{model, reasoning_effort}`; `resolve()` returns the model STRING;
  `resolve_entry()` validates at startup (unknown keys / unknown
  `reasoning_effort` fail before any run). `reasoning_effort` contract:
  `low|high|max` (defined as `agent.llm.REASONING_EFFORTS`), travels EXPLICITLY
  as function/CLI argument — never env (the cost-lever design and its
  harness-payload transport: `docs/10_成本反馈闭环设计.md`). **The task agent
  shares the driver's model** (explicit `domains.harness --model` arg). Effective
  config recorded at runtime (`events.jsonl: model_config` for GAN,
  `[model_config]` log line for DGM-H, `Node.meta["model"]` per generation).
  Do not read `models.yaml` anywhere else.
- **LLM retry budget & watchdog coupling**: `agent/llm.py` declares
  `LLM_RETRY_MAX_TIME_S = 900` (per-attempt client budget 600s; the retry
  budget went 300 → 900 on 2026-11-27 — the gateway HANGS 92-183s before a 502,
  so a 300s window admitted only two attempts and a five-minute brownout still
  killed the session); the seat-inactivity watchdog bound must name all three
  terms (900 retry + 600 attempt + 300 margin = 1800) — `loop.yaml`
  `role_inactivity_timeout_s` is 1800 and the build REFUSES a lower configured
  value; the mirror in `gan/build.py` (`_LLM_RETRY_BUDGET_S`) moves with the
  source and the two numbers must never be set apart. (Origin: the 2026-11-11
  brownout that killed a planner session mid-deep-patch, re-measured 2026-11-26
  on `challenge_verify_1126b` gen 2 —
  `docs/20_L1行为事实与死局判据改造.md` §2.4, docs/21 §23.)

### Write path, ledger, and audit

- **Front-loaded write policy**: `edit_source` is the only official source-edit
  entry and uses the centralized frozen authorization helper before mutation.
  Dispatch validates declared `edit_source` inputs before invoking tool code.
  Commit and load/preflight layers also apply a conservative AST policy
  rejecting raw writes, subprocesses, and dynamic execution in agent-owned
  Python (defense in depth, not a replacement for a real sandbox); framework
  plumbing is explicitly exempt, because it legitimately writes state.
- **Ledger write gate (B46)**: decision-grade artifacts (`scores/scores.jsonl`,
  design configs, checkpoints) are written only through guarded framework entry
  points that require the per-run `WriterToken` (`gan/framework/ledger.py`,
  minted once in `build_gan_loop` and threaded explicitly — never env, never
  module-global); agent-owned source importing a guarded writer module is
  refused at the registry and commit gate. The token is an identity, not a
  secret; hash-chain tamper DETECTION (step 2) remains deferred. Contract:
  `docs/20_运行时边界、评估准入与Issue治理.md` §6.

### Data flow and boundaries

- **Permissions = capability by existence (batch 4 axiom)**: reads are physical absence without a grant; writes are not applied without capability. Enforced by what the framework MOVES (`AccessContext` role+seat; REQUIRED no-default on `set_access_context` / `frozen.write_roots` / `frozen.is_allowed` / `AccessBroker.grant` / `AccessBroker.check_patch` / `code_repo.apply_*`; no `legacy` seat; `frozen.any_seat_allows` is the only deliberate union query — classification, never authorization; `AccessBroker` refuses repo-root / self-containing / oversized grants).
- **Split layout: derived view ≠ authority (docs/12, `docs/20_运行时边界、评估准入与Issue治理.md` §8)** — the DEFAULT for new runs (`--layout` / a run's manifest decide; an inferred mismatch is refused, an explicit one needs `--migrate-layout`). `code_root` is one tree in single layout but the DERIVED composed overlay (base+task+roles, no `.git`) in split: fine for a plain `open()`, NEVER for git-backed, write-locating or role-namespace work — those resolve the OWNER repo via `RepoRoots.repo_dir` (`AccessBroker.check_patch`, `_resync_workspace`, `role_broker._copy_runtime_projection`; `gan/design/schema_ext/<role>.json` is the one cross-layer file, taken from the roles repo). Wrong slot ⇒ `RepoIntegrityError` or a silent revert diff. outer-select restores + self-checks the (design, roles-commit) pair.
- **Reserved cost keys & context-management seam**: `gan/framework/cost_keys.py` is authoritative; `effective_all` is the only clamp, and task budgets travel in the harness payload, never env. CM rewrites only sent views (canonical history/raw trajectories stay intact); savings are derived, not billing. Assembly/policy and audit contracts: `docs/19_CM问题与解决.md`.
- **Planner→evaluator isolation**: every evaluator-facing channel is a named, default-deny projection; new fields stay invisible until their allowlist is deliberately extended. Planner issue responses require a structured stance; `accepted` is acknowledgement, not truth. Patch outcome (`applied`/`rejected`/`no_patch`) is distinct from task-solution delivery. Details: `docs/20_运行时边界、评估准入与Issue治理.md` §§6–7.
- Evaluator feedback is **text** (a digest), not a numeric reward; the evaluator must not fit the benchmark score (blind score first, then reveal).
- **The blind projection is a TWO-LAYER filter (2026-11-24), because one layer was not enough.** `_report_view_for_evaluator` filtered EXACT top-level keys against `trajectory._SENSITIVE`, so `episodes_solved` / `mean_progression` — both added to `compute_report_summary` by P1-9 — rode straight into the blind prompt: the evaluator's own transcript from run `a0_o3i3n2` shows the raw pair (`"episodes_solved": 8, "mean_progression": 80.0`) AND the model's own summary line "10 played, 8 solved → 80% success rate". A solved COUNT is the score numerator and a mean progression IS the score, so the blind phase had been reading the answer since 2026-11-08. The vocabulary now has three layers, one source (`gan/framework/trajectory.py`): `_SENSITIVE` (text substrings, also used by `redact`), `_SENSITIVE_KEYS` (exact top-level keys, + `episodes_solved` / `mean_progression`), and `_SENSITIVE_NESTED` (`behavior` → `step_exhausted_share` / `episodes_step_exhausted` / `stop_reason_counts` / `outcome_decided_episodes`, i.e. the P1-B fields, which are ~1 − solve rate on this domain). Process evidence SURVIVES untouched (coverage / sample counts / contract_ok / invalid rates / aborted ratio / `action_distribution` — predictions, not ground truth — and `behavior`'s geometry + action-class facts), and the checkers still read the FULL `node.meta["report_summary"]` (the projection is prompt-only). The reveal phase is unaffected: it carries ONE datum, `benchmark_score`, never the numerator/denominator. Guarded by a machine-local blind-projection suite covering four assertion groups: the synthetic summary projection, archived-report replay, the checker full-summary path (data-not-deleted), and the text channel.
- **Framework output contract (F4/C1)**: every domain declares the final-answer requirement either structurally (`domains.yaml` `output_contract`, e.g. label vocabulary) or by prediction source (polyglot: the workspace diff is the deliverable; imo_proof: the response IS the proof). `derive_response_contract` reduces that to ONE sentence with THREE consumers — an explicitly labeled "Output contract" section in the task child's instruction (assembled AFTER the role-authored design prompt; travels via `GAN_RESPONSE_CONTRACT`), the format-repair turn's requirement, and a framework-owned `output_contract` field in `get_config`'s keys view (stamped onto the design context by the loop, so the planner SEES the contract at the point of rewriting the task prompt). `GAN_RESPONSE_CONTRACT` must be listed in ALL THREE `_TASK_ENV_NAMES` whitelists it crosses (`gan/framework/task_execution.py` source + the `domains/harness.py` and `domains/task_worker.py` child hops) — an unmirrored key dies silently at that hop (observed live; a machine-local mirror guard pins all three hops). The injection is immutable by construction — the contract is not a `set_config` key and lives in no writable surface; a role rewriting a DIFFERENT contract inside its own prompt is NOT blocked (soft constraint: the author has seen the contract, and online scoring always follows the framework rule, so a competing contract is self-defeating).

## Real-round field lessons

Real driver-mode rounds exposed integration defects the offline smokes cannot
see. Each round's findings are recorded in ONE round record with their
functional line — not re-aggregated here:

- **v5.1 real-API round (2026-10-08)** — the relay 10s timeout vs >10s
  responses, the `driver_done` teardown death (rc=1 after every artifact),
  construction-time trajectory attempt-keying, deployment fail-fast, and
  `score: null` = task-quality outcome: `docs/10_成本反馈闭环设计.md` §16
  (their original record carrier was this file — migrated 2026-11-23).
- **first real balrog round (2026-11-04)** — slow-filesystem measurements
  (README "2) Python environment"), proxy token resolution, episode failure
  isolation, offline episode analysis: round note in
  `docs/21_balrog出题式挑战_设计与实施计划.md` §22 (contracts §22.1–§22.13).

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
- Never publish or commit the machine-local `scripts/local/` contents.
- Do not commit model-generated code from runs without review.

## Where things are

- **Integrated snapshot of the ARCHIVED era only (finalized 2026-10-15 — NOT
  the current state)**: `docs/整合_框架简述和细节决策记录.md` (framework summary +
  per-topic decision record **as of that date**), `docs/整合_待办记录.md` (open
  todos **of that era**), `docs/整合_已办留档.md` (done archive **of that batch**
  + item→batch closure map). They consolidate ONLY the 17 archived source docs
  below, explicitly EXCLUDE `docs/9`/`10`/`11`/`cost_tem`, and contain NOTHING
  from the later (November) lines — those live only in the active docs listed
  below.
- Historical record docs (archived 2026-10 under `docs/archive/`, content unchanged
  apart from in-place erratum annotations): `1_DGMH部署记录.md`, `2_GAN_plan.md`,
  `3_GAN深入设计说明.md`, `4_v1实现和v2改动.md`, `5_v3改动.md`, `6_v5改动.md`,
  `7_遗留问题与待办.md`, `8_工具待办与已办.md`, plus the tool-line audit trail
  (`工具管理审查.md`, `工具管理复核报告.md`, `工具管理线复核报告_2.md`,
  `gan_tools_*.md`, `注释审查报告.md`). Line-number citations to "docs/N L…" in the
  integrated docs refer to these archived files.
- Active design docs (current authority, outside that consolidation):
  `docs/9_多域评测设计.md`, `docs/10_成本反馈闭环设计.md`, `docs/11_消融实验设计.md`,
  `docs/12_拆分仓库方案.md`, `docs/13_实现计划_outer_supernode.md`,
  `docs/14_outer选择算法.md`, `docs/15_polyglot全域化_发现与验证记录.md`,
  `docs/16_LLM调用记录设计.md`, `docs/17_polyglot小规模实验轮修复.md`,
  `docs/18_bash工具超时.md`, `docs/cost_tem.md`, `docs/19_CM问题与解决.md`
  (CM audit, implementation details and status),
  `docs/20_L1行为事实与死局判据改造.md` (balrog behaviour facts / dead-end criteria),
  `docs/20_运行时边界、评估准入与Issue治理.md` (runtime boundaries, issue
  board/ledger, evaluation admission and split-layout decisions),
  `docs/21_balrog出题式挑战_设计与实施计划.md` (challenge channel: design, data
  contracts, checkers + the §22 balrog harness contract memo),
  `docs/22_离线分析工具.md` (offline analyzers; migration record, not a new
  implementation).
- **Two docs share the number 20 — cite the full filename, never bare "docs/20
  §X".** `20_L1行为事实与死局判据改造.md` §8 = the staged dead-end rollout;
  `20_运行时边界、评估准入与Issue治理.md` §6 = issue governance, §8 = split
  layout. Both files carry a disambiguation note in their headers.
- Environment/deployment record: `docs/archive/1_DGMH部署记录.md` and `README.md`

## Base license

HyperAgents base code is under `LICENSE.md` (CC BY-NC-SA 4.0); keep attribution.
