"""Run the three-arm invariant study end to end on two small models, then resume it."""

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
        [sys.executable, "-m", "scripts.run_invariant_study", "--benchmarks", str(corpus),
         "--manifest", str(tmp_path / "manifest.json"), "--out", str(out), "--scratch", str(scratch),
         "--workers", "1", "--timeout", "10", *extra],
        text=True, capture_output=True, timeout=600, cwd=DATA)


def test_three_arms_inject_replayed_invariants_and_agree(tmp_path):
    out = tmp_path / "study"
    proc = _study(tmp_path, out, tmp_path / "scratch1")
    summary_path = out / "invariant_summary.json"
    assert proc.returncode == 0, (json.loads(summary_path.read_bytes())["issues"][:3]
                                  if summary_path.is_file() else proc.stdout[-2000:] + proc.stderr[-2000:])
    summary = json.loads(summary_path.read_bytes())
    assert summary["integrity_errors"] == 0 and summary["definite_verdict_conflicts"] == 0
    assert summary["preparation"]["induction"]["models_with_invariants"] >= 1
    rows = [json.loads(line) for line in (out / "verification-trials.jsonl").read_text().splitlines()]
    assert len(rows) == 3 * 8
    mod3 = [row for row in rows if row["model"] == "mod3.btor2"]
    assert {row["arms"][arm]["verdict"] for row in mod3 for arm in ("baseline", "induction", "both")} == {"unsat"}
    prepared = json.loads((out / "prepared" / "m0001" / "bad-14" / "prepared.json").read_bytes())
    assert prepared["counts"]["invariants_injected"] >= 1
    assert prepared["staged_sha256"]["induction"] != prepared["staged_sha256"]["baseline"]
    assert "invariant" in (out / "invariant_report.md").read_text()

    again = _study(tmp_path, out, tmp_path / "scratch2")
    assert again.returncode == 0, again.stderr[-2000:]
    assert "2 of 2 models already prepared" in again.stdout
    assert "3 of 3 properties already measured, 0 to run" in again.stdout
