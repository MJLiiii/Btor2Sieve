"""Exercise the actual hourly experiment entry point on two small safety properties."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys


def test_end_to_end_single_property_inputs_and_receipts(tmp_path):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    original = (Path(__file__).resolve().parents[1] / "examples/counter.btor2").read_bytes()
    (corpus / "counter.btor2").write_bytes(original)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema_version": 1, "models": {"counter.btor2": {
        "sha256": sha256(original).hexdigest(), "bad_ids": [11, 14]}}}))
    out, scratch = tmp_path / "results", tmp_path / "scratch"
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.run_end_to_end", "--benchmarks", str(corpus),
         "--manifest", str(manifest), "--out", str(out), "--scratch", str(scratch),
         "--workers", "1", "--tool-wall-seconds", "3600"],
        text=True, capture_output=True, timeout=90)
    report = out / "end_to_end_summary.json"
    assert proc.returncode == 0, (json.loads(report.read_bytes()).get("issues", [])[:2]
                                  if report.is_file() else proc.stdout + proc.stderr)
    protocol = json.loads((out / "protocol.json").read_bytes())
    assert protocol["tool_wall_seconds"] == 3600 and protocol["shared_extraction"] is False
    rows = [json.loads(line) for line in (out / "verification-trials.jsonl").read_text().splitlines()]
    assert len(rows) == 16
    for row in rows:
        property_id = row["property_id"]
        path = scratch / "inputs/m0000" / f"bad-{property_id}.btor2"
        expected = b"".join(line for line in original.splitlines(keepends=True)
                            if b" bad " not in line or int(line.split()[0]) == property_id)
        assert path.read_bytes() == expected
        assert row["input_sha256"] == sha256(expected).hexdigest()
        assert row["baseline"]["verdict"] == row["constrained"]["verdict"] == "sat"
        evidence = row["constrained"]["evidence"]
        assert evidence["input_sha256"] == row["input_sha256"]
        assert evidence["property_id"] == property_id
        assert all(evidence["replay"][s]["status"] == "passed" for s in ("z3", "cvc5"))
        assert (Path(row["constrained"]["evidence_directory"]) / "results.json").is_file()



def _side(verdict):
    if verdict == "timeout":
        return dict(verdict="timeout", seconds=3600.0, returncode=None, detail="deadline",
                    stage="execution", phase="solving")
    return dict(verdict=verdict, seconds=1.0, returncode=0, detail=None, stage="execution", phase="solving")


def _run_case(tmp_path, monkeypatch, outcomes):
    """Run measure_case with a fake measure; outcomes maps engine -> (baseline, constrained)."""
    import multiprocessing
    from scripts import run_end_to_end, run_full_suite

    calls = []

    def fake_measure(case, engine, repetition, baseline_first, pono, timeout, workspace, evidence_root):
        calls.append((engine, repetition))
        baseline, constrained = outcomes[engine]
        return dict(model=case.model, property_id=case.property_id, input_sha256=case.digest,
                    engine=engine, repetition=repetition, baseline_first=baseline_first,
                    timeout_seconds=timeout, bound=run_end_to_end.BOUND, cpu=0,
                    baseline=_side(baseline), constrained=dict(_side(constrained), evidence=None))

    monkeypatch.setattr(run_end_to_end, "measure", fake_measure)
    monkeypatch.setattr(run_full_suite, "paired_progress", multiprocessing.Value("i", 0))
    case = run_end_to_end.Case("m.btor2", 3, tmp_path / "bad-3.btor2", "a" * 64)
    trial_file = run_end_to_end.measure_case(case, tmp_path / "case", tmp_path, "pono", 3600)
    rows = [json.loads(line) for line in trial_file.read_text().splitlines()]
    return calls, rows, run_full_suite.paired_progress.value


def test_paired_timeout_in_first_repetition_skips_later_repetitions(tmp_path, monkeypatch):
    calls, rows, progress = _run_case(tmp_path, monkeypatch,
                                      {"ic3ia": ("timeout", "timeout"), "ind": ("sat", "sat")})
    assert calls == [("ic3ia", 1), *(("ind", rep) for rep in (1, 2, 3, 4))]
    assert progress == len(rows) == 8
    skipped = [row for row in rows if "skipped" in row]
    assert [(row["engine"], row["repetition"]) for row in skipped] == [("ic3ia", 2), ("ic3ia", 3), ("ic3ia", 4)]
    assert [row["baseline_first"] for row in skipped] == [False, False, True]
    for row in skipped:
        assert row["skipped"] == {"reason": "paired_unsolved", "source_repetition": 1}
        assert row["baseline"]["stage"] == row["constrained"]["stage"] == "skipped"
        assert row["baseline"]["seconds"] is None and row["constrained"]["evidence"] is None


def test_one_sided_timeout_runs_every_repetition(tmp_path, monkeypatch):
    calls, rows, _ = _run_case(tmp_path, monkeypatch,
                               {"ic3ia": ("timeout", "sat"), "ind": ("unsat", "timeout")})
    assert len(calls) == len(rows) == 8 and not any("skipped" in row for row in rows)


def _study(tmp_path, out, scratch, *extra):
    corpus = tmp_path / "corpus"
    if not corpus.exists():
        corpus.mkdir()
        original = (Path(__file__).resolve().parents[1] / "examples/counter.btor2").read_bytes()
        (corpus / "counter.btor2").write_bytes(original)
        (tmp_path / "manifest.json").write_text(json.dumps({"schema_version": 1, "models": {"counter.btor2": {
            "sha256": sha256(original).hexdigest(), "bad_ids": [11, 14]}}}))
    return subprocess.run(
        [sys.executable, "-m", "scripts.run_end_to_end", "--benchmarks", str(corpus),
         "--manifest", str(tmp_path / "manifest.json"), "--out", str(out), "--scratch", str(scratch),
         "--workers", "1", "--tool-wall-seconds", "3600", *extra],
        text=True, capture_output=True, timeout=90)


def test_rerun_resumes_finished_cases_and_remeasures_interrupted_ones(tmp_path):
    out = tmp_path / "study"
    first = _study(tmp_path, out, tmp_path / "scratch1")
    assert first.returncode == 0, first.stdout + first.stderr
    case = out / "cases/m0000/bad-14/trials.jsonl"
    kept = (out / "cases/m0000/bad-11/trials.jsonl").read_bytes()
    case.write_text(case.read_text().splitlines()[0] + "\n")  # As if killed after one pair.

    second = _study(tmp_path, out, tmp_path / "scratch2")
    assert second.returncode == 0, second.stdout + second.stderr
    assert "1 of 2 properties already measured, 1 to run" in second.stdout
    assert (out / "cases/m0000/bad-11/trials.jsonl").read_bytes() == kept
    assert len(case.read_text().splitlines()) == 8
    assert len(list((out / "interrupted").rglob("trials.jsonl"))) == 1
    assert len((out / "verification-trials.jsonl").read_text().splitlines()) == 16
    assert json.loads((out / "protocol.json").read_bytes())["runs"] == [None, None]


def test_rerun_refuses_a_study_with_a_different_protocol(tmp_path):
    out = tmp_path / "study"
    assert _study(tmp_path, out, tmp_path / "scratch1").returncode == 0
    other = _study(tmp_path, out, tmp_path / "scratch2", "--workers", "2")
    assert other.returncode != 0 and "different protocol" in other.stderr


def test_paired_oom_and_timeout_also_skips_and_reports_rows(tmp_path, monkeypatch, capsys):
    calls, rows, _ = _run_case(tmp_path, monkeypatch, {"ic3ia": ("oom", "timeout"), "ind": ("oom", "sat")})
    assert calls == [("ic3ia", 1), *(("ind", rep) for rep in (1, 2, 3, 4))]
    skipped = [row for row in rows if "skipped" in row]
    assert {(row["baseline"]["verdict"], row["constrained"]["verdict"]) for row in skipped} == {("oom", "timeout")}
    reported = [json.loads(line.split("::orx:: ", 1)[1]) for line in capsys.readouterr().out.splitlines()
                if line.startswith("::orx::") and '"row"' in line]
    assert len(reported) == 8 and reported[1]["m"]["constrained_stage"] == "skipped"
    assert "baseline_s" not in reported[1]["m"] and reported[0]["m"]["baseline_s"] == 1.0


def test_heartbeat_reports_active_workers_and_running_counts(tmp_path, capsys):
    import time
    from scripts import run_end_to_end
    out, active = tmp_path / "study", tmp_path / "study/active"
    (out / "cases/m0000/bad-3").mkdir(parents=True)
    active.mkdir()
    rows = [dict(baseline=_side("sat"), constrained=dict(_side("unsat"), stage="fallback")),
            dict(baseline=_side("oom"), constrained=_side("timeout")),
            dict(skipped={}, baseline=dict(_side("oom"), stage="skipped"), constrained=_side("timeout"))]
    (out / "cases/m0000/bad-3/trials.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "{partial")
    (active / "worker-1.json").write_text(json.dumps(dict(model="m.btor2", property_id=3, engine="ind",
                                                          repetition=1, started=time.time() - 600)))
    run_end_to_end.heartbeat(out, active)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("Heartbeat: 1 active (m.btor2#3 ind rep 1 for 10 min)")
    m = json.loads(lines[1].split("::orx:: ", 1)[1])["m"]
    assert m == dict(baseline_solved=1, constrained_solved=1, constrained_fallbacks=1, oom_sides=1,
                     skipped_pairs=1, measured_pairs=2, active_workers=1, longest_active_minutes=10.0)
