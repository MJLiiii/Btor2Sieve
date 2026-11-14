# C14 evaluation and evidence

The core implementation supports property-implied word-level extraction and
model-derived 1-induction, separate SMT validation, and exported obligations.
Current experiments must identify their source commit and configuration; older
measurements must not be attributed to the current implementation.

## Completed bounded study: run febf12dc

Run `febf12dc-f887-4d14-afaa-10750cd2350a` measured commit `3f36c37` with the
frozen protocol below. It reached every stage and wrote all reports, but returned
exit code 1 because induction and some verification checks were inconclusive or
errored. This is a partial scientific result, not a successful all-checks pass.

- Property extraction completed all 237 inputs and 413 property scopes: 20,297
  proposals, 1,730 accepted ordinary constraints, and 470 accepted reuse checks.
  Both solvers matched all 2,613 replay checks. Completion is within the finite
  budgets: 179 scopes exhausted candidate limits and 76 exhausted query limits.
- Induction completed conclusively on 140 models, retained partial reports for
  18, and hit the CPU limit on 79. The 158 retained reports contain 1,245 accepted,
  10,661 rejected and 276 unknown candidates. These counts include partial models.
- All 2,490 initiation/consecution obligations for accepted invariants replayed
  successfully in both solvers. Full independent evidence also requires the
  hypotheses: cvc5 timed out on one hypothesis needed by 17 accepted invariants.
  Therefore 1,228 accepted invariants have complete two-solver evidence in this
  run; the remaining 17 retain Z3 evidence but incomplete cvc5 confirmation.
- Replay nonmatches are not SAT-versus-UNSAT contradictions. They include
  originally unknown hypotheses later resolved or still timed out, and two
  nonstandard SMT-LIB exports rejected by cvc5. Those two models had no accepted
  candidates. Their rejected/unknown consecution files can also contain the
  nonstandard operators and must not be presented as portable replay evidence.
- Verification measured all 22 selected properties with both engines and four
  repetitions. Both variants solved the same 30 of 44 property/engine pairs in
  every repetition, with no within-trial or cross-trial verdict conflicts.
  `ic3ia` errored on two constant-array example properties; the other unresolved
  pairs timed out. There was no solved-count improvement, and timing effects
  were mixed. No end-to-end speedup is established.

The project artifact folder
`c14/studies/febf12dc-f887-4d14-afaa-10750cd2350a/` contains the reviewed
`c14-assessment.md`, detailed `c14-results.md`, per-model results, receipts,
representative obligations, exact protocol, inputs, and provenance.

After this run, a separate repair preserves original SMT assertions before
solver preprocessing. This prevents internal division/remainder operators from
leaking into new exports after UNKNOWN, while retaining division-by-zero
semantics. Regression tests cover both proof methods and cvc5 parsing. The repair
does not retroactively alter the frozen run, resolve its timeouts, or establish
new benchmark results.

## Historical native evaluation: November 11

An existing native property-implied evaluation attempted 413 files: 373 completed
and 40 hit the 300-second extraction CPU limit. Its completed analyses contain
543 property scopes, 122,660 ordinary proposals, 7,409 accepted constraints and
689 accepted reuse checks. Each of Z3 and cvc5 replayed 8,641 accepted-implication
and hypothesis obligations with zero mismatches. This is accepted-only replay,
not independent checking of every rejected proposal. The source revision was
not recorded, so these are historical measurements, not a current regression result.

The preserved project artifact `c14/historical-2026-11-11/` contains the original
log, evaluation JSON/CSV, solver replay receipts, a hash manifest, and a portable
accepted-evidence bundle with input models. Its `historical-analysis.md` gives
family rates, resource-limit denominators, duplicate-design caveats, and examples.
The original source directory was `results/full-2026-11-11/` in the original
checkout; generated files are not automatically present in each Git worktree.

Important interpretation limits:

- All 40 limits were in the selected YosysHQ array group. Zero solver UNKNOWN
  among completed analyses does not mean every selected model finished.
- The 413 files include both multi-property models and single-property splits
  of the same designs; they are not 413 independent designs.
- All ten accepted array-family records are flagged exact-hypothesis matches.
  Accepted counts are not a measure of novelty or independent information.
- No retained masked-bit candidate was accepted. Full fixed words are classified
  as equality/array facts and masks equivalent to earlier bounds can be
  deduplicated. These code paths may explain part of the distribution, but no
  causal ablation has established why the historical count is zero.
- Historical extraction results do not establish downstream verification speedups.

The earlier [November 8 report](RESULTS-2026-11-08.md) is retained as an archive.
Its methods, corpus and commands differ from the current workflow.

## Frozen current study

[research/c14-study.json](../research/c14-study.json) specifies the completed study
before looking at its results: all 225 tracked HWMCC models, eight CAV18
multi-property models and four hand-written examples. Split duplicates are not
included. Each input has a SHA-256 and explicit property IDs. This is a selected
HWMCC subset, not the complete competition collection.

Both methods use separate processes and matched budgets: 80 candidates, 12 source
terms, 64-bit source selection, 96 discovery queries, 200 ms per SMT query,
2 GiB memory, 30 CPU seconds and 60 wall seconds per model, with two workers.
Only property extraction performs cross-property reuse. Both methods independently
replay accepted obligations and hypotheses in Z3 and cvc5; induction replays
initiation and consecution separately. Resource exhaustion and UNKNOWN remain
visible and must not be counted as completed analyses.

Verification uses a preselected 22-property subset, chosen by file size and family
before extraction, with four repetitions and alternating baseline/constrained
order. Both `ic3ia` and `ind` use bound 1000 and a 10-second timeout per call.
Timeouts, unknowns and engine errors stay in the results. Timing ratios use only
property/engine pairs solved consistently in every repetition. The constrained
variant adds valid `bad OR C` formulas, which remove no states: this is a
redundant-encoding experiment, not transition pruning. Model-derived invariants
are not injected by this study.

## Reproduce

Install the pinned dependencies in an environment with Pono available as described
in [README](../README.md), then use a new output directory:

```sh
python scripts/run_c14_study.py --out results/c14-study
```

The driver checks the input hashes, stages the inputs, evaluates both methods,
performs independent replay, runs repeated verification, and writes:

- `study.json` and `provenance.json`: exact configuration, source/run identity
  when supplied by the tracked runner, Python and dependency versions;
- `extraction/evaluation.json` and `comparison.csv`: both methods, including
  failed and resource-limited models;
- `family-metrics.csv`, method-quality JSON files and `representative-evidence.json`;
- `verification-trials.json`, `verification-summary.json`, and per-trial
  `verify.json`/CSV with retained baseline and constrained BTOR2 files;
- `c14-results.md`: generated research summary with links to SMT obligations.

A study can produce a useful report and still return nonzero when extraction
is inconclusive, a selected model has no evidence, or a Pono engine errors.
Read `study-status.json` and the detailed outcomes; do not interpret command
completion as a safety proof. The committed protocol is a bounded study, not a
claim that a performance improvement has already been observed.

For a custom collection or an induction-only study:

```sh
python scripts/evaluate.py --benchmarks /path/to/models --methods induction --out results/induction
python scripts/evaluate.py --benchmarks /path/to/models --methods implied induction --out results/both
```

Results go to separate `implied-constraints/` and `induction-constraints/` folders.
Scopes default automatically to property/model. An explicit `--scopes` must
match the selected method(s). Methods run sequentially; a failed method does not
prevent the other from being evaluated. Output directories are never overwritten.
