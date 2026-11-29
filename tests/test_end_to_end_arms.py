"""Run the hourly three-arm study on two small models, resume it, and check its summary rules."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

DATA = Path(__file__).resolve().parents[1]


def _study(tmp_path, out, scratch, *extra):
    corpus = tmp_path / "corpus"
    if not corpus.exists():
        corpus.mkdir()
        models = {}
        for name, source, bads in (("counter.btor2", DATA / "examples/counter.btor2", [11, 14]),
                                   ("mod3.btor2", DATA / "tests/data/mod3_counter.btor2", [14])):
            raw = source.read_bytes()
            (corpus / name).write_bytes(raw)
            models[name] = {"sha256": sha256(raw).hexdigest(), "bad_ids": bads}
        (tmp_path / "manifest.json").write_text(json.dumps({"schema_version": 1, "models": models}))
    return subprocess.run(
        [sys.executable, "-m", "scripts.run_end_to_end_arms", "--benchmarks", str(corpus),
         "--manifest", str(tmp_path / "manifest.json"), "--out", str(out), "--scratch", str(scratch),
         "--workers", "1", "--tool-wall-seconds", "600", *extra],
        text=True, capture_output=True, timeout=900, cwd=DATA)


def test_treatments_extract_inside_the_hour_and_resume(tmp_path):
    out = tmp_path / "study"
    proc = _study(tmp_path, out, tmp_path / "scratch1")
    summary_path = out / "end_to_end_arms_summary.json"
    assert proc.returncode == 0, (json.loads(summary_path.read_bytes())["issues"][:3]
                                  if summary_path.is_file() else proc.stdout[-2000:] + proc.stderr[-2000:])
    summary = json.loads(summary_path.read_bytes())
    assert summary["integrity_errors"] == 0 and summary["definite_verdict_conflicts"] == 0
    assert summary["preparation"]["induction"]["properties_with_invariants"] >= 1
    rows = [json.loads(line) for line in (out / "verification-trials.jsonl").read_text().splitlines()]
    assert len(rows) == 3 * 8
    for row in rows:
        for arm in ("induction", "both"):
            result = row["arms"][arm]
            if result["stage"] == "execution":
                evidence = result["evidence"]
                assert evidence["arm"] == arm and evidence["input_sha256"] == row["input_sha256"]
                assert 0 <= evidence["preparation_seconds"] <= result["seconds"]
                assert (Path(result["evidence_directory"]) / "staged.btor2").is_file()
                assert (evidence["implied"] is None) == (arm == "induction")
    mod3 = [row for row in rows if row["model"] == "mod3.btor2"]
    assert {row["arms"][arm]["verdict"] for row in mod3 for arm in ("baseline", "induction", "both")} == {"unsat"}
    assert any(row["arms"]["induction"]["evidence"]["counts"]["invariants_injected"] >= 1 for row in mod3)
    report = (out / "end_to_end_arms_report.md").read_text()
    assert "solving only" in report

    again = _study(tmp_path, out, tmp_path / "scratch2")
    assert again.returncode == 0, again.stderr[-2000:]
    assert "3 of 3 properties already measured, 0 to run" in again.stdout


def _arm(verdict, seconds=1.0, stage="execution", arm="baseline", prepared=0.4):
    result = dict(verdict=verdict, seconds=seconds, returncode=0, detail=None, stage=stage, phase="solving")
    if arm != "baseline" and stage == "execution":
        result["evidence"] = dict(arm=arm, input_sha256="h", staged_sha256="s", preparation_seconds=prepared,
                                  counts=dict(invariants_injected=2, invariants_unsupported=0,
                                              implied_injected=0, implied_unsupported=0))
    if stage == "fallback":
        result["fallback"] = dict(reason="preparation_timeout")
    return result


def test_summary_accepts_fallbacks_and_separates_solving_time():
    from scripts.end_to_end_arms_summary import _summarize

    rows = []
    for rep in range(1, 5):
        rows.append(dict(model="m", property_id=1, input_sha256="h", engine="ind", repetition=rep,
                         timeout_seconds=3600, arms=dict(baseline=_arm("unsat", 10.0),
                                                         induction=_arm("unsat", 6.0, arm="induction", prepared=1.0),
                                                         both=_arm("unsat", 400.0, stage="fallback"))))
    summary = _summarize(rows, manifest={"m": [1]}, engines=["ind"], repetitions=4, timeout_seconds=3600,
                         skip_source=1, prepare_seconds=300)
    assert summary["integrity_errors"] == 0
    scope = summary["scopes"]["all"]
    assert scope["treatment_stages"]["both"] == {"preparation_timeout": 4}
    assert scope["vs_baseline"]["induction"]["geomean_time_ratio"] == 0.6
    assert abs(scope["vs_baseline_solving_only"]["induction"]["geomean_time_ratio"] - 0.5) < 1e-9
    assert scope["vs_baseline_solving_only"]["both"]["ratio_samples"] == 0
    assert summary["scopes"]["with_invariants"]["trials"] == 4


def test_summary_flags_conflicts_and_treatment_without_evidence():
    from scripts.end_to_end_arms_summary import _summarize

    bare = _arm("sat", arm="induction")
    del bare["evidence"]
    rows = [dict(model="m", property_id=1, input_sha256="h", engine="ind", repetition=rep, timeout_seconds=3600,
                 arms=dict(baseline=_arm("unsat"), induction=bare if rep == 1 else _arm("sat", arm="induction"),
                           both=_arm("unsat", arm="both"))) for rep in range(1, 5)]
    summary = _summarize(rows, manifest={"m": [1]}, engines=["ind"], repetitions=4, timeout_seconds=3600,
                         skip_source=1, prepare_seconds=300)
    codes = {issue["code"] for issue in summary["issues"]}
    assert {"invalid_evidence", "definite_verdict_conflict"} <= codes
    assert summary["integrity_errors"] >= 2
