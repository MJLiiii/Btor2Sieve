#!/usr/bin/env python3
"""Make a portable accepted-only evidence bundle without changing the source run."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def package(source: Path, destination: Path) -> dict:
    source = source.resolve()
    report_path = source / "implied-constraints/results.json"
    report = json.loads(report_path.read_text())
    destination.mkdir(parents=True, exist_ok=False)
    evidence = destination / "accepted-evidence"
    evidence.mkdir()
    selected = [r for r in report["records"] if r["status"] == "accepted"]
    obligations = [o for r in selected for o in r.get("obligations", [r])]
    obligations += [s for m in report["models"] for s in m["scopes"]]
    for row in obligations:
        original = (report_path.parent / row["obligation"]).resolve()
        if not original.is_relative_to(report_path.parent) or digest(original) != row["sha256"]:
            raise ValueError(f"Invalid evidence path or hash: {row['obligation']}")
        target = evidence / row["obligation"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)
    inputs, paths = [], {}
    for model in report["models"]:
        original = Path(model["path"])
        if digest(original) != model["sha256"]:
            raise ValueError(f"Changed input: {original}")
        target = evidence / "inputs" / f"{model['id']}.btor2"
        target.parent.mkdir(exist_ok=True)
        shutil.copy2(original, target)
        inputs.append({"id": model["id"], "original_path": model["path"],
                       "bundled_path": str(target.relative_to(evidence)), "sha256": model["sha256"]})
        paths[model["path"]] = str(target.relative_to(evidence))
        model["path"] = str(target.relative_to(evidence))
    for row in [*selected, *report.get("summaries", [])]:
        if row.get("model") in paths:
            row["model"] = paths[row["model"]]
    report["records"] = selected
    report["evidence_selection"] = {
        "records": "accepted ordinary and reuse records only; summaries retain original counts",
        "source_results_sha256": digest(report_path), "source": str(report_path),
        "note": "Historical source revision is not recorded; do not attribute these results to current HEAD.",
    }
    (evidence / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    copied = ["evaluation.json", "comparison.csv", "run-status.json",
              "implied-constraints/summary.csv", "implied-constraints/families.csv"]
    copied.extend(f"implied-constraints/replay-{backend}.json" for backend in ("z3", "cvc5")
                  if (source / f"implied-constraints/replay-{backend}.json").is_file())
    for relative in copied:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    log = source.with_suffix(".log")
    if log.is_file():
        shutil.copy2(log, destination / "original-run.log")
    manifest = {"source": str(source), "source_results_sha256": digest(report_path),
                "accepted_records": len(selected), "obligations": len(obligations), "inputs": inputs,
                "files": [{"path": str(p.relative_to(destination)), "sha256": digest(p)}
                          for p in sorted(destination.rglob("*")) if p.is_file()]}
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = package(args.source, args.out)
    print(json.dumps({k: result[k] for k in ("accepted_records", "obligations", "source_results_sha256")}))
