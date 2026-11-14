"""Evidence bundling preserves hashes and leaves the original report untouched."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("package_evidence", Path(__file__).resolve().parents[1] / "scripts/package_evidence.py")
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


def source_run(tmp_path):
    source = tmp_path / "source"
    evidence = source / "implied-constraints"
    evidence.mkdir(parents=True)
    model = tmp_path / "model.btor2"
    model.write_text("1 sort bitvec 1\n2 state 1 x\n3 bad 2\n")
    obligation = evidence / "check.smt2"
    obligation.write_text("(assert false)\n(check-sat)\n")
    query = {"obligation": "check.smt2", "sha256": bundle.digest(obligation)}
    report = {"models": [{"id": "m0", "path": str(model), "sha256": bundle.digest(model),
                          "scopes": [query]}],
              "records": [{"id": "c0", "model": str(model), "status": "accepted", **query},
                          {"id": "c1", "model": str(model), "status": "rejected", **query}],
              "summaries": [{"model": str(model), "accepted": 1, "rejected": 1}]}
    (evidence / "results.json").write_text(json.dumps(report))
    for name in ("evaluation.json", "comparison.csv", "run-status.json", "implied-constraints/summary.csv",
                 "implied-constraints/families.csv", "implied-constraints/replay-z3.json"):
        (source / name).write_text("{}")
    return source, evidence


def test_accepted_bundle_is_portable_without_optional_cvc5(tmp_path):
    source, evidence = source_run(tmp_path)
    original = (evidence / "results.json").read_bytes()
    output = tmp_path / "bundle"
    manifest = bundle.package(source, output)
    report = json.loads((output / "accepted-evidence/results.json").read_text())
    assert len(report["records"]) == 1
    assert report["models"][0]["path"] == report["records"][0]["model"] == report["summaries"][0]["model"]
    for item in manifest["files"]:
        assert hashlib.sha256((output / item["path"]).read_bytes()).hexdigest() == item["sha256"]
    assert (evidence / "results.json").read_bytes() == original


def test_tampered_obligation_is_refused(tmp_path):
    source, evidence = source_run(tmp_path)
    (evidence / "check.smt2").write_text("tampered")
    with pytest.raises(ValueError, match="Invalid evidence"):
        bundle.package(source, tmp_path / "bundle")
