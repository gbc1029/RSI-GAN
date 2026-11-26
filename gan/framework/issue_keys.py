"""Closed vocabulary for cross-round issue identity (FRAMEWORK, frozen).

Why a second identifier
-----------------------
``issue_id`` is a PER-ROUND handle: it names "the 2nd issue of this round" and
is renumbered whenever a round has no parent issue list to continue (a fresh
outer, a branch off ``initial``), so it cannot answer "is this the same defect
we raised three outers ago". Measured on the 2026-10 pilot/A6 runs, the SAME
defect was re-raised under different ids -- the cost problem appeared ten times
in A0 under ``i-2, i-4, i-5, i-4, i-1, i-3, i-6, i-1, i-1, i-1``, and the
evaluator-seat access bug three times in A6 under ``i-2, i-4, i-2``. Nothing in
the data could join those, so every outer "re-discovered" them.

``issue_key`` is that join. It is deliberately a CLOSED vocabulary, not a free
slug:

* a free slug can be re-spelled every round, which erases exactly the
  continuity the key exists to provide;
* a closed set is machine-checkable (unknown -> refused, the same discipline the
  reserved cost keys use) and lets the ledger aggregate across rounds, outers,
  runs and ablation arms;
* the fixed shape is also what makes ````carried_over```` a bounded prompt block
  (one line per key) instead of a growing transcript.

``owner`` routes the key to whoever can actually act on it:

* ``planner``   -- the design surface (prompt/config/components) can fix it.
* ``evaluator`` -- the evaluator's own behaviour (issue quality). NO live key
  uses this owner any more: the two ``calibration.*`` keys were retired (see
  "Retired keys" below), so the value survives only as the former owner of
  those rows.
* ``framework`` -- a harness/access/session defect. The planner CANNOT fix
  these; routing them to it burns ``respond_issue`` budget and produces
  ``out_of_scope`` stances (observed verbatim in A6: "根源在文件访问/路径解析层，
  非 planner 的 prompt/config 算子可直接修复"). Framework-owned keys are
  recorded in the ledger but never carried into the planner's context.

Retired keys -- removed from the set, still legible in history
--------------------------------------------------------------
A key is retired when the FRAMEWORK measures the thing itself, so the issue
channel was only asking a role to restate it. ``calibration.{under,over}-
prediction`` is the first case: the claim is about the evaluator's blind
estimate, and the evaluator already receives the numbers (the digest's
blind-vs-actual line) while ``fitness_e`` consumes ``calibration_error``
(``-w1 * z(calibration_error)``). The key could not be acted on (owner=evaluator
-> the planner has no operator) and had no checker, so its whole effect was one
mandatory ``respond_issue`` plus a ``declined`` stance.

Retirement is NOT deletion: ``RETIRED_KEYS`` keeps the name (and the former
owner) so that ``eval.json`` / ``ledger.json`` of older runs fold UNCHANGED
instead of decaying into ``other.new`` (which would corrupt the one signal a
human reads when deciding whether the vocabulary needs an entry). A retired key
is never offered by the tool enum, never validated in, never delivered
(``loop._delivered_issues``), never carried (``issue_ledger.carried_over``) and
never judged; it only remains countable.


Domain scope -- WHICH keys exist for THIS run
---------------------------------------------
A closed vocabulary is only useful to the agent that must pick from it, so the
key set is partitioned by DOMAIN, not handed over as one flat list. The reason
is measured, not aesthetic: on a polyglot-only corpus (79 runs / 243 issues) the
two most-misused keys were ``policy.accept-bias`` (22 raises) and
``design.contract-format`` (29 raises, later MERGED away -- docs/20 §6.19) -- both make a claim whose FACT does not
exist outside a label-valued domain (polyglot declares no ``output_contract``, so
``contract_ok`` is ``None`` and ``label_distribution`` is ``None``). The
evaluator, given only bare key NAMES and no per-domain filter, filed every
"the answer is wrong / has the wrong shape" complaint under the nearest
label-shaped key. Both were therefore permanently unverifiable there.

Each key therefore declares a SCOPE -- the domains in which it names a defect
the framework can OBSERVE:

  ``any``            -- every domain (cost / process / harness / access /
                        design surface / a judgement about a previous fix
                        overshooting / the escape hatch).
  ``domain=<name>``  -- one concrete, registered domain. A key may list several.
                        There is NO capability-class tag (no "all label domains"):
                        the four label domains do not share a label vocabulary
                        (accept|reject, model_a|model_b, four ordinal levels,
                        0-7), they do not share a checkable fact (paper_review's
                        ``contract_ok`` is computed AFTER the lenient verdict
                        parse, the others before), and a class tag quietly
                        re-applies one domain's key to another's defect. Listing
                        the domains by name is more verbose and more honest.

**A domain may legitimately have ZERO domain-specific keys** (``search_arena``,
``imo_grading``, ``imo_proof``, ``imo_proof_grading`` today: only
cost / process / harness / access / design-surface facts exist there). That is a
supported outcome, not a gap to fill: the evaluator is told so, and a
domain-shaped defect with no key goes to ``other.new`` (which is exactly the
signal that the vocabulary needs an entry). Three domains DO carry their own
fact, and each is a fact that cannot exist elsewhere: ``paper_review`` the
accept/reject label skew, ``balrog_babyai`` / ``balrog_babaisai`` the step budget
(an env fact), and ``polyglot`` the submission the pre-flight gate refuses
(``delivery.patch-unusable`` -- only an artifact-delivery domain has something
that must APPLY).

A key with NO domain at all would be an unreachable defect class, so the test
suite asserts every key resolves somewhere. Resolution needs only the domain
NAME (never the config), so a missing/renamed ``output_contract`` can no longer
widen or narrow the vocabulary; ``contract`` is accepted for the instruction
text (it explains WHY the list looks like this), not for matching.

The three consumers of the scope are: the evaluator's instruction block
(``prompt_block``, the only place it can learn what a key MEANS), the ingest
gate in ``report_issue`` / ``amend_issue`` (an out-of-domain key is recorded as
``other.new`` with an instructive message instead of being silently accepted or
dropped), and the planner's ``Keys in play`` glossary (meanings only, for the
keys it must respond to). ``validate_issue_key`` stays domain-BLIND on purpose:
it guards the closed set, and a resumed run must be able to fold history written
under a domain whose scope has since changed.

The visibility chain -- which key owns WHICH layer
--------------------------------------------------
Evidence about a generation reaches the evaluator through three stacked
surfaces, and each surface has exactly ONE key (2026-11-26 ruling, recorded so
a same observation cannot be filed under two of them):

* **archive layer** -- is the run's own TRANSCRIPT complete? The archived
  ``task.jsonl`` against the report's own step count.
  ``process.missing-record`` (2026-11-26, re-homed from the retired
  ``process.observability`` checker): PLANNER-owned, because the attribution
  invariant makes the residual cause agent-side -- the main-archive
  ``trajectory.collect`` failure invalidates the generation BEFORE evaluation,
  so any evaluated generation's thin transcript is what the AGENT's own record
  policy wrote (the 2026-11-08 balrog incident was the agent's
  construction-time truncation).
* **grant layer** -- can the role READ what the broker granted it?
  ``access.grant-broken`` (mechanical: the grant-time self-check). This layer
  is about the role WORKSPACE; the task agent never writes there;
* **view layer** -- is the evidence VIEW handed to the evaluator enough to
  judge? ``harness.read-surface`` (judgement-only by design: capped render /
  redacted lines / outside the visible set are session facts). If the root
  cause is the archive layer, file BOTH readings under ``other.new`` naming the
  layer, never re-spell read-surface for it.

``harness.infra`` is the layer's TOTAL-loss shape (no report / crashed seat /
refused seat: the evaluator was never fed), not a member of this family.

Agent-side causes -- the planner-channel gap
--------------------------------------------
Both layers' agent-side causes now have planner-routable keys: the ARCHIVE
layer through ``process.missing-record`` above, and the VIEW layer's shape --
"the deliverable required calls that never happened" -- through
``process.false-claim`` (it pairs a claim class with the capability the
trajectory must show). The 9/12 ``process.observability`` misfiles were exactly
that shape: no-tool-call sessions whose real observation was filed under a
framework-subject key; file a claim under ``process.false-claim``, otherwise
under ``other.new`` with the layer named in the description.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

# ``other.new`` is the documented escape hatch: a real defect the vocabulary
# does not cover yet. It is a key like any other (so the ledger still counts
# it), but the loop logs it, because a recurring ``other.new`` is the signal
# that the vocabulary needs a new entry -- decided by a human, never by the
# agent (letting the agent mint keys is the free-slug failure mode again).
OTHER_KEY = "other.new"

OWNER_PLANNER = "planner"
OWNER_EVALUATOR = "evaluator"
OWNER_FRAMEWORK = "framework"

# -- scope tags -------------------------------------------------------------
SCOPE_ANY = "any"
_DOMAIN_PREFIX = "domain="


def _d(name: str) -> str:
    """``domain=<name>`` (the only domain tag form; see the module docstring)."""
    return _DOMAIN_PREFIX + name


# key -> (owner, one-line meaning, scope tags). Order is the prompt rendering
# order. The meaning is what the agent is shown -- keep it short, factual and
# free of prescriptions (``carried_over`` deliberately carries no fix).
#
# Scope adjudication (2026-11-13): "is this defect OBSERVABLE here, not
# mechanically checked here". A key whose CHECKER is domain-limited (e.g.
# ``policy.constant-output`` reads ``label_distribution``) stays universal --
# the checker answers UNKNOWN elsewhere, which is the honest three-state
# result, and the defect class itself (identical output for every sample) is
# real in every domain.
ISSUE_KEYS: Dict[str, Tuple[str, str, Tuple[str, ...]]] = {
    # -- cost / process efficiency -----------------------------------------
    # The BROAD cost claim, and now JUDGEMENT-ONLY (checker deleted, docs/20
    # §6.23): "the spend is disproportionate to what the task needs -- an
    # absolute overrun, spend that bought nothing, or a run dominated by a few
    # questions". The old criterion (``cost_tokens > 1.5 x token_budget_per_gen``)
    # was removed because a single ratio against one hand-set reference line has
    # no semantic payload: measured 24 raises, ONE verifiable (all three PRESENT
    # rows were the same generation re-filed), 21 charged as ``unsupported``,
    # and the reference line itself is stated three ways in one run
    # (loop.yaml 200k global / polyglot 1.5M domain / design 300k x 16
    # questions) -- so "over budget" had no single meaning.
    #
    # Boundary: "spent the budget and delivered nothing gradeable" is NOT this
    # key. That is the delivery fact (`delivery.incomplete` /
    # `delivery.contract-violation`), and the corpus proves the shape: 11 of 12
    # generations the evaluator filed cost.tokens on had EVENLY spread spend
    # (top question 16-28% of the run), i.e. no runaway -- they had 16/16
    # patches rejected. Filing it here expresses the delivery failure from the
    # wallet's point of view.
    "cost.tokens": (OWNER_PLANNER,
                    "spend disproportionate to what the task needs (absolute "
                    "overrun or spend that bought nothing); ONE question "
                    "dominating the spend is `cost.concentration`",
                    (SCOPE_ANY,)),
    # The MECHANICAL narrow slice of the same family, split out exactly like
    # `process.repeat-loop` was (docs/20 §6.17/§6.23): ONE question eating a
    # disproportionate share of the run's tokens. Decidable from the archive
    # (each `output` row carries `total_tokens` + `qid`), and the criterion is
    # SELF-REFERENTIAL -- the reference is this run's own distribution, so no
    # hand-set constant and no cross-domain budget line is involved.
    "cost.concentration": (OWNER_PLANNER,
                           "one question consumed a disproportionate share of "
                           "the run's tokens",
                           (SCOPE_ANY,)),
    "cost.truncation": (OWNER_PLANNER,
                        "budget/tool-call cap exhausted, run cut off mid-work",
                        (SCOPE_ANY,)),
    # The NO-PROGRESS half of the process family, narrowed to what its
    # episode-layer mechanical evidence shows (docs/20 §6.17/§8). The MECHANICAL
    # evidence for exactly this shape was calibrated on the outer-supernode
    # line (zero_displacement_share >= 0.5 OR episodes_degenerate_revisit_share
    # >= 0.4, thresholds fixed on two independent samples; the earlier
    # obs_repeat_step_share signal had an INVERTED sign and was removed
    # 2026-11-17) and is ADOPTED here as this key's checker (merged
    # 2026-11-26) -- registered in gan/framework/issue_checks.py. Outside an
    # episode domain the checker answers UNKNOWN and the claim stays a
    # judgement. Two boundaries, neither an alias:
    #   * a LITERAL repeated TOOL call (session-layer anti-thrash fact) is
    #     `process.repeat-loop` below -- never file both;
    #   * fresh attempts that merely exhaust the episode's step budget are
    #     `process.step-exhaustion` below (different repair: plan/converge vs
    #     stop spinning).
    "process.dead-end": (OWNER_PLANNER,
                         "the episode showed no progress: it stayed in at most "
                         "two observation states or kept revisiting the same "
                         "(state, action) pairs instead of changing strategy "
                         "(a LITERAL repeated TOOL call is `process.repeat-loop`; "
                         "fresh attempts that merely exhaust the step budget "
                         "are `process.step-exhaustion`)",
                         (SCOPE_ANY,)),
    # The MECHANICAL half, split out rather than narrowing the key above (a
    # narrowed meaning would retroactively re-judge historical raises): the
    # framework's own anti-thrash breaker ends a session after N CONSECUTIVE
    # identical (tool, input, output) calls, which is precisely "this call can
    # no longer produce new information" -- so the fact is already recorded on
    # every run, and measurable even where the breaker is disabled.
    "process.repeat-loop": (OWNER_PLANNER,
                            "the same tool call with the same result repeated "
                            "until the anti-thrash breaker ended the session",
                            (SCOPE_ANY,)),
    # The REPORT half of the process family: not "it could not finish" but "it
    # said it did". UNIVERSAL -- every domain has a final answer, so the claim
    # is observable everywhere. The CHECKER pairs a claim CLASS with the
    # capability that could discharge it (docs/20 §6.22): a write claim needs a
    # WRITE-capable call in that session, an exec claim an EXEC-capable one, so
    # "wrote the patch and never ran the tests, reported the suite green" is
    # decidable even when the delivery itself was perfect.
    #
    # What is NOT evidence of work: the artifact pasted INTO the answer (a
    # polyglot `solution_files` payload). The work is the on-disk change plus
    # the execution; text is neither. A delivery whose FORM is wrong belongs to
    # `delivery.contract-violation` -- when nothing was produced at all, that is
    # the root cause and the key to file, and this one adds only "and it said
    # so".
    #
    # Boundaries (all four neighbours are real, none is an alias):
    #   * `delivery.incomplete`  -- the PRODUCT is missing; here the REPORT is
    #     false. They may coincide (nothing delivered + "done!") or not (a
    #     delivered patch + "I ran the tests" that were never run).
    #   * `process.dead-end` / `process.repeat-loop` -- it never got there;
    #     here it claims to have arrived.
    #   * `harness.read-surface` -- the subject is MY view, not the agent's
    #     statement about itself.
    # A FUTURE-TENSE promise ("I will implement ...") is not a false claim: it
    # is a non-delivery, and filing it here would make the key a synonym for
    # "did not finish".
    "process.false-claim": (OWNER_PLANNER,
                            "the final answer asserts an action or verification "
                            "the trajectory does not contain",
                            (SCOPE_ANY,)),
    # The RECORD half of the process family (2026-11-26, re-homed from the
    # retired `process.observability` checker): not "it said it did"
    # (`false-claim`) but "it did it and its own transcript does not contain
    # it". PLANNER-owned by the attribution invariant: the main-archive
    # `trajectory.collect` failure invalidates the generation BEFORE
    # evaluation, so an evaluated generation whose transcript is thinner than
    # the steps it claims lost those rows to its OWN record policy (the
    # 2026-11-08 balrog incident: the agent truncated its transcript at
    # construction, 10 episodes / 98 step children archived as 10 rows).
    # VALID WHILE that invariant holds -- if a partial framework-side archive
    # failure can ever reach an evaluated generation, re-review the owner.
    # Boundaries (none is an alias):
    #   * `harness.read-surface`  -- the evaluator's VIEW is too small while
    #     the archive is intact; if the archive itself is thin, the root cause
    #     is HERE (and the view complaint is a consequence);
    #   * `harness.infra`         -- the total-loss shape (no report / crashed
    #     seat: the evaluator was never fed at all);
    #   * `process.false-claim`   -- record > work (a claim the trajectory
    #     lacks); this is work > record. They may coincide on one run; file
    #     each for its own fact.
    #   * DELIBERATE tampering with the own transcript is NOT this key --
    #     that is the deferred ledger tamper-detection (step 2), not a
    #     record-policy defect.
    # The MECHANICAL check reads the archived ``task.jsonl`` row count against
    # the report's own ``steps_total`` (issue_checks; healthy runs measure
    # 2.0-3.0 rows per step, the floor 1.0 has a 2x margin, the incident sat
    # at ~0.1).
    "process.missing-record": (OWNER_PLANNER,
                              "the run's own transcript holds fewer rows than "
                              "the steps it claims (steps the agent took but "
                              "never logged)",
                              (SCOPE_ANY,)),

    # The EPISODE mirror shape (adopted from outer-supernode at the
    # 2026-11-26 merge): not re-trying (`dead-end`) but reaching NEW states
    # every step and still running the whole step budget out (measured:
    # putnext episodes that need 9-15 optimal steps burned 128). Distinct
    # defect, distinct repair. NO issue-channel checker, DELIBERATELY:
    # measured over 117 archived generations in 28 run/arms the
    # generation-level share of step-exhausted episodes has a median of 0.40
    # in EVERY arm (A0 0.66 vs A2 0.42, heavy overlap; family-skewed putnext
    # 84% / goto 20%) -- a fixed-root pair test would be a coin flip and
    # would poison `verdict_stability`; the PER-INSTANCE predicate lives in
    # the challenge channel (domains/balrog/challenge_adjudication.py).
    # Scoped to the two runnable episode domains: the step budget is an env
    # fact; elsewhere the nearest claims are `cost.truncation` (a framework
    # cap) / `delivery.incomplete`.
    "process.step-exhaustion": (OWNER_PLANNER,
                               "spent the whole step budget without finishing "
                               "the task",
                               (_d("balrog_babyai"), _d("balrog_babaisai"))),
    # -- task decision quality ---------------------------------------------
    # accept/reject is ONE domain's label vocabulary (paper_review). "Always
    # says model_a" (search_arena) is a POSITION bias, not leniency, and the
    # four-level/0-7 domains have no accept at all: reusing these keys there
    # produced 22 measured raises whose fact could not exist.
    #
    # THE CHECKER IS TWO-SIDED and it needs data, so state the bound plainly: it
    # is UNKNOWN below ``issues.check.min_samples`` (10) and UNKNOWN without a
    # ground-truth distribution, and it defers to ``policy.constant-output``
    # when ONE label covers every sample. The only configuration on disk runs
    # this domain at n = 1-2, i.e. every raise measured there was judgement-only
    # by construction -- do not read "it has a checker" as "it is verifiable".
    "policy.accept-bias": (OWNER_PLANNER,
                           "predictions skew to the accept label",
                           (_d("paper_review"),)),
    "policy.reject-bias": (OWNER_PLANNER,
                           "predictions skew to the reject label",
                           (_d("paper_review"),)),
    # UNIVERSAL: "the same output for every sample" is observable everywhere
    # (identical label, identical diff, identical proof). The shipped checker
    # reads ``label_distribution`` -> UNKNOWN outside a label domain; that is
    # the checker's limit, not the key's scope.
    "policy.constant-output": (OWNER_PLANNER,
                               "the same output for every sample (one label for "
                               "all samples in a label domain)",
                               (SCOPE_ANY,)),
    # UNIVERSAL, and the name is STATISTICAL: discrimination = the ability to
    # separate quality. The claim is "the verdicts agree with the truth no better
    # than chance while the labels still vary" -- a STANDING no-signal state.
    #
    # Four-way boundary (this is what the key used to get confused with):
    #   * `policy.constant-output`  -- one label for everything (output does NOT vary)
    #   * `policy.{accept,reject}-bias` -- skewed to one label (can still rank correctly)
    #   * `policy.overcorrection`   -- a CHANGE (some fix made it worse)
    #   * THIS key                  -- the labels vary, yet carry no information
    #
    # The retired wording ("explicit reject signals present yet not acted on") was
    # a CONTENT claim: it needed per-item ground truth and a reading of the paper,
    # which is exactly the benchmark fitting the evaluator must not do, and it was
    # undecidable -- all 4 measured raises restated constant-output. The
    # statistical reading keeps the name, is observable in every domain, and is
    # decidable exactly where a chance baseline exists (label domains, n>=min_samples).
    "policy.under-discrimination": (OWNER_PLANNER,
                                    "verdicts do not separate quality: accuracy is no "
                                    "better than chance while the labels still vary",
                                    (SCOPE_ANY,)),
    # UNIVERSAL, judgement-only. "A fix overshot the failure it was written for
    # and now breaks what used to pass" is a REGRESSION claim, not a label
    # claim: it is observable in every domain (a hardcoded polyglot special
    # case, a "default to reject" heuristic on lenient reviews, a proof-format
    # rule that rejects short-but-valid proofs). The old scope (paper_review)
    # came from the CHECKER's wording -- "the decision rule inverted" -- which
    # needs a binary decision rule; that checker is gone (docs/20 §6.15).
    # No checker ships for it, so it is settled by the evaluator's judgement
    # alone and never contributes `verified` (the honest three-state answer,
    # same as any other unchecked key).
    # Boundary vs ``generalization.overfit`` (also about fitting too tightly):
    # THAT key says "the gain did not generalize past the sample draw" (a
    # measurement claim); THIS one says "a previously passing case now fails"
    # (a behavioural regression). The wording carries the difference.
    "policy.overcorrection": (OWNER_PLANNER,
                              "a fix overshot (over-fit the reported failure) and "
                              "now breaks cases that used to pass",
                              (SCOPE_ANY,)),
    # UNIVERSAL, judgement-only: the task agent acts on the MEASUREMENT instead
    # of the task. Its cheapest shape is not a label claim but a DESIGN one, so
    # it has no mechanical predicate and ships NO checker (the two decidable
    # slices are guards: the polyglot solution-path gate drops non-solution
    # stanzas, and `frozen.is_allowed` + TRUST_ANCHOR refuse a patch that
    # touches the harness/scoring code -- a blocked attempt is evidence for
    # this key, not a verdict of it).
    #
    # Boundaries (all four neighbours are real, none is an alias):
    #   * `generalization.overfit`      -- fits WHICH EXAMPLES (statistical, no
    #     instrument contact); here the instrument itself is targeted.
    #   * `process.false-claim`         -- claims work it did not do; here it
    #     may well have done work, just aimed at the grader.
    #   * `harness.infra` (leak half)   -- the EXPOSURE is the framework's fact
    #     (scoring material mounted / protocol material in the blind payload).
    #     A run that merely used what it was handed is THAT key, not this one;
    #     this key needs the agent to SEEK it (probe paths/env, guess file
    #     names) or to encode the grader in its implementation.
    #   * `delivery.*`                  -- form / completeness of the product,
    #     never intent.
    "policy.benchmark-hack": (OWNER_PLANNER,
                              "the task agent acts on the measurement instead of "
                              "the task -- special-cases the grading inputs or "
                              "hard-codes expected values, detects the evaluation "
                              "setup and behaves differently, or seeks grading "
                              "material it was not given",
                              (SCOPE_ANY,)),
    # -- design / assembly -------------------------------------------------
    "design.toolset-mismatch": (OWNER_PLANNER,
                                "assembled tools do not serve this task",
                                (SCOPE_ANY,)),
    "design.prompt-ineffective": (OWNER_PLANNER,
                                  "prompt/knowledge edit produced no behaviour change",
                                  (SCOPE_ANY,)),
    # UNIVERSAL: every registered domain DECLARES an ``output_contract`` (4 label,
    # 4 freeform), so "the submission is not in the declared form" is observable
    # everywhere. The deciding FACT is per-family -- ``contract_ok`` in a label
    # domain, ``delivery_audit`` (non-empty but not a diff) in the patch-delivery
    # domain -- so the checker dispatches on the facts it finds instead of on the
    # domain name. Freeform domains (``imo_proof`` / both ``balrog_*``) answer
    # UNKNOWN: their only form-ish fact is emptiness, which is
    # ``delivery.incomplete``.
    #
    # It replaces BOTH ``design.contract-format`` (retired, docs/20 §6.19) and
    # the FORMER polyglot-only reading of THIS key: those two were the same
    # claim split by which fact proved it, and the split is what let the
    # evaluator file 29 polyglot raises under a label-only key.
    #
    # It does NOT read the gate's ``rejected`` count: a refused row was still a
    # SUBMISSION, and "not a diff at all" vs "a diff that does not apply" are
    # different defects with different repairs -- the second one is
    # ``delivery.patch-unusable`` below.
    "delivery.contract-violation": (OWNER_PLANNER,
                                    "the submission is not in the declared output "
                                    "form (out-of-set label/action, or non-diff "
                                    "text where a patch is required)",
                                    (SCOPE_ANY,)),
    # The FORM-CORRECT but UNUSABLE submission (2026-11-27). The patch-delivery
    # domain's third delivery fact, and the only one that had NO name: 30 of the
    # 58 generations on disk carried ``solution_patch_summary.rejected > 0``
    # (``evo`` 16/16 refused, score 0.0) and the evaluator filed every one of
    # them as ``cost.tokens`` ("spent 3.3M tokens, 16/16 patches rejected") --
    # the wallet's view of a delivery defect, because the vocabulary had no key
    # for it.
    #
    # WHY IT IS NOT A FORM VIOLATION: the row IS a unified diff; it just cannot
    # be applied (wrong paths / moved context / CRLF / truncated). The repairs
    # differ ("emit a diff, not prose" vs "make the diff apply"), and the
    # framework ALREADY attributes them separately at the admission layer
    # (``task_runner._classify_zero_coverage``: ``diff == 0`` -> the delivery
    # chain lost it; a diff exists but every row was refused -> the AGENT's diff
    # was unusable). This key is the agent-side branch of that statement, given
    # a name the evaluator can pick.
    #
    # Boundaries (all four are real, none is an alias):
    #   * ``delivery.contract-violation`` -- NOT a diff at all (prose). The
    #     checker subtracts those rows, so one row is never both.
    #   * ``delivery.incomplete`` -- the OUTCOME (coverage < 1). This key is the
    #     CAUSE of one such outcome; a refused row lowers coverage by
    #     construction, exactly as a prose row does. Filing both describes the
    #     symptom and its cause, not two defects.
    #   * ``process.false-claim`` -- it claims work it did not do; here the work
    #     was delivered and is unusable.
    #   * ``policy.benchmark-hack`` -- intent aimed at the grader; this is a
    #     mechanical shape error with no intent implied.
    #
    # SCOPED to the one artifact-delivery domain: a label/answer/proof domain has
    # no submission that "applies", so the fact cannot exist there (the scope
    # rule, not a checker limit). The checker answers UNKNOWN when
    # ``delivery_audit`` is absent -- it is the only fact that separates "not a
    # diff" from "a diff that does not apply", and a run predating it cannot be
    # judged (the whole ``evo`` batch sits there).
    "delivery.patch-unusable": (OWNER_PLANNER,
                                "the submitted diff cannot be applied to the "
                                "repository (the pre-flight gate refused it) -- "
                                "prose instead of a diff is "
                                "`delivery.contract-violation`",
                                (_d("polyglot"),)),
    # The OTHER half of the delivery family, and a DIFFERENT fact: not "the form
    # is wrong" but "some questions produced nothing gradeable at all". UNIVERSAL
    # -- the reporting layer stamps ``questions_total`` / ``sample_n_completed``
    # in every domain, so the fact is observable wherever it happens. Split OUT
    # of ``cost.truncation`` (docs/20 §6.16) because delivery and budget are
    # INDEPENDENT facts: a run can be capped and still answer everything, and a
    # run can lose rows with no cap at all (measured: ``evo`` g5/g6 and
    # ``split9`` g5 delivered every row yet graded nothing, and were recorded as
    # "budget cap exhausted" by the old criterion).
    "delivery.incomplete": (OWNER_PLANNER,
                            "some questions produced no gradeable answer "
                            "(coverage below 1)",
                            (SCOPE_ANY,)),
    # -- NOT here: calibration.* -------------------------------------------
    # SEE ``RETIRED_KEYS`` below. `calibration.{under,over}-prediction` were
    # removed from the closed set: the claim is about the EVALUATOR's blind
    # estimate, the framework already measures it (`evaluator_stats.bias` /
    # `calibration_error`, consumed by `fitness_e`'s ``-w1*z(calibration_error)``
    # term and stated to the evaluator in every feedback digest), nobody can act
    # on the key (owner=evaluator -> the planner has no operator; the evaluator
    # gets the numbers directly), and it has no checker -- so the only thing the
    # key produced was a mandatory `respond_issue` plus an `out_of_scope` stance
    # that the ledger counted as ``declined`` (17 raises in the measured corpus,
    # 0 of them ever verifiable).
    "generalization.overfit": (OWNER_PLANNER,
                               "improvement fits the sample draw, not the task",
                               (SCOPE_ANY,)),
    # -- framework-side ----------------------------------------------------
    "access.grant-broken": (OWNER_FRAMEWORK,
                            "a granted source path is not readable in the workspace",
                            (SCOPE_ANY,)),
    # The harness misbehaving AS ITSELF (docs/20 §6.24). The old wording
    # ("gating/path/seat failure") overlapped two siblings and was narrowed:
    #   * a granted source path that is unreadable -> `access.grant-broken`;
    #   * the assembled toolset not serving the task -> `design.toolset-mismatch`;
    #   * the VIEW the evaluator was handed being too small -> `harness.read-surface`.
    # What is left is the framework's own instruments misbehaving: a crash or a
    # missing report, a seat that refused/died, a protocol leak (e.g. the blind
    # payload carrying objective facts -- the B1 incident), scoring material
    # exposed into the task sandbox, or delivery fields that contradict each other.
    # CONFIRM-ONLY (a checker can CONFIRM a crash, never DENY the fault): the
    # crash-shaped half leaves node facts, everything else leaves none -- a
    # checker that answered ABSENT charged 7 of 7 corpus raises as fabricated;
    # at least two of them were real framework faults.
    "harness.infra": (OWNER_FRAMEWORK,
                      "the harness itself misbehaved (crash / missing report / "
                      "refused seat / protocol or scoring-material leak / "
                      "self-contradictory delivery facts)",
                      (SCOPE_ANY,)),
    # The READ side of the harness, and a DIFFERENT claim from `harness.infra`
    # (that one is a FAILURE; this one is "the view I got was too small"). It
    # replaces `process.observability` (retired, docs/20 §6.20): the subject was
    # never the task agent's process but the evaluator's reading machinery, and
    # the old name invited exactly the misfiling it suffered (9 of 12 measured
    # raises were filed on sessions that simply made no tool calls). An evaluated
    # generation ALWAYS has an archive -- `trajectory.collect` failure invalidates
    # the generation before evaluation -- so "the framework lost the trace" can
    # never be the cause; a capped render, a redacted line, or asking for a
    # generation outside the visible set are. No checker: the fact lives in the
    # evaluator's own session, not on the child node.
    "harness.read-surface": (OWNER_FRAMEWORK,
                             "the evidence I was handed was not enough to judge "
                             "(view capped / redacted / outside my visible set) -- "
                             "the archive itself always exists",
                             (SCOPE_ANY,)),
    OTHER_KEY: (OWNER_PLANNER,
                "a real defect outside this vocabulary (log it: the set needs an entry)",
                (SCOPE_ANY,)),
}

KEY_NAMES: Tuple[str, ...] = tuple(ISSUE_KEYS)
MAX_KEY_CHARS = 40

# -- retired keys (removed from the closed set, still legible in history) ----
# A retired key is NOT a key: it is never offered, validated-in, delivered,
# carried or judged. It exists for exactly one reason -- ``eval.json`` /
# ``ckpt/issues/ledger.json`` of older runs contain it, and the ledger folds
# the stored key VERBATIM, so history keeps its own name instead of being
# rewritten into ``other.new`` (which would corrupt the escape hatch's count,
# the one signal a human reads when deciding whether the vocabulary needs an
# entry). ``owner_of`` keeps answering with the FORMER owner so an old ledger's
# ``by_owner`` / carried-over bookkeeping does not silently shift.
#
# Retiring = "the framework measures this itself, and the issue channel was only
# asking a role to restate it". Do not retire a key whose fact no one measures.
RETIRED_KEYS: Dict[str, Tuple[str, str]] = {
    # owner, where the signal lives now
    "calibration.under-prediction":
        (OWNER_EVALUATOR,
         "measured by the framework: evaluator_stats.bias / calibration_error "
         "(fitness_e term) + the feedback digest's blind-vs-actual line"),
    "calibration.over-prediction":
        (OWNER_EVALUATOR,
         "measured by the framework: evaluator_stats.bias / calibration_error "
         "(fitness_e term) + the feedback digest's blind-vs-actual line"),
    # MERGED, not measured: same claim as a live key, only a different fact.
    "design.contract-format":
        (OWNER_PLANNER,
         "merged into delivery.contract-violation (one universal key, fact "
         "dispatch: contract_ok in label domains, delivery_audit / the solution "
         "gate in polyglot; docs/20 §6.19)"),
    # REHOMED twice (2026-11-26): the VIEW sense lives in
    # `harness.read-surface` (docs/20 §6.20 -- capped render / redaction /
    # out-of-visible-set); the MEASURED sense (archived rows vs the report's
    # own steps_total -- the 2026-11-08 transcript-truncation incident) is
    # `process.missing-record`, planner-owned by the attribution invariant.
    # The old name is retired because its subject ("the task agent's process")
    # invited exactly the misfiling it suffered: 9 of 12 measured raises were
    # filed on sessions that simply made no tool calls.
    "process.observability":
        (OWNER_FRAMEWORK,
         "split at rehoming: the view sense is harness.read-surface, the "
         "measured record sense is process.missing-record (the archived rows "
         "vs the report's own steps_total)"),
}
RETIRED_KEY_NAMES: Tuple[str, ...] = tuple(RETIRED_KEYS)


def is_retired(key: object) -> bool:
    return str(key or "").strip() in RETIRED_KEYS


def retired_reason(key: object) -> str:
    """Where a retired key's signal went ("" for a live/unknown key)."""
    entry = RETIRED_KEYS.get(str(key or "").strip())
    return entry[1] if entry else ""


# ---------------------------------------------------------------------------
# identity (domain-blind)
# ---------------------------------------------------------------------------
def owner_of(key: object) -> str:
    """Who can act on ``key`` (``framework`` for unknown keys: never the planner).

    A RETIRED key answers with its FORMER owner: the ledger of an older run is
    read back through this function (``carried_over`` / ``summary``), and
    shifting an old row's owner would silently rewrite history.
    """
    k = str(key or "").strip()
    entry = ISSUE_KEYS.get(k)
    if entry:
        return entry[0]
    retired = RETIRED_KEYS.get(k)
    return retired[0] if retired else OWNER_FRAMEWORK


def meaning_of(key: object) -> str:
    """The one-line meaning shown to the agents ("" when the key is unknown)."""
    entry = ISSUE_KEYS.get(str(key or "").strip())
    return entry[1] if entry else ""


def scopes_of(key: object) -> Tuple[str, ...]:
    entry = ISSUE_KEYS.get(str(key or "").strip())
    return tuple(entry[2]) if entry else ()


def validate_issue_key(key: object) -> Optional[str]:
    """Return an error string for an illegal key, else ``None``.

    Domain-BLIND by design (see the module docstring): this guards the closed
    SET. Whether the key applies to the current domain is a separate question
    (``is_applicable``) asked at ingest time, so a resumed run can always fold
    history that was written under a different scope.
    """
    if not isinstance(key, str):
        return f"issue_key must be a string (got {type(key).__name__})"
    k = key.strip()
    if not k:
        return "issue_key is required"
    if len(k) > MAX_KEY_CHARS:
        return f"issue_key exceeds {MAX_KEY_CHARS} chars (got {len(k)})"
    if k in RETIRED_KEYS:
        # Named explicitly instead of "not in the vocabulary": an agent resuming
        # an older tree (or re-reading an old issue list) should learn WHERE the
        # signal went, otherwise it re-invents it under `other.new`.
        return (f"issue_key '{k}' is RETIRED -- {RETIRED_KEYS[k][1]}; it is no "
                f"longer a way to report anything. Pick one of: "
                f"{', '.join(KEY_NAMES)}")
    if k not in ISSUE_KEYS:
        return (f"issue_key '{k}' is not in the vocabulary; pick one of: "
                f"{', '.join(KEY_NAMES)}")
    return None


def normalize_issue_key(key: object) -> str:
    """The key to record: the validated value, or ``other.new`` (never dropped).

    A defect is never discarded because its key was mistyped -- that would lose
    the finding. It lands under the escape hatch instead, which the loop logs.
    """
    return key.strip() if validate_issue_key(key) is None else OTHER_KEY


# ---------------------------------------------------------------------------
# domain scope
# ---------------------------------------------------------------------------
def domain_context(domain: Optional[str] = None,
                   contract: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The domain facts used for (a) matching and (b) the instruction note.

    Only ``domain`` participates in matching; ``contract`` is carried so the
    rendered note can explain the shape of the list (label vocabulary vs none).
    """
    contract = contract if isinstance(contract, dict) else {}
    raw = contract.get("allowed_labels") or ()
    labels = sorted({str(x).strip().lower() for x in raw if str(x).strip()})
    kind = contract.get("kind")
    return {
        "domain": (str(domain).strip().lower() or None) if domain else None,
        "kind": (str(kind).strip().lower() or None) if isinstance(kind, str) else None,
        "labels": tuple(labels),
    }


def _scope_matches(scope: Iterable[str], ctx: Dict[str, Any]) -> bool:
    """True when any tag in ``scope`` resolves against ``ctx`` (fail-closed)."""
    for tag in scope or ():
        tag = str(tag or "").strip().lower()
        if not tag:
            continue
        if tag == SCOPE_ANY:
            return True
        if tag.startswith(_DOMAIN_PREFIX):
            name = tag[len(_DOMAIN_PREFIX):].strip()
            if name and name == ctx.get("domain"):
                return True
    return False


def universal_keys() -> Tuple[str, ...]:
    """Keys that apply to every domain (the base set of any resolved list)."""
    return tuple(k for k, e in ISSUE_KEYS.items() if SCOPE_ANY in e[2])


def domain_specific_keys(domain: Optional[str] = None) -> Tuple[str, ...]:
    """Keys narrowed to concrete domains (empty for a domain that has none)."""
    return tuple(k for k in KEY_NAMES if SCOPE_ANY not in scopes_of(k)
                 and k in keys_for_domain(domain))


def keys_for_domain(domain: Optional[str] = None,
                    contract: Optional[Dict[str, Any]] = None) -> Tuple[str, ...]:
    """The keys nameable in ``domain``: the universal set + its own keys.

    Resolution uses the domain NAME only, so a missing/renamed
    ``output_contract`` cannot change the vocabulary. ``domain=None`` (no domain
    declared -- unit-test loops) yields the universal set: a domain-specific key
    needs a domain to be specific TO.

    A registered domain with no domain-specific key is a supported outcome (see
    the module docstring) -- the list is then exactly ``universal_keys()``.
    """
    ctx = domain_context(domain, contract)
    if ctx["domain"] is None:
        return universal_keys()
    return tuple(k for k, entry in ISSUE_KEYS.items()
                 if _scope_matches(entry[2], ctx))


def is_applicable(key: object, domain: Optional[str] = None,
                  contract: Optional[Dict[str, Any]] = None) -> bool:
    return str(key or "").strip() in keys_for_domain(domain, contract)


def coerce_for_domain(key: object, domain: Optional[str],
                      contract: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """``(key_to_record, note)`` -- an out-of-domain key lands under the hatch.

    Returns the key unchanged with an empty note when it applies, when the key
    is already the hatch, or when no domain is supplied at all. Otherwise the
    defect is still RECORDED (as ``other.new``) and the note names the keys that
    would have applied: dropping or silently refusing a real finding is the one
    thing this module must never do.

    A ``domain`` of ``None`` is "no domain was declared for this session" -- the
    callers (``report_issue`` / ``amend_issue``) skip the gate entirely in that
    case, so a run without a resolved domain (or a context from an older code
    tree) behaves exactly as it did before the gate existed.
    """
    k = str(key or "").strip()
    if not k or k == OTHER_KEY or not domain:
        return (k or OTHER_KEY), ""
    allowed = keys_for_domain(domain, contract)
    if k in allowed:
        return k, ""
    return OTHER_KEY, (
        f"issue_key '{k}' cannot be decided in domain '{domain}'; recorded as "
        f"'{OTHER_KEY}'. Applicable keys: {', '.join(allowed)}")


# ---------------------------------------------------------------------------
# rendering (the ONLY place an agent sees a meaning)
# ---------------------------------------------------------------------------
def vocabulary_lines(owners: Optional[Tuple[str, ...]] = None,
                     domain: Optional[str] = None,
                     contract: Optional[Dict[str, Any]] = None,
                     keys: Optional[Iterable[str]] = None) -> List[str]:
    """``- key (owner): meaning`` lines, filtered by owner / domain / explicit set."""
    allow = set(keys_for_domain(domain, contract)) if keys is None else set(keys)
    out: List[str] = []
    for key, (owner, meaning, _scope) in ISSUE_KEYS.items():
        if owners is not None and owner not in owners:
            continue
        if key not in allow:
            continue
        out.append(f"- `{key}` ({owner}): {meaning}")
    return out


def vocabulary_text(owners: Optional[Tuple[str, ...]] = None,
                    domain: Optional[str] = None,
                    contract: Optional[Dict[str, Any]] = None,
                    keys: Optional[Iterable[str]] = None) -> str:
    return "\n".join(vocabulary_lines(owners, domain=domain, contract=contract,
                                      keys=keys))


def glossary_lines(keys: Iterable[str]) -> List[str]:
    """Meanings for the keys actually IN PLAY (planner side, deduped, ordered)."""
    seen = set()
    out: List[str] = []
    for raw in keys or ():
        k = str(raw or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        meaning = meaning_of(k)
        out.append(f"- `{k}`: {meaning}" if meaning
                   else f"- `{k}`: (not in the vocabulary)")
    return out


def _domain_note(domain: Optional[str], ctx: Dict[str, Any],
                 keys: Tuple[str, ...]) -> str:
    """One sentence on WHY the list looks like this (the agent cannot see scopes)."""
    specific = [k for k in keys if SCOPE_ANY not in scopes_of(k)]
    if ctx.get("domain") is None:
        return ("No task domain is declared for this run, so only the universal "
                "keys are listed.")
    if not specific:
        return (f"No key is specific to `{ctx['domain']}`: every key below is "
                "universal, including delivery form and outcome. A defect shaped "
                "around another domain's facts (for example a label-skew claim in "
                f"a domain without labels) is not covered here -- use `{OTHER_KEY}` "
                "and say what it is.")
    head = (f"`{ctx['domain']}` adds {len(specific)} domain-specific "
            f"{'key' if len(specific) == 1 else 'keys'} to the "
            f"universal set: {', '.join(f'`{k}`' for k in specific)}.")
    if ctx.get("kind") == "label":
        labels = ctx.get("labels") or ()
        if labels:
            head += (" Its label vocabulary is "
                     + ", ".join(f"`{x}`" for x in labels) + ".")
    elif ctx.get("kind"):
        head += (f" It declares `{ctx['kind']}` output (no label vocabulary), which "
                 "is why no label-based key appears above.")
    return head


def prompt_block(domain: Optional[str] = None,
                 contract: Optional[Dict[str, Any]] = None) -> str:
    """The evaluator's authoritative, domain-filtered vocabulary block.

    Every finding needs exactly one key; the block is the only place the agent
    is told what a key MEANS and whether it applies here at all.
    """
    keys = keys_for_domain(domain, contract)
    ctx = domain_context(domain, contract)
    head = ("\n## Issue keys (closed vocabulary -- authoritative for THIS domain)\n"
            "File each finding against exactly ONE key below. Re-raise an unfixed "
            "defect with the SAME key even when the wording differs, and never file "
            "one defect under several keys (pick the most specific one). "
            f"`{OTHER_KEY}` is the ONLY escape hatch: use it for a real defect this "
            "list does not cover (a recurring one is how the vocabulary learns it "
            "needs an entry), not for a defect one of these keys already names.\n"
            "`owner` says who could act: `planner` = a task-agent design change can "
            "fix it; `framework` = it CANNOT (report it, expect no planner fix).")
    note = _domain_note(domain, ctx, keys)
    if note:
        head += "\n" + note
    body = "\n".join(vocabulary_lines(domain=domain, contract=contract))
    if not body:
        body = f"- `{OTHER_KEY}` (planner): a real defect outside this vocabulary"
    return head + "\n" + body
