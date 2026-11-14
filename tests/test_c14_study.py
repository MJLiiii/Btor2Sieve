"""Frozen input integrity, evidence selection, and censored timing statistics."""

from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("c14_study", ROOT / "scripts/run_c14_study.py")
study = importlib.util.module_from_spec(spec)
spec.loader.exec_module(study)


def test_input_hash_failure_creates_no_output(tmp_path):
    (tmp_path / "model.btor2").write_text("changed")
    config = {"inputs": [{"path": "model.btor2", "sha256": "wrong"}]}
    with pytest.raises(ValueError, match="Input changed"):
        study.stage_inputs(config, tmp_path / "output", tmp_path)
    assert not (tmp_path / "output").exists()


def test_selection_keeps_target_evidence_and_reports_missing(tmp_path):
    model = str(tmp_path / "a.btor2")
    report = {"models": [{"id": "m0", "path": model, "scopes": [
        {"property_id": 3, "obligation": "models/m0/obligations/h.smt2"}, {"property_id": 5}]}],
        "records": [{"model": model, "property_id": 3}, {"model": model, "property_id": 5}],
        "summaries": [], "errors": [{"error": "original error retained in source"}]}
    original = deepcopy(report)
    selected = study.selected_report(report, [{"path": "a.btor2", "property_id": 3},
                                              {"path": "a.btor2", "property_id": 7}], tmp_path)
    assert report == original
    assert selected["models"][0]["scopes"] == [original["models"][0]["scopes"][0]]
    assert len(selected["records"]) == 1
    assert selected["missing_selection"] == [{"model": model, "property_id": 7}]


def trial(base="unsat", constrained="unsat", seconds=1.0):
    return {"model": "a.btor2", "property_id": 3, "engine": "ic3ia", "baseline": base,
            "constrained": constrained, "baseline_seconds": seconds, "constrained_seconds": 2.0,
            "constraints": 2, "constraints_unsupported": 0, "consistent": base == constrained or
            base not in {"sat", "unsat"} or constrained not in {"sat", "unsat"}}


def test_timing_medians_exclude_censored_and_missing_trials():
    good = study.verification_summary([trial(seconds=1), trial(seconds=3), trial(seconds=8)], 3)
    assert good["pairs"][0]["baseline_median_seconds"] == 3
    assert good["pairs"][0]["speedup"] == 1.5
    for rows in ([trial(), trial(constrained="timeout")], [trial()]):
        result = study.verification_summary(rows, 2)
        assert result["comparable_pairs"] == 0
        assert result["pairs"][0]["speedup"] is None
    assert study.verification_summary([trial(constrained="error")], 1)["constrained_solved_all_trials"] == 0


def test_cross_trial_verdict_conflict_is_reported():
    result = study.verification_summary([trial(), trial("sat", "sat")], 2)
    assert result["inconsistent_trials"] == 0
    assert result["cross_trial_verdict_conflicts"] == 1
    assert result["comparable_pairs"] == 0


def test_multiple_engines_do_not_inflate_property_count():
    result = study.verification_summary([trial(), dict(trial(), engine="ind")], 1)
    assert result["properties_measured"] == 1
    assert result["engine_pairs"] == result["comparable_pairs"] == 2


def test_study_end_to_end_with_real_solvers(tmp_path):
    relative = "examples/counter.btor2"
    config = {"selection": "One example regression, not a benchmark result.",
              "inputs": [{"path": relative, "sha256": hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()}],
              "extraction": {"methods": ["implied", "induction"], "budget_policy": "matched",
                             "max_candidates": 4, "max_terms": 4, "max_queries": 8, "max_width": 64,
                             "timeout_ms": 1000, "jobs": 1, "memory_limit_mib": 512,
                             "cpu_limit_s": 30, "wall_limit_s": 60},
              "verification": {"selection": "Counter property 11.", "properties": [{"path": relative, "property_id": 11}],
                               "engines": ["ic3ia"], "bound": 20, "timeout_seconds": 5,
                               "repetitions": 2, "alternate_order": True}}
    path = tmp_path / "protocol.json"
    path.write_text(json.dumps(config))
    output = tmp_path / "study"
    result = subprocess.run([sys.executable, str(ROOT / "scripts/run_c14_study.py"),
                             "--config", str(path), "--out", str(output)], capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    summary = json.loads((output / "verification-summary.json").read_text())
    assert summary["properties_measured"] == summary["comparable_pairs"] == 1
    assert not summary["missing_selection"]
    assert (output / "c14-results.md").is_file()
    for i, baseline_first in ((1, True), (2, False)):
        assert json.loads((output / f"verification-{i}/verify.json").read_text())["configuration"]["baseline_first"] == baseline_first
    for method in ("implied", "induction"):
        for backend in ("z3", "cvc5"):
            replay = json.loads((output / f"extraction/{method}-constraints/replay-{backend}.json").read_text())
            assert replay["checked"] and replay["mismatched"] == 0
