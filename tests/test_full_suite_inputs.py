"""Preflight archived extraction evidence against a relocated BTOR2 corpus."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("full_suite_inputs", ROOT / "scripts/full_suite_inputs.py")
inputs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inputs)


@pytest.fixture
def archived_suite(tmp_path):
    benchmarks = tmp_path / "portable corpus"
    benchmarks.mkdir()
    archive = tmp_path / "portable archive"
    report = archive / "implied-constraints/results.json"
    report.parent.mkdir(parents=True)
    origin = "/old-machine/benchmarks"
    base = b"1 sort bitvec 1\n2 state 1 flag\n3 bad 2\n"
    models = {}
    for key, model_id, data, status, bad_ids in (
        ("completed.btor2", "m0000", base, "completed", [3]),
        ("limited.btor2", "m0001", base + b"4 bad -2\n", "cpu-limit", [3, 4]),
    ):
        (benchmarks / key).write_bytes(data)
        models[key] = dict(historical_id=model_id, sha256=hashlib.sha256(data).hexdigest(),
                           extraction_status=status, bad_ids=bad_ids)

    accepted = dict(id="r1", model_id="m0000", property_id=3, status="accepted",
                    expression="(= s_2 #b0)", reuse_from=None, syntactically_same_as_hypothesis=False)
    history = {
        "configuration": {"method": "implied", "budget_policy": "unlimited", "scopes": ["property"]},
        "models": [{"id": "m0000", "path": origin + "/completed.btor2",
                    "sha256": models["completed.btor2"]["sha256"], "scopes": [{"property_id": 3}]}],
        "records": [accepted, dict(accepted, id="r2", status="rejected")],
        "errors": [{"model": origin + "/limited.btor2", "resource_limit": "cpu-limit"}],
    }
    report.write_text(json.dumps(history))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 1,
        "historical_extraction": {"report": str(report.relative_to(archive)),
                                  "sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
                                  "benchmark_root_at_extraction": origin},
        "models": models,
    }))
    return manifest, benchmarks, archive


def test_loads_relocated_accepted_and_all_cpu_limited_properties(archived_suite):
    manifest, benchmarks, history = archived_suite
    completed, limited = inputs.iter_models(manifest, benchmark_root=benchmarks, history_root=history)
    key, path, report, status = completed
    assert (key, path, status) == ("completed.btor2", benchmarks / key, "completed")
    assert report["models"][0]["path"] == str(path)
    assert [record["id"] for record in report["records"]] == ["r1"]

    key, path, report, status = limited
    assert (key, path, status) == ("limited.btor2", benchmarks / key, "cpu-limit")
    assert report["models"][0]["scopes"] == [{"property_id": 3}, {"property_id": 4}]
    assert report["records"] == []


@pytest.mark.parametrize("damage, message", [
    ("model", "SHA-256 mismatch.*limited.btor2"),
    ("archive", "SHA-256 mismatch.*results.json"),
    ("extra", "On-disk corpus.*1 extra"),
])
def test_preflights_entire_suite_before_yielding(archived_suite, damage, message):
    manifest, benchmarks, history = archived_suite
    if damage == "model":
        target = benchmarks / "limited.btor2"
    elif damage == "archive":
        target = history / "implied-constraints/results.json"
    else:
        target = benchmarks / "extra.btor2"
    with target.open("a") as stream:
        stream.write("\n")

    with pytest.raises(ValueError, match=message):
        next(inputs.iter_models(manifest, benchmark_root=benchmarks, history_root=history))


def test_checks_historical_scope_ids_against_model(archived_suite):
    manifest, benchmarks, history = archived_suite
    content = json.loads(manifest.read_bytes())
    provenance = content["historical_extraction"]
    path = history / provenance["report"]
    report = json.loads(path.read_bytes())
    report["models"][0]["scopes"] = [{"property_id": 2}]
    path.write_text(json.dumps(report))
    provenance["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(content))

    with pytest.raises(ValueError, match="Historical property scopes differ"):
        next(inputs.iter_models(manifest, benchmark_root=benchmarks, history_root=history))
