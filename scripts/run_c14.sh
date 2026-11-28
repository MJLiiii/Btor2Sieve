#!/usr/bin/env bash
set -euo pipefail
echo '::orx:: {"phase":"setup","step":0,"of":1}'
python -m pip install -r requirements-reproduce.txt
python -m pip install --no-deps -e .
studies="/home/mjli/.local/share/openresearch/files/btor2sieve/c14/studies"
# The 60-second reference uses physical cores 0-3 on this host.
exec taskset -c 4-7 python -u -m scripts.run_end_to_end \
  --benchmarks /home/mjli/Projects/Btor2Sieve/benchmarks \
  --out "$studies/${ORX_RUN_ID:?run id is required}" --scratch "$PWD/rerun-output" \
  --tool-wall-seconds 3600 --workers 4
