"""Regenerate evidence, time the complete paired suite, and audit its results."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from btor2sieve.pono import pono_identity, sha256_file
from scripts.full_suite_inputs import DEFAULT_MANIFEST, checked_corpus


PONO_SHA256 = "8d1906b951033dfe07beecee48ced5d2674d4644870dc36b507229dcc1bd52cd"
MANIFEST_SHA256 = "82bed8c7a4a427d1bc264affc399b6316f4e58e157ff88289f7d2e08a33fe522"


def progress(phase, **fields):
    print("::orx::", json.dumps({"phase": phase, **fields}), flush=True)


def stage_corpus(source, target):
    if sha256_file(DEFAULT_MANIFEST) != MANIFEST_SHA256:
        raise ValueError("The full-suite manifest differs from the reference experiment")
    manifest = json.loads(DEFAULT_MANIFEST.read_bytes())
    paths = checked_corpus(manifest, source)
    for key, path in paths.items():
        copy = target / key
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
        if sha256_file(copy) != manifest["models"][key]["sha256"]:
            raise ValueError(f"Source changed while staging {key}")
    return len(paths)


def extract(corpus, output, count, pono_timeout):
    progress("extraction_replay", step=0, of=count, unit="models")
    command = [sys.executable, "-u", "scripts/evaluate.py", "--benchmarks", str(corpus),
               "--out", str(output), "--budget-policy", "unlimited", "--jobs", "auto",
               "--memory-limit-mib", "4096", "--cpu-limit-s", "300", "--wall-limit-s", "600",
               "--timeout-ms", "1000", "--pono-timeout", str(pono_timeout)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        for line in process.stdout:
            print(line, end="", flush=True)
            match = re.match(r"implied: (\d+)/(\d+) \S+ ", line)
            if match:
                finished = int(match[1])
                progress("extraction_replay", step=finished, of=count, unit="models",
                         m={"processed_models": finished})
        return process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmarks", type=Path, required=True)
    parser.add_argument("--parent", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--timeout", type=int, required=True)
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    if not (args.parent / "verification-trials.jsonl").is_file():
        parser.error("prior verification trials are missing")
    destination, scratch = args.out.resolve(), args.scratch.resolve()
    destination.mkdir(parents=True, exist_ok=False)
    scratch.mkdir(parents=True, exist_ok=False)
    corpus, extraction = scratch / "inputs", scratch / "extraction"
    verification = destination / "verification"
    pono = pono_identity("pono")
    if pono["sha256"] != PONO_SHA256:
        raise ValueError(f"Unexpected Pono executable: {pono}")
    models = stage_corpus(args.benchmarks, corpus)
    print(f"Validated {models} source models; pinned Pono {pono['version_output']} {pono['sha256']}", flush=True)
    progress("setup", step=1, of=1)
    receipt = {"run": os.environ.get("ORX_RUN_ID"), "commit": os.environ.get("ORX_COMMIT"),
               "pono": pono, "manifest_sha256": MANIFEST_SHA256, "models": models,
               "source": str(args.benchmarks.resolve()), "staged_inputs": str(corpus),
               "fresh_extraction": str(extraction), "parent": str(args.parent.resolve()),
               "timeout_seconds_per_invocation": args.timeout}
    def save():
        pending = destination / "rerun.json.tmp"
        pending.write_text(json.dumps(receipt, indent=2) + "\n")
        pending.replace(destination / "rerun.json")
    save()
    receipt["extraction_exit"] = extract(corpus, extraction, models, args.timeout)
    save()
    evaluation = json.loads((extraction / "evaluation.json").read_bytes())
    method = evaluation["runs"]["implied"]
    outcomes = method["outcomes"]
    if sum(outcomes.values()) != models:
        raise ValueError(f"Extraction receipts do not cover {models} models: {outcomes}")
    # Preserve compact public receipts. Per-model SMT obligations stay in the run snapshot.
    compact = destination / "extraction"
    compact.mkdir()
    for filename in ("evaluation.json", "comparison.csv"):
        shutil.copyfile(extraction / filename, compact / filename)
    shutil.copyfile(extraction / "implied-constraints/run-status.json", compact / "model-status.json")
    print("Extraction outcomes", json.dumps(outcomes), "replay",
          json.dumps(method["replay"]), flush=True)
    # The audit records incomplete or failed extraction/replay and any empty fallbacks.
    receipt["verification_exit"] = subprocess.run([
        sys.executable, "-u", "-m", "scripts.run_full_suite", "--benchmarks", str(corpus),
        "--extraction", str(extraction), "--out", str(verification), "--workers", "4",
        "--timeout", str(args.timeout)]).returncode
    save()
    progress("audit", step=0, of=1)
    receipt["audit_exit"] = subprocess.run([
        sys.executable, "-u", "-m", "scripts.audit_full_rerun", "--run", str(verification),
        "--extraction", str(extraction), "--parent", str(args.parent)]).returncode
    save()
    print("Rerun receipt", json.dumps(receipt), flush=True)
    progress("audit", step=1, of=1, m={"audit_exit": receipt["audit_exit"]})
    return int(bool(receipt["verification_exit"] or receipt["audit_exit"]))


if __name__ == "__main__":
    sys.exit(main())
