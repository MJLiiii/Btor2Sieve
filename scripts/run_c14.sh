#!/usr/bin/env bash
# Fixed local run recipe: isolated checkout/environment, pinned Python packages.
set -euo pipefail
python -m pip install -r requirements-reproduce.txt
python -m pip install --no-deps -e .
destination="/home/mjli/.local/share/openresearch/files/btor2sieve/c14/studies/${ORX_RUN_ID:?run id is required}"
exec python scripts/run_c14_study.py --out "$destination"
