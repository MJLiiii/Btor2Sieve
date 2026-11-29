# C14 study protocol

## Full public benchmark timing

The full-suite follow-up pairs baseline Pono with Pono plus accepted property
consequences for **every bad directive in all 413 public input files** from
the November 11 extraction. This includes 583 property occurrences and both
CAV18 encodings. The report also shows the results after removing the 178
single-property copies already present in multi-property designs.

The driver checks the historical extraction report and benchmark bytes against
the input manifest. It uses accepted ordinary and cross-property reuse records,
subject to the verifier's hypothesis-duplicate and BTOR2 translation checks.
When extraction reached the CPU limit, the corresponding property still receives
both timed calls with zero added constraints. Those cases and the properties
with successfully injected constraints have separate totals.

Each property runs under IC3IA and induction with a 10-second limit per call,
bound 1000, and four paired repetitions. The baseline runs first in repetitions
one and four. Up to four model workers use separate physical cores, with both
variants of a pair on the same core. Solver timing excludes historical extraction
and verification-file preparation. The raw trial rows retain solver outcomes.
The report gives consistently solved counts, the paired geometric mean speedup
on jointly solved cases, and a penalized full-suite timing ratio charging each
unsolved call twice the timeout. Ratios above one favor the constrained variant.

Run from the repository root in the project environment:

```sh
python -m scripts.run_full_suite --benchmarks /path/to/benchmarks \
    --history /path/to/results/full-2026-11-11 --out /path/to/new-results
```

## November 14 pilot

`c14-study.json` is the frozen input/configuration manifest used by
`scripts/run_c14_study.py`. Input hashes are checked before any output is created.

The HWMCC inputs are the 225 models already tracked in the project's baseline;
this is a selected subset, not the full competition corpus. Their source layout
and download references are documented in [benchmarks/README.md](../benchmarks/README.md).

The eight CAV18 multi-property inputs were copied byte-for-byte from the existing
local `benchmarks/cav18/2018/multi/` collection. They had already been converted
from the legacy dialect; this study does not rerun conversion or claim a fresh
upstream download check. The conversion procedure and original artifact URL are
documented in the benchmark README. The manifest pins the converted bytes.
Single-property splits of these designs are deliberately excluded from this
study's denominator. The four `examples/` models are reported as demonstrations.

Both methods use matched search budgets and per-model process limits. The methods
answer different logical questions; counts must not be interpreted as a direct
strength ranking. A failed or limited model is an outcome, not a zero-yield success.

Verification properties are selected before extraction: the first bad directive
of the two smallest files in each HWMCC track/upstream-family combination, the
two smallest CAV18 multi-property designs, and every example property. This
small-file selection is intentionally suitable for a local integration study;
it is not a representative estimate of whole-competition performance. Cases
without accepted constraints or with unsupported constraints remain recorded.

Four repetitions alternate variant order equally. The `ic3ia` and `ind` results
are separate property/engine pairs. Solver errors, timeout and UNKNOWN are
distinct. Only consistently solved matching pairs receive timing ratios. Pono
timings exclude extraction/validation/replay; these preprocessing costs are
reported separately. The comparison adds valid `bad OR C` formulas, not a
reachability-pruning transformation, and makes no advance speedup claim.

Run from a pinned environment containing Pono, Z3 and cvc5:

```sh
python scripts/run_c14_study.py --out results/c14-study
```

The tracked local runner uses `scripts/run_c14.sh` inside the Nix development
shell to recreate its environment from `requirements-reproduce.txt` in an
isolated source snapshot. Its output goes to a unique project artifact folder.

To preserve an older native evaluation's accepted evidence without modifying it:

```sh
python scripts/package_evidence.py results/full-2026-11-11 --out /path/to/new/bundle
```

That command verifies and copies accepted ordinary/reuse obligations, hypothesis
obligations and completed-model inputs. It retains original counts and replay
receipts; it does not rerun a solver. The bundle's report retains resource-limit
errors, so replaying it as one complete suite can return nonzero despite matching
all available checks. A SHA-256 manifest inventories the packaged files.

### One-hour end-to-end comparison

The full-suite recipe in `scripts/run_c14.sh` sets `--tool-wall-seconds 3600`
on `scripts.run_end_to_end` with three workers, each pinned to its own
physical core. Each input contains exactly one safety property. Corpus
preparation copies single-property files byte for byte and removes the other
`bad` directives from multi-property files before either tool starts.

Each repetition launches Pono directly for the baseline. The constrained tool
starts from the same bytes, performs fresh extraction, checks its evidence with
Z3 and cvc5, writes the guarded constraints, and executes Pono. Extraction and
both replays run without a per-query timeout. All of these steps share one
monotonic wall deadline starting before process launch. A timeout terminates
the invocation's process group and records the active phase. Both sides run
under the same sampled memory limit of 3 GiB of resident plus swapped memory in
every phase, and exceeding it records `oom`. The report states the limit and the
host's total memory: OOM means this host ran out of memory for the invocation,
not that the tool failed.

If the constrained tool has not started solving within 300 seconds, exceeds the
memory limit before solving, or fails before solving, the supervisor stops it
and runs direct Pono on the original input for the time left. Such a result has
stage `fallback`, keeps the preparation time in its tool time, and records why
and in which phase preparation stopped. The report counts fallbacks by reason.
A replay mismatch is always an integrity error, even when the tool fell back.

Each property and engine runs the first ABBA repetition in full. If both sides
end unsolved there, at the deadline or the memory limit, the remaining
repetitions are recorded as skipped rather than executed. A skipped record has
stage `skipped`, repeats each side's first-repetition outcome, and has no
seconds and no evidence. The summary validates it against its source
repetition, gives it the PAR-2 penalty, and leaves it out of timing medians. Any
other first-repetition outcome runs every repetition.

Every finished pair is reported as a row of the run's `pairs` table. Every five
minutes a heartbeat line names each worker's property, engine, repetition and
elapsed time, and reports running counts of solved sides, fallbacks, OOM sides
and skipped pairs.

The study directory is named after a digest of the measured code, and a run
with the same code and protocol resumes it: finished properties are kept,
interrupted ones move to `interrupted/` and are measured again. The run exits
nonzero only for integrity problems such as missing or inconsistent records,
replay mismatches, or conflicting definite verdicts; tool errors and
preparation failures are reported as measured outcomes.

CPU pinning, engine choice and depth follow the local study protocol. HWMCC
hardware and competition witness certification are outside this timing
comparison.

### Model invariants in Pono: three-arm study

`scripts.run_invariant_study` measures whether
model invariants help Pono. Each single-property input gets three arms:
`baseline` is the input as is; `induction` adds `constraint C` for every model
invariant C; `both` also adds `constraint (bad or C)` for every property-implied
fact. An invariant passed initiation (I and A and not C) and consecution (C and A
and T and A' and not C'), so it holds in every reachable state and the added
constraint removes none of them. An arm with nothing injected keeps the input's
bytes.

Preparation runs once and is not timed as solving. Induction extraction runs per
model with the C14 matched candidate budgets; implied extraction runs per property
with no caps and no reuse. Both use 1 s per query and 300 s per model or property.
Z3 and cvc5 then replay every obligation with 10 s per check, and only invariants
whose two obligations and two non-vacuity hypotheses match in both solvers, and
facts whose implication and hypothesis match in both, are injected.

Verification runs ic3ia and ind with bound 1000, 60 s and a 3 GiB sampled memory
limit per invocation, in four repetitions whose arm order rotates. When all three
arms end unsolved in the first repetition, the later ones are recorded as skipped.
Any two arms giving opposite definite verdicts on one property are an integrity
error, and the run stops automatically on one. The study directory is named after
the code digest and is resumed by reruns of the same code.

### One hour end to end: three arms

On this branch `scripts/run_c14.sh` runs `scripts.run_end_to_end_arms`, the same
three arms as complete tools with 3600 s of wall time from launch to verdict.
Every `induction` or `both` invocation runs `scripts.arm_tool` on its own
single-property input: induction extraction (matched budgets), for `both` also
implied extraction for this property, Z3 and cvc5 replay, staging, then Pono, so
extraction and replay count toward the hour. Extraction and replay use the
settings of the 60 s study but no separate step budgets; instead a treatment that
has not started solving after 300 s, exceeds 3 GiB or fails before solving falls
back to direct Pono on the original input for the time left. Orders, repetitions,
the skip rule, the memory limit and the integrity rules are those of the 60 s
study. The summary compares end-to-end times and, where the tool reached solving,
solving alone (tool time minus its recorded preparation time).
