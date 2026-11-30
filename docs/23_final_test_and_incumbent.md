# Final Test and Incumbent

## Decision

The sample-size work completed here is an offline sensitivity calculation,
not a measured optimum. Before a costly confirmation run, use evolution or
separate pilot episodes to estimate paired-difference variability and actual
calls/time, then freeze the test size. Do not tune that size by repeatedly
looking at final-test significance. The default below is provisional.

Use 20 fresh episodes per Balrog task family as the default confirmation
final-test size.
The current domain declares five task families, up to 128 steps per episode,
four model calls per step, and three parallel episode workers
(`gan/framework/domains.yaml`, `balrog_babyai`). The offline sensitivity script
is `scripts/local/analyze_final_test_size.py`.

This gives 100 matched episodes per system across all five families. For three
candidate systems there are three pairwise comparisons; with a conservative
Bonferroni planning alpha of 0.0167 and an assumed paired-difference SD of
0.35, the normal-approximation power is 97% for a 0.15 progression-point mean
difference. The paired-difference 95% CI half-width is about 0.069, and the family-level
half-width is about 0.153. These are conditional calculations, not
measurements: this workspace has no Balrog evolution reports from which to
estimate score variance. The script also projects at most 153,600 task calls
and about 71.1 elapsed hours for three candidates if every
episode reaches 128 steps and each step consumes the full 20-second timeout.
Actual cost should be lower, but must be measured from the final-test report.

Twenty episodes per family still do not support strong standalone claims about
each family. Report family-level estimates and intervals as descriptive. If
cost is more important than confirmatory power, 10 per family is a reasonable
screening test: at SD 0.35 and three comparisons its power is about 74% for a
0.15 progression-point difference, with a worst-case budget around 76,800 task
calls and 35.6 elapsed hours for three candidates.

## Selection and Isolation

An incumbent is one complete supernode: task code/design plus the planner and
evaluator code/design captured for that outer. Automatic selection is
deterministic over the final MOME elites: highest `fitness_p`, then highest
`fitness_e`, then lowest outer number. An explicit outer can be selected after
the evolution analysis. The selected record is copied to a final-test manifest
before any new episode runs.

The final episode run executes the selected task-agent code/design. Planner and
evaluator code/design remain pinned in the manifest as part of the complete
system identity; those roles are not called during gameplay episodes.
Thus this entry point tests the delivered task artifact produced by the
selected system. It does not measure the frozen planner/evaluator's ability to
improve a new task agent. That broader claim requires a separately specified,
equal-budget adaptation experiment with fresh training and test sets.

Evolution output and final-test output use separate directories. Final-test
episode IDs use a separate seed kind and are frozen before execution. Final-test
scores are written only to the final-test directory and never update the
evolution tree, archive, fitness, or parent-selection state. The operator runs
this command only after deciding from the evolution analysis that the change is
worth a final test.

## Scope of Evidence

Use the paired episode IDs for cross-system comparisons. Analyze the pooled
progression difference as the primary result; report per-family progression and
solve-rate intervals, with steps, aborted rate, and model calls as secondary
cost/behavior metrics. A failed/aborted episode remains visible in the report and is not
silently dropped from its denominator. The final-test set is a test set, never a
new tuning or parent-selection set.

The analysis unit is an episode conditional on the selected incumbent and the
five declared families. It does not estimate variation across independent
evolution runs, and 100 episodes are not 100 independent evolution runs.
Use the same selection policy and budget for every arm; retain all independent
evolution repetitions, including unsuccessful ones, in the evolution report.
Testing only promising runs makes the final conclusion conditional on that
screening decision; it cannot establish an unconditional algorithm success rate.

## Implementation and Verification

### Challenge difficulty matching

New BabyAI challenges use `challenge_space.max_step_gap: 2` in `domains.yaml`
(overridable per family). In addition to the existing band, solvability,
family, distractor-count and layout checks, the spread of Bot rollout steps
across source/train/eval must be at most two. Among at most 32 candidate seeds,
choose the pair with minimum maximum source distance, then minimum total
source distance, then minimum triplet spread; generator order breaks ties.
Two exact source matches stop the search early. Without a source, the policy
matches train/eval to each other. Failure refuses the challenge rather than
relaxing the cap. The value two is a provisional matching policy, not an
empirically calibrated equivalence threshold for LLM difficulty.

`instances.difficulty_match` records the policy version, configured cap, step
counts, signed source differences and triplet spread. Unselected eligible
candidates are explicitly labelled `difficulty_match_not_selected` in the
rejection audit, preserving `attempts == len(rejected) + 2`. Attempts count
candidate probes, excluding the source probe as before. The ledger preserves
this metadata. Existing materialized challenges remain immutable and retain
their original difficulty policy; old outcomes are not relabelled as matched.

This adds bounded environment/Bot probing, not LLM episodes. It changes the
challenge distribution toward source-matched difficulty; it does not change
`progression_tol`, cval reward wiring, or the final-test generator. Bot steps
remain a proxy: equal counts do not establish equal cognitive difficulty.
Guard: `scripts/local/test_challenge_difficulty_match.py` uses controlled Bot
costs to check ranking, refusal, exclusions, source-free calls and config wiring.

### Cval self-improvement feedback

`challenge.val_feedback: true` passes current-outer cval aggregates to both
planner and evaluator self-improvement sessions. Set it to false for the
feedback-off ablation. The effective setting is recorded in driver events.
`GanLoop._attach_challenge_val_feedback` uses the frozen
`gan/framework/challenge_feedback.py` projection: counts by family/defect,
train verification, eval defect presence/absence/unknown, aborts, and observed
mean progression with its denominator. Episode IDs, seeds, challenge IDs,
trajectories and free-text reasons are excluded. Each role has a dedicated
prompt section, outside the planner's truncated generic outcomes block.

This uses existing cval runs and adds no evaluation episodes. It changes no
fitness or reward gates. The cval cache resets before every round, including
skipped rounds, so prior-outer results cannot become current feedback.
Candidate-only observations are explicitly labelled as such; defect absence
does not establish parent-child improvement or successful task completion.
Once supplied as feedback, cval is development evidence, while final test
remains independent. Guard: `scripts/local/test_challenge_val_feedback.py`.

| Step | Implementation evidence | State |
|---|---|---|
| Size/cost sensitivity before final execution | `scripts/local/analyze_final_test_size.py` | Offline calculation complete; empirical pilot pending |
| Capture complete incumbent | `gan/framework/loop.py:_record_supernode`, `gan/framework/incumbent.py:select_supernode` | All role designs/commits pinned; missing task/code match is rejected |
| Freeze fresh test IDs after evolution review | `scripts/final_test.py:prepare`, `incumbent.make_episode_plan` | Separate manifest; checks historical episode overlap |
| Execute frozen artifact independently | `gan/driver.py:_materialize_incumbent_roots`, `run_gan_driver` final branch | Separate checkout/output; sandbox runtime still needs Linux verification |
| Preserve fixed episode plan | `task_execution.final_episode_launch`, `task_broker._SCOPE_RE` | Final scope refuses fallback to evolution IDs |
| Report uncertainty, pairing and costs | `scripts/analyze_final_test.py` | Family/episode reports, Wilson/bootstrap intervals, Holm correction; rejects incomplete pairing |

Existing challenge-train scheduling is in `task_broker.py` (the
`challenge_episodes` branch appends train IDs to anchors); this patch does not
replace that route. Nor does it change evolution anchor budgets, the
progression fitness definition, challenge multiplicity, or aborted-generation
thresholds. Evolution selection bias and infrastructure failures must still be
reported in the evolution analysis; independent final testing does not erase
those historical problems.

Local guards: `test_final_test_protocol.py`, `test_final_test_analysis.py`,
`test_final_test_checkout.py`, `test_eval_reporting.py`, and
`verify_fixed_eval_episodes.py` under `scripts/local/`. The AGENTS.md-mandated
`scripts/local/run_tool_regression.py` is absent from this checkout, so its
seven-suite regression cannot be reported as passed.

Prepare the manifest only after reviewing the evolution analysis:

```bash
python scripts/final_test.py prepare \
  --evolution-run /path/to/evolution_run \
  --output-dir /path/to/final_test_run
```

Review `final_test_manifest.json`, then run it through the normal sandboxed
driver:

```bash
sudo env \
  GAN_TASK_SANDBOX_USER=rsi_gan_task \
  GAN_PLANNER_SANDBOX_USER=rsi_gan_planner \
  GAN_EVALUATOR_SANDBOX_USER=rsi_gan_evaluator \
  venv_nat/bin/python scripts/final_test.py run \
  --manifest /path/to/final_test_run/final_test_manifest.json
```

To compare two evolution runs, prepare one final-test directory per candidate
with the same explicit `--seed`. Their frozen episode ID lists will then match;
each run still has its own output directory and cannot write into either
evolution archive. For A0/A1/A2, repeat `prepare` for each run with the same
seed, then summarize all three:

```bash
python scripts/analyze_final_test.py \
  --run A0=/path/to/final_A0 \
  --run A1=/path/to/final_A1 \
  --run A2=/path/to/final_A2 \
  --output /path/to/final_comparison.md
```

The comparison refuses different episode IDs or incomplete runs. It reports
pooled and per-family progression intervals, solve-rate Wilson intervals,
aborts, step-cap rates, steps, calls, paired sign-flip tests, and Holm-adjusted
p-values across candidate pairs.
