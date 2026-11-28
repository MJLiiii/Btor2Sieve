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


def test_full_suite_cli_with_fresh_dual_replayed_constraints(tmp_path):
    root = Path(__file__).resolve().parents[1]
    corpus = tmp_path / "benchmarks"
    corpus.mkdir()
    model = corpus / "counter.btor2"
    model.write_bytes((root / "examples/counter.btor2").read_bytes())
    from btor2sieve.pono import scan
    bads = [line.id for line in scan(model.read_text()) if line.op == "bad"]
    manifest = tmp_path / "inputs.json"
    manifest.write_text(json.dumps({
        "schema_version": 1, "historical_extraction": {},
        "models": {model.name: {"sha256": hashlib.sha256(model.read_bytes()).hexdigest(),
                                "bad_ids": bads, "historical_id": "m0000",
                                "extraction_status": "cpu-limit"}},
    }))
    fresh, out = tmp_path / "fresh", tmp_path / "out"
    proc = subprocess.run([sys.executable, "scripts/evaluate.py", "--benchmarks", str(corpus),
                           "--out", str(fresh), "--jobs", "1", "--memory-limit-mib", "512",
                           "--pono-timeout", "60"],
                          cwd=root, text=True, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    receipt = json.loads((fresh / "implied-constraints/run-status.json").read_text())["models"][0]
    assert receipt["command"][receipt["command"].index("--pono-timeout") + 1] == "60"
    proc = subprocess.run([sys.executable, "-m", "scripts.run_full_suite", "--benchmarks", str(corpus),
                           "--extraction", str(fresh), "--out", str(out), "--manifest", str(manifest),
                           "--workers", "1", "--timeout", "60"],
                          cwd=root, text=True, capture_output=True, timeout=90)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    rows = [json.loads(line) for line in (out / "verification-trials.jsonl").read_text().splitlines()]
    assert len(rows) == 8 * len(bads)
    assert all(row["extraction_status"] == "completed" and row["timeout_seconds"] == 60 for row in rows)
    assert any(row["constraints"] > 0 for row in rows)
    assert json.loads((out / "protocol.json").read_text())["fresh_extraction"] == str(fresh)
