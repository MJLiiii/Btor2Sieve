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
