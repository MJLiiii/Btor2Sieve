#!/usr/bin/env bash
set -euo pipefail
echo '::orx:: {"phase":"setup","step":0,"of":1}'
python -m pip install -r requirements-reproduce.txt
python -m pip install --no-deps -e .
studies="/home/mjli/.local/share/openresearch/files/btor2sieve/c14/studies"
exec python -u -m scripts.run_repaired_suite \
  --benchmarks /home/mjli/Projects/Btor2Sieve/benchmarks \
  --parent "$studies/c936edd6-3d5e-4ebd-ba36-b84d22e7d43f" \
  --out "$studies/${ORX_RUN_ID:?run id is required}" --scratch "$PWD/rerun-output" --timeout 60
