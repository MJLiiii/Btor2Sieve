#!/usr/bin/env bash
set -euo pipefail
echo '::orx:: {"phase":"setup","step":0,"of":1}'
python -m pip install -r requirements-reproduce.txt
python -m pip install --no-deps -e .
studies="/home/mjli/.local/share/openresearch/files/btor2sieve/c14/studies"
# Three workers, each on its own physical core outside cores 0-3. Each run of
# the same code resumes the study in $studies/end-to-end-arms-<code digest>, and
# $studies/<run id> links to it.
exec taskset -c 4-15 python -u -m scripts.run_end_to_end_arms \
  --benchmarks /home/mjli/Projects/Btor2Sieve/benchmarks \
  --out-root "$studies" --scratch "$PWD/rerun-output" \
  --tool-wall-seconds 3600 --workers 3
