# C14 study protocol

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
