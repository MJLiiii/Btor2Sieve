#!/usr/bin/env bash
# Fixed local run recipe: isolated checkout/environment, pinned Python packages.
set -euo pipefail
python -m pip install -r requirements-reproduce.txt
python -m pip install --no-deps -e .
destination="/home/mjli/.local/share/openresearch/files/btor2sieve/c14/studies/${ORX_RUN_ID:?run id is required}"
project="/home/mjli/Projects/Btor2Sieve"
exec python -m scripts.run_full_suite --benchmarks "$project/benchmarks" \
    --history "$project/results/full-2026-11-11" --out "$destination"
