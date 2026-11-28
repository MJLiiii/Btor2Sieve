"""Exercise the audit using saved receipts without launching a solver."""

from hashlib import sha256
import json

import pytest

from scripts import audit_full_rerun as auditor
from scripts.full_suite_summary import summarize_full_suite


COMPLETED = "example/complete.btor2"
LIMITED = "example/limited.btor2"
PROPERTIES = {COMPLETED: [11], LIMITED: [22]}


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n")
    return sha256(path.read_bytes()).hexdigest()


def outcome(verdict):
    code = {"sat": 0, "unsat": 1, "unknown": 255, "timeout": None, "error": -11}
    return {"verdict": verdict, "seconds": 1.0, "stage": "execution", "returncode": code[verdict]}


def rows(root, results):
    (root / "verification-trials.jsonl").write_text("".join(json.dumps(row) + "\n" for row in results))


def generate_trials(root, source, model_manifest, **protocol_fields):
    manifest = {"schema_version": 1, "counts": {"models": 2, "bad_properties": 2}, "models": model_manifest}
    digest = write(root / "inputs.json", manifest)
    timeout = auditor.TIMEOUTS[source]
    write(root / "protocol.json", {
        "models": 2, "properties": 2, "timeout_seconds": timeout, "repetitions": 4, "bound": 1000,
        "engines": ["ic3ia", "ind"], "baseline_first": [True, False, False, True],
        "manifest_sha256": digest, "extraction_status": {"completed": 1, "cpu-limit": 1},
        "pono": {"sha256": auditor.SHAS[source]}, **protocol_fields,
    })
    results = []
    for model, (prop,) in PROPERTIES.items():
        status = model_manifest[model]["extraction_status"]
        for engine in ("ic3ia", "ind"):
            for rep, baseline_first in enumerate((True, False, False, True), 1):
                baseline = constrained = "unknown" if model == COMPLETED else "timeout"
                if model == COMPLETED and engine == "ic3ia":
                    baseline, constrained = "sat", ("sat" if source == "rerun" else "error")
                elif model == LIMITED and engine == "ind" and source == "parent":
                    baseline = "unsat"
                results.append({
                    "model": model, "property_id": prop, "repetition": rep, "engine": engine,
                    "baseline_first": baseline_first, "timeout_seconds": timeout, "bound": 1000,
                    "extraction_status": status, "constraints": int(model == COMPLETED), "constraints_unsupported": 0,
                    "baseline": outcome(baseline), "constrained": outcome(constrained), "consistent": True,
                })
    rows(root, results)
    write(root / "full_suite_summary.json", summarize_full_suite(results, timeout_seconds=timeout, manifest=PROPERTIES))
    return results


@pytest.fixture
def receipts(tmp_path, monkeypatch):
    monkeypatch.setattr(auditor, "PRIOR_CHECKS", (("m0000", 11, "constrained", "timeout"),))
    run, parent, fresh = (tmp_path / tag for tag in ("run", "parent", "extraction"))
    manifest = {
        COMPLETED: {"historical_id": "m0000", "sha256": "a" * 64, "bad_ids": [11], "extraction_status": "completed"},
        LIMITED: {"historical_id": "m0001", "sha256": "b" * 64, "bad_ids": [22], "extraction_status": "cpu-limit"},
    }
    corpus = tmp_path / "corpus"
    source = str(corpus / COMPLETED)
    implied = fresh / "implied-constraints"
    model_dir = implied / "models" / "m0000"
    statuses = {"completed": 1, "cpu-limit": 1}
    backends = {"z3": "z3-fixture", "cvc5": "cvc5-fixture"}
    model_status = write(implied / "run-status.json", {
        "total": 2, "completed": 2,
        "models": [{"id": "m0000", "path": source, "status": "completed", "returncode": 0,
                    "replay": {name: {"returncode": 0} for name in backends}},
                   {"id": "m0001", "path": str(corpus / LIMITED), "status": "cpu-limit",
                    "resources": {"exceeded": "cpu-limit"}, "discarded_obligations": 9}],
    })
    replay_counters = {"checked": 2, "mismatched": 0, "incomplete_run_errors": 0}
    evaluation = write(fresh / "evaluation.json", {
        "benchmarks": 2, "input_files": [str(corpus / key) for key in PROPERTIES],
        "configuration": {"benchmarks": str(corpus)},
        "runs": {"implied": {"models": 1, "scopes": 1, "candidates": 1, "counts": {"accepted": 1},
                             "reuse": {}, "outcomes": statuses, "effective_settings": {"replay_backends": list(backends)},
                             "replay": {name: replay_counters for name in backends}}},
    })
    write(model_dir / "results.json", {
        "frontend": {"pono": {"sha256": auditor.SHAS["rerun"]}},
        "models": [{"id": "m0000", "path": source, "sha256": manifest[COMPLETED]["sha256"],
                    "scopes": [{"name": "property:11", "property_id": 11, "hypothesis_result": "sat"}]}],
        "summaries": [{"property_id": 11, "search": {"complete": True, "validation_complete": True}}],
        "records": [{"id": "m0000-00001", "model_id": "m0000", "property_id": 11, "status": "accepted",
                     "solver_result": "unsat", "syntactically_same_as_hypothesis": False}],
        "errors": [],
    })
    for backend, version in backends.items():
        write(model_dir / f"replay-{backend}.json", {
            "backend": backend, "solver_version": version, **replay_counters,
            "solver_options": {"tlimit-per" if backend == "cvc5" else "timeout": 5000},
            "checks": [{"id": "m0000:property:11:hypothesis", "kind": "hypothesis", "expected": "sat", "status": "sat",
                        "matches": True},
                       {"id": "m0000-00001", "kind": "implication", "expected": "unsat", "status": "unsat",
                        "matches": True}],
        })
    for filename in ("results.json", "replay-z3.json", "replay-cvc5.json"):
        (implied / filename).write_text("Full-suite aggregate deliberately unreadable")
    generate_trials(parent, "parent", manifest)
    trials = generate_trials(run, "rerun", manifest, extraction_status_sha256=model_status,
                             evaluation_sha256=evaluation, benchmark_root=str(corpus),
                             z3_solver=backends["z3"], cvc5=backends["cvc5"])
    return run, parent, fresh, trials


def execute(receipts):
    run, parent, fresh, _ = receipts
    status = auditor.main(["--run", str(run), "--extraction", str(fresh), "--parent", str(parent)])
    return status, json.loads((run / "audit.json").read_text()), (run / "audit.md").read_text()


def test_clean_audit_preserves_limits_and_zero_denominator(receipts):
    status, audit, markdown = execute(receipts)
    assert status == 0
    assert audit["evidence_issues"] == {}
    assert audit["parent"]["tool_error_invocations"] == 4
    assert audit["rerun"]["agreement"]["ind"]["both_definite"] == 0
    assert audit["rerun"]["agreement"]["ind"]["agreement_fraction"] is None
    assert audit["constraints"]["properties"]["resource_limit_fallback"] == 1
    assert audit["cross_version"]["transitions"]["unsat"]["unresolved"] == 1
    assert audit["cross_version"]["definite_flips"] == []
    assert "0 / 0 (unavailable)" in markdown
    assert "error, error, error, error | timeout | sat, sat, sat, sat" in markdown


def test_audit_checks_full_coverage_and_pools_verdicts(receipts):
    run, _, _, trials = receipts
    trials.pop(1)
    trials[0]["baseline_first"] = False
    trials[0]["timeout_seconds"] = 10
    trials[3]["constrained"] = outcome("unsat")
    trials[-1]["baseline"] = outcome("sat")
    trials[-1]["constrained"] = outcome("error")
    trials.append(trials[-1].copy())
    rows(run, trials)
    status, audit, _ = execute(receipts)
    assert status == 1
    assert audit["rerun"]["coverage"]["missing_trial_keys"] == 1
    assert audit["rerun"]["tool_error_invocations"] == 2
    assert audit["evidence_issue_counts"]["duplicate_trial"] == 1
    assert audit["evidence_issue_counts"]["trial_order"] == 1
    assert audit["evidence_issue_counts"]["trial_setting"] == 1
    (conflict,) = audit["rerun"]["definite_conflicts"]
    assert set(conflict["witnesses"]) == {"sat", "unsat"}
    assert {witness["engine"] for witness in conflict["witnesses"].values()} == {"ic3ia", "ind"}
    assert audit["rerun"]["agreement"]["all"]["disagree"] == 0
    (flip,) = audit["cross_version"]["definite_flips"]
    assert flip["model"] == LIMITED


def test_audit_detects_partial_replay_failure_and_nonempty_fallback(receipts):
    run, _, fresh, trials = receipts
    model_dir = fresh / "implied-constraints/models/m0000"
    path = model_dir / "results.json"
    report = json.loads(path.read_text())
    report["summaries"][0]["search"]["validation_complete"] = False
    write(path, report)
    path = model_dir / "replay-cvc5.json"
    replay = json.loads(path.read_text())
    replay["checks"][1].update(status="unknown", matches=False)
    replay["mismatched"] = 1
    write(path, replay)
    for row in trials:
        if row["model"] == LIMITED:
            row["constraints_unsupported"] = 1
    rows(run, trials)
    status, audit, _ = execute(receipts)
    assert status == 1
    assert audit["extraction"]["counts"]["partial_models"] == 1
    assert audit["extraction"]["counts"]["models_with_replay_failure"] == 1
    assert audit["extraction"]["replay"]["cvc5"]["outcomes"]["unknown"] == 1
    assert audit["evidence_issue_counts"]["nonempty_fallback"] == 8
    assert audit["constraints"]["unsupported_constraints"] == 1


def test_audit_reports_unwritable_receipts(tmp_path):
    assert auditor.main(["--run", str(tmp_path / "missing"), "--extraction", str(tmp_path),
                         "--parent", str(tmp_path)]) == 2
