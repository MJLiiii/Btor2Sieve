"""The benchmark index preserves missing results and execution evidence."""

from copy import deepcopy
from html.parser import HTMLParser
import importlib.util
import json
from pathlib import Path

from btor2sieve.web.parallel import render_parallel_index


class ModelRows(HTMLParser):
    def __init__(self, document):
        super().__init__()
        self.rows = []
        self.current = None
        self.cell = None
        self.feed(document)

    def handle_starttag(self, tag, attrs):
        if tag == "tr" and "model-result" in dict(attrs).get("class", "").split():
            self.current = []
        elif tag in ("td", "th") and self.current is not None:
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.current.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.current is not None:
            self.rows.append(self.current)
            self.current = None


def run_data():
    return {
        "status": "failed", "models": 2, "jobs": 3, "candidates": 12,
        "parallel_wall_seconds": 4.5, "counts": {"accepted": 7, "unknown": 5},
        "reuse": {"accepted": 2}, "replay": {"z3": {}}, "errors": [],
    }


LIMITS = {"memory_limit_mib": 128, "cpu_limit_s": 30, "wall_limit_s": 60}


def test_index_groups_scopes_by_full_path_and_preserves_missing_results():
    run = run_data()
    receipts = [
        {"id": "m0000", "path": "left/shared.btor2", "status": "completed",
         "resources": {"wall_seconds": 1.25, "cpu_seconds": 0.5, "peak_memory_bytes": 3 << 20},
         "replay": {"z3": {"returncode": 0}}},
        {"id": "m0001", "path": "right/shared.btor2", "status": "failed",
         "resources": None, "replay": {"z3": {"returncode": 1}}},
        {"id": "m0002", "path": "big.btor2", "status": "cpu-limit",
         "resources": {"cpu_seconds": 30.1}, "replay": {}},
    ]
    summaries = [
        {"model": "left/shared.btor2", "scope": "property:1", "candidates": 3, "accepted": 2},
        {"model": "left/shared.btor2", "scope": "property:2", "candidates": 7, "accepted": 4},
        {"model": "right/shared.btor2", "candidates": 2, "accepted": 1},
        {"model": "big.btor2"},
    ]
    before = deepcopy((run, receipts, summaries))
    document = render_parallel_index(run, summaries, receipts, LIMITS,
                                     {"m0000": "models/m0000/report.html"})
    rows = ModelRows(document).rows

    assert "left/shared.btor2" in rows[0][0]
    assert "right/shared.btor2" in rows[1][0]
    assert rows[0][1:] == ["completed", "10", "6", "1.250", "0.500", "3.0", "z3: Passed"]
    assert rows[1][1:] == ["failed", "2", "1", "—", "—", "—", "z3: Failed"]
    assert rows[2][1:] == ["cpu-limit", "—", "—", "—", "30.100", "—", "z3: Not run"]
    assert 'href="models/m0000/report.html"' in document
    assert 'id="model-m0000"' in document
    assert 'href="models/m0001/report.html"' not in document
    assert 'href="models/m0002/report.html"' not in document
    assert 'href="run-status.json"' in document
    assert "Constraint verdicts:" in document and "Execution outcomes:" in document
    assert (run, receipts, summaries) == before


def test_index_distinguishes_zero_measurements_and_cancelled_models():
    receipts = [
        {"id": "m0000", "path": "empty.btor2", "status": "completed",
         "resources": {"wall_seconds": 0, "cpu_seconds": 0, "peak_memory_bytes": 0}},
        {"id": "m0001", "path": "queued.btor2", "status": "cancelled"},
    ]
    document = render_parallel_index(run_data(), [
        {"model": "empty.btor2", "candidates": 0, "accepted": 0}], receipts, LIMITS, {})
    rows = ModelRows(document).rows
    assert rows[0][2:7] == ["0", "0", "0.000", "0.000", "0.0"]
    assert rows[1][1:7] == ["cancelled", "—", "—", "—", "—", "—"]


def test_index_escapes_paths_errors_and_replay_backend_names():
    run = run_data()
    run["errors"] = [{"model": "<img>", "error": "<script>alert(1)</script>"}]
    receipts = [{"id": "m0000", "path": 'dir/<model>&".btor2', "status": "failed",
                 "replay": {"<backend>": {"returncode": 1}}}]
    document = render_parallel_index(run, [], receipts, LIMITS, {})
    assert "<model>" not in document and "&lt;model&gt;" in document
    assert "<img>" not in document and "&lt;img&gt;" in document
    assert "<script>alert(1)</script>" not in document
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in document
    assert "<backend>" not in document and "&lt;backend&gt;: Failed" in document


def test_empty_index_is_readable_without_javascript():
    document = render_parallel_index({}, [], [], {}, {})
    assert "No models were recorded in this run." in document
    assert "No model outcomes recorded." in document
    assert ModelRows(document).rows == []
    assert '<script src=' not in document and '<link ' not in document
    assert 'name="color-scheme" content="light dark"' in document


def test_aggregate_index_links_only_existing_reports_and_does_not_read_records(tmp_path):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("parallel_evaluate", root / "scripts/parallel_evaluate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    aggregate = module._Aggregate.__new__(module._Aggregate)
    aggregate.out, aggregate.run, aggregate.limits = tmp_path, run_data(), LIMITS
    aggregate.rows = []
    aggregate.links = [
        {"id": "m0000", "path": "a.btor2", "status": "failed", "replay": {"z3": {"returncode": 0}}},
        {"id": "m0001", "path": "b.btor2", "status": "cpu-limit", "replay": {}},
    ]
    aggregate.replay_results = {"m0000": {"z3": {"returncode": 1}}}
    report = tmp_path / "models/m0000/report.html"
    report.parent.mkdir(parents=True)
    report.touch()
    # There is deliberately no combined results.json or child JSON to read.
    aggregate._write_index(2)
    document = (tmp_path / "report.html").read_text()
    assert 'href="models/m0000/report.html"' in document
    assert 'href="models/m0001/report.html"' not in document
    assert "z3: Failed" in document
    assert aggregate.links[0]["replay"]["z3"]["returncode"] == 0


def test_model_navigation_refresh_changes_only_existing_html(tmp_path):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("parallel_evaluate", root / "scripts/parallel_evaluate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    aggregate = module._Aggregate.__new__(module._Aggregate)
    aggregate.out = tmp_path / "saved-run/implied-constraints"
    aggregate.out.mkdir(parents=True)
    aggregate.links = [{"id": "m0007"}, {"id": "m0008"}, {"id": "m0009"}, {"id": "m0010"}]
    model = aggregate.out / "models/m0007"
    model.mkdir(parents=True)
    report = {
        "configuration": {"method": "implied"}, "summaries": [],
        "models": [{"id": "m0000", "path": "benchmarks/counter.btor2", "warnings": []}],
        "errors": [], "scope_definitions": {}, "trust_boundary": "Saved evidence",
        "tool": {"version": "test", "z3": "test"}, "created_utc": "2026-11-11T00:00:00Z",
        "duration_seconds": 0,
        "records": [{"id": "m0000-00001", "model": "benchmarks/counter.btor2",
                     "scope": "property:3", "family": "equality", "status": "accepted",
                     "expression": "(= s_1 #b0)", "origin": "implied:syntax", "source_nodes": [1],
                     "validation_seconds": 0.01, "reuse_from": None, "reason": None,
                     "counterexample": None, "obligation": "obligations/m0000-00001.smt2"}],
    }
    (model / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    (model / "summary.csv").write_text("model,accepted\ncounter.btor2,1\n")
    (model / "obligations").mkdir()
    (model / "obligations/m0000-00001.smt2").write_text("(check-sat)\n")
    (model / "report.html").write_text("existing report")
    for identity in ("m0008", "m0009", "m0010"):
        (aggregate.out / "models" / identity).mkdir()
    # Broken, incomplete, and absent worker results must retain their outcome.
    malformed = aggregate.out / "models/m0008"
    (malformed / "report.html").write_text("existing failed report")
    (malformed / "results.json").write_text("broken json")
    incomplete = aggregate.out / "models/m0009"
    (incomplete / "report.html").write_text("existing incomplete report")
    (incomplete / "results.json").write_text('{"summaries": []}')
    absent = aggregate.out / "models/m0010"
    (absent / "results.json").write_text(json.dumps(report))
    before = {path: path.read_bytes() for path in aggregate.out.rglob("*")
              if path.is_file() and path.name != "report.html"}

    # Until an overview exists, adding a back link would create a dead end.
    aggregate._refresh_model_reports()
    assert (model / "report.html").read_text() == "existing report"
    (aggregate.out / "report.html").write_text('<tr id="model-m0007"></tr>')
    aggregate._refresh_model_reports()

    document = (model / "report.html").read_text()
    assert 'href="../../report.html#model-m0007"' in document
    assert "saved-run" in document
    assert 'href="obligations/m0000-00001.smt2"' in document
    assert 'href="models/m0007/obligations/' not in document
    assert (malformed / "report.html").read_text() == "existing failed report"
    assert (incomplete / "report.html").read_text() == "existing incomplete report"
    assert not (absent / "report.html").exists()
    assert {path: path.read_bytes() for path in before} == before
