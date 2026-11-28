"""Preflight historical and fresh extraction evidence against the pinned corpus."""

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


def _store(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


@pytest.fixture
def fresh_suite(tmp_path):
    benchmarks = tmp_path / "corpus"
    benchmarks.mkdir()
    extraction = tmp_path / "evaluation"
    method = extraction / "implied-constraints"
    manifest = tmp_path / "manifest.json"
    files = {}
    for key, bad_ids in (("z-completed.btor2", [3, 4]), ("b-limited.btor2", [3, 4]), ("a-failed.btor2", [3])):
        data = b"1 sort bitvec 1\n2 state 1 flag\n3 bad 2\n"
        if len(bad_ids) > 1:
            data += b"4 bad -2\n"
        (benchmarks / key).write_bytes(data)
        files[key] = {"bad_ids": bad_ids, "sha256": hashlib.sha256(data).hexdigest()}
    _store(manifest, {"schema_version": 1, "models": files})
    sources = [str(path) for path in sorted(benchmarks.glob("*.btor2"))]
    outcomes = {"failed": 1, "cpu-limit": 1, "completed": 1}
    settings = {"scopes": ["property"], "budget_policy": "unlimited", "replay_backends": ["z3", "cvc5"]}
    _store(extraction / "evaluation.json", {
        "configuration": {"benchmarks": str(benchmarks), "skip_cvc5": False},
        "benchmarks": len(sources), "input_files": sources,
        "runs": {"implied": {"method": "implied", "output_directory": "implied-constraints",
                             "status": "failed", "outcomes": outcomes, "effective_settings": settings,
                             "replay": {"z3": {}, "cvc5": {}}}},
    })
    directory = method / "models/m0002"
    source = sources[-1]
    _store(method / "run-status.json", {
        "status": "failed", "total": 3, "completed": 3,
        "started_utc": "2026-11-28T00:00:00+00:00", "elapsed_seconds": 10,
        "models": [
            {"id": "m0000", "path": sources[0], "status": "failed"},
            {"id": "m0001", "path": sources[1], "status": "cpu-limit",
             "resources": {"exceeded": "cpu-limit"}},
            {"id": "m0002", "path": source, "status": "completed", "returncode": 0,
             "command": ["python", "-m", "btor2sieve", "batch", source, "--out", str(directory)],
             "resources": {"exceeded": None},
             "replay": {backend: {"returncode": 0} for backend in settings["replay_backends"]}},
        ],
    })
    (directory / "obligations").mkdir(parents=True)

    def obligation(name, content):
        relative = f"obligations/{name}.smt2"
        (directory / relative).write_bytes(content)
        return {"obligation": relative, "sha256": hashlib.sha256(content).hexdigest()}

    scopes = [
        {"name": f"property:{prop}", "property_id": prop, "hypothesis_result": "sat",
         **obligation(f"hypothesis-{prop}", b"(check-sat)\n")}
        for prop in [3, 4]
    ]
    base = {"id": "m0000-00001", "model_id": "m0000", "model": source,
            "scope": "property:3", "property_id": 3, "status": "accepted",
            "expression": "true", "reuse_from": None, "syntactically_same_as_hypothesis": False,
            "solver_result": "unsat", "hypothesis_result": "sat",
            **obligation("fact-3", b"(assert (not true))\n(check-sat)\n")}
    reused = dict(base, id="m0000-00003", scope="property:4", property_id=4, reuse_from="property:3",
                  **obligation("fact-4", b"(assert (not true))\n(check-sat)\n"))
    _store(directory / "results.json", {
        "schema_version": 1, "created_utc": "2026-11-28T00:00:01+00:00",
        "configuration": {"method": "implied", "scopes": ["property"], "property_id": None,
                          "budget_policy": "unlimited"},
        "models": [{"id": "m0000", "path": source, "sha256": files["z-completed.btor2"]["sha256"],
                    "scopes": scopes}],
        "records": [base, dict(base, id="m0000-00002", status="rejected"), reused], "errors": [],
    })
    # Both unfinished outcomes still contribute properties. A malformed partial
    # report deliberately stands in for an unusable worker result.
    _store(method / "models/m0000/results.json", {"records": [base]})
    checks = [
        {"id": identifier, "kind": kind, "expected": verdict, "status": verdict, "matches": True}
        for identifier, kind, verdict in (
            ("m0000-00001", "implication", "unsat"),
            ("m0000-00003", "implication", "unsat"),
            ("m0000:property:3:hypothesis", "hypothesis", "sat"),
            ("m0000:property:4:hypothesis", "hypothesis", "sat"),
        )
    ]
    for backend in settings["replay_backends"]:
        _store(directory / f"replay-{backend}.json",
               {"backend": backend, "checked": len(checks), "mismatched": 0,
                "incomplete_run_errors": 0, "checks": checks})
    return manifest, benchmarks, extraction, directory


def _fresh(suite, *, evidence_errors=None):
    manifest, benchmarks, extraction, _ = suite
    return inputs.iter_fresh_models(manifest, benchmark_root=benchmarks, extraction_root=extraction,
                                    evidence_errors=evidence_errors)


def test_loads_fresh_proven_records_and_preserves_all_fallback_properties(fresh_suite):
    completed, limited, failed = _fresh(fresh_suite)
    key, path, report, status = completed
    assert (key, path.name, status) == ("z-completed.btor2", "z-completed.btor2", "completed")
    assert report["models"][0]["id"] == "m0002"
    assert report["models"][0]["scopes"] == [{"property_id": 3}, {"property_id": 4}]
    assert [(row["id"], row["model_id"], row["property_id"], row["reuse_from"])
            for row in report["records"]] == [
                ("m0002-00001", "m0002", 3, None), ("m0002-00003", "m0002", 4, "property:3"),
            ]
    for entry, expected_status, bad_ids in ((limited, "cpu-limit", [3, 4]), (failed, "failed", [3])):
        assert entry[3] == expected_status
        assert entry[2]["records"] == []
        assert entry[2]["models"][0]["scopes"] == [{"property_id": prop} for prop in bad_ids]


@pytest.mark.parametrize("damage, message", [
    ("input-inventory", "evaluation input inventory differs"),
    ("receipt-inventory", "receipt inventory differs"),
    ("receipt-outcome", "receipt outcomes differ"),
    ("receipt-limit", "resource-limit receipt differs"),
    ("worker-output-path", "Invalid completed fresh extraction receipt"),
    ("bad-order", "BTOR2 bad directives differ"),
    ("source-bytes", "SHA-256 mismatch"),
])
def test_preflights_all_fresh_corpus_and_receipts(fresh_suite, damage, message):
    manifest, benchmarks, extraction, _ = fresh_suite
    if damage == "source-bytes":
        (benchmarks / "a-failed.btor2").write_bytes(b"changed")
    else:
        path = extraction / "implied-constraints/run-status.json"
        if damage == "input-inventory":
            path = extraction / "evaluation.json"
        elif damage == "bad-order":
            path = manifest
        document = json.loads(path.read_bytes())
        if damage == "input-inventory":
            document["input_files"][0] = document["input_files"][1]
        elif damage == "receipt-inventory":
            document["models"][1]["id"] = "m0000"
        elif damage == "receipt-outcome":
            document["models"][1]["status"] = "wall-limit"
        elif damage == "receipt-limit":
            document["models"][1]["resources"]["exceeded"] = None
        elif damage == "worker-output-path":
            document["models"][2]["command"][6] = "/old-workspace"
        else:
            document["models"]["b-limited.btor2"]["bad_ids"].reverse()
        _store(path, document)
    evidence_errors = {}
    with pytest.raises(ValueError, match=message):
        next(_fresh(fresh_suite, evidence_errors=evidence_errors))
    assert evidence_errors == {}


@pytest.mark.parametrize("damage, message", [
    ("report-path", "report model ID, source path or SHA-256"),
    ("report-hash", "report model ID, source path or SHA-256"),
    ("report-scopes", "report property scopes differ"),
    ("stale-report", "report was produced outside the run"),
    ("accepted-source", "Invalid fresh accepted record"),
    ("accepted-scope", "Invalid fresh accepted record"),
    ("obligation", "obligation SHA-256 mismatch"),
    ("replay-scope", "replay checks differ"),
    ("replay-verdict", "replay failed"),
])
def test_rejects_unverified_completed_model_evidence(fresh_suite, damage, message):
    _, _, _, directory = fresh_suite
    if damage == "obligation":
        (directory / "obligations/fact-4.smt2").write_bytes(b"changed")
    else:
        path = directory / ("replay-cvc5.json" if damage.startswith("replay") else "results.json")
        document = json.loads(path.read_bytes())
        if damage == "report-path":
            document["models"][0]["path"] = "/unrelated/z-completed.btor2"
        elif damage == "report-hash":
            document["models"][0]["sha256"] = "0" * 64
        elif damage == "report-scopes":
            document["models"][0]["scopes"].pop()
        elif damage == "stale-report":
            document["created_utc"] = "2026-11-27T00:00:00+00:00"
        elif damage == "accepted-source":
            document["records"][0]["model"] = "/another-model.btor2"
        elif damage == "accepted-scope":
            document["records"][0]["property_id"] = 5
        elif damage == "replay-scope":
            document["checks"][0]["id"] = document["checks"][1]["id"]
        else:
            document["checks"][0]["status"] = "sat"
        _store(path, document)
    with pytest.raises(ValueError, match=message):
        next(_fresh(fresh_suite))


@pytest.mark.parametrize("file, diagnostic", [
    ("results.json", "FileNotFoundError"),
    ("replay-cvc5.json", "JSONDecodeError"),
])
def test_collects_broken_model_evidence_and_continues_with_all_properties(fresh_suite, file, diagnostic):
    _, benchmarks, extraction, directory = fresh_suite
    status_path = extraction / "implied-constraints/run-status.json"
    original_status = status_path.read_bytes()
    if file == "results.json":
        (directory / file).unlink()
    else:
        (directory / file).write_text("malformed")

    evidence_errors = {}
    completed, limited, failed = _fresh(fresh_suite, evidence_errors=evidence_errors)
    key, path, report, status = completed
    assert (key, path, status) == ("z-completed.btor2", benchmarks / "z-completed.btor2", "failed")
    assert report["models"][0]["id"] == "m0002"
    assert report["models"][0]["scopes"] == [{"property_id": 3}, {"property_id": 4}]
    assert report["records"] == []
    assert (limited[3], failed[3]) == ("cpu-limit", "failed")
    assert evidence_errors.keys() == {key}
    assert evidence_errors[key].startswith(diagnostic)
    assert status_path.read_bytes() == original_status
