"""Exercise the full-suite CLI, including the spawned worker and persisted trial rows."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


def test_full_suite_cli_times_extraction_limit_control(tmp_path):
    root = Path(__file__).resolve().parents[1]
    corpus = tmp_path / "benchmarks"
    corpus.mkdir()
    model = corpus / "tiny.btor2"
    model.write_text("1 sort bitvec 1\n2 input 1 x\n3 bad 2\n")
    history = tmp_path / "history"
    history.mkdir()
    report = history / "results.json"
    report.write_text(json.dumps({
        "configuration": {"method": "implied", "budget_policy": "unlimited", "scopes": ["property"]},
        "models": [], "records": [],
        "errors": [{"model": "/old/corpus/tiny.btor2", "resource_limit": "cpu-limit"}],
    }))
    protocol = tmp_path / "inputs.json"
    protocol.write_text(json.dumps({
        "schema_version": 1,
        "historical_extraction": {"report": report.name, "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
                                  "benchmark_root_at_extraction": "/old/corpus"},
        "models": {model.name: {"sha256": hashlib.sha256(model.read_bytes()).hexdigest(), "bad_ids": [3],
                                "historical_id": "m0000", "extraction_status": "cpu-limit"}},
    }))
    # Test the scheduling and reporting path without depending on solver speed.
    solver = tmp_path / "pono"
    solver.write_text("#!/bin/sh\nprintf 'sat\\n'\n")
    solver.chmod(0o755)
    output = tmp_path / "output"
    env = dict(os.environ, PATH=str(tmp_path) + os.pathsep + os.environ["PATH"])
    result = subprocess.run([sys.executable, "-m", "scripts.run_full_suite", "--benchmarks", str(corpus),
                             "--history", str(history), "--out", str(output), "--manifest", str(protocol),
                             "--workers", "1"], cwd=root, env=env, text=True, capture_output=True, timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    rows = [json.loads(line) for line in (output / "verification-trials.jsonl").read_text().splitlines()]
    assert len(rows) == 8
    assert all(r["extraction_status"] == "cpu-limit" and r["constraints"] == 0 for r in rows)
    assert all(r["baseline"]["verdict"] == r["constrained"]["verdict"] == "sat" for r in rows)
    assert len({(r["engine"], r["repetition"]) for r in rows}) == 8
    assert (output / "full_suite_report.md").is_file()
