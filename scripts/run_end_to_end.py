"""Compare two complete tools with one wall-clock budget per single-property input."""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from hashlib import sha256
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from btor2sieve.pono import pono_identity, scan, sha256_file
from scripts import run_full_suite
from scripts.benchmark_deadline import run_tool
from scripts.end_to_end_summary import write_summary
from scripts.full_suite_inputs import DEFAULT_MANIFEST, checked_corpus
from scripts.full_suite_trial import BASELINE_FIRST, BOUND, ENGINES
from scripts.run_repaired_suite import MANIFEST_SHA256, PONO_SHA256, progress


# Later repetitions are skipped when both sides time out in this repetition.
SKIP_SOURCE = 1


@dataclass(frozen=True)
class Case:
    model: str
    property_id: int
    path: Path
    digest: str


def prepare_inputs(manifest, corpus, target):
    """Only define the public inputs here. No tool or extractor runs during splitting."""
    cases = []
    for index, (key, source) in enumerate(checked_corpus(manifest, corpus).items()):
        raw = source.read_bytes()
        if sha256(raw).hexdigest() != manifest["models"][key]["sha256"]:
            raise ValueError(f"Source changed while copying {key}")
        parsed = scan(raw.decode("utf-8"))
        if any(line.op in {"fair", "justice"} for line in parsed):
            raise ValueError(f"Expected a safety benchmark without liveness properties: {key}")
        bads = {line.number: line.id for line in parsed if line.op == "bad"}
        lines = raw.splitlines(keepends=True)
        for prop in bads.values():
            single = raw if len(bads) == 1 else b"".join(
                line for n, line in enumerate(lines, 1) if n not in bads or bads[n] == prop)
            path = target / f"m{index:04d}" / f"bad-{prop}.btor2"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(single)
            path.chmod(0o444)
            cases.append(Case(key, prop, path, sha256(single).hexdigest()))
    return cases


def constrained_call(case, engine, pono, timeout, workspace):
    with TemporaryDirectory(dir=workspace) as temporary:
        work = Path(temporary)
        command = [sys.executable, "-m", "scripts.constrained_tool", "--input", str(case.path),
                   "--engine", engine, "--bound", str(BOUND), "--work", str(work), "--pono", pono]
        result = run_tool(command, timeout_seconds=timeout, phase_file=work / "phase")
        evidence = work / "evidence.json"
        result["evidence"] = json.loads(evidence.read_bytes()) if evidence.is_file() else None
        receipt = result["evidence"]
        if receipt and receipt.get("staged_sha256") and all(
                receipt["replay"][backend]["status"] == "passed" for backend in ("z3", "cvc5")):
            # Archive after timing. Each case belongs to just one worker; later
            # repetitions always regenerate their evidence before reaching here.
            archive = (workspace / "evidence" / case.path.parent.name / case.path.stem /
                       receipt["obligations_sha256"] / receipt["staged_sha256"])
            if not archive.exists():
                archive.parent.mkdir(parents=True, exist_ok=True)
                (work / "extraction").rename(archive)
                (work / "constrained.btor2").rename(archive / "constrained.btor2")
            result["evidence_directory"] = str(archive)
        return result


def measure(case, engine, repetition, baseline_first, pono, timeout, workspace):
    row = dict(model=case.model, property_id=case.property_id, input_sha256=case.digest,
               engine=engine, repetition=repetition, baseline_first=baseline_first,
               timeout_seconds=timeout, bound=BOUND, cpu=next(iter(os.sched_getaffinity(0))))
    for tool in (("baseline", "constrained") if baseline_first else ("constrained", "baseline")):
        if tool == "baseline":
            row[tool] = run_tool([pono, "-e", engine, "-k", str(BOUND), str(case.path)],
                                 timeout_seconds=timeout)
        else:
            row[tool] = constrained_call(case, engine, pono, timeout, workspace)
    return row


def skipped(case, engine, repetition, baseline_first, timeout):
    """Record a repetition not run because both sides of SKIP_SOURCE hit the deadline."""
    detail = f"Not run: both sides exceeded the {timeout:g}s wall deadline in repetition {SKIP_SOURCE}"
    side = dict(verdict="timeout", seconds=None, returncode=None, detail=detail, stage="skipped", phase=None)
    return dict(model=case.model, property_id=case.property_id, input_sha256=case.digest,
                engine=engine, repetition=repetition, baseline_first=baseline_first,
                timeout_seconds=timeout, bound=BOUND, cpu=next(iter(os.sched_getaffinity(0))),
                skipped={"reason": "paired_timeout", "source_repetition": SKIP_SOURCE},
                baseline=dict(side), constrained=dict(side, evidence=None))


def measure_case(case, directory, workspace, pono, timeout):
    directory.mkdir(parents=True)
    trial_file = directory / "trials.jsonl"
    with trial_file.open("x", buffering=1) as trials:
        for engine in ENGINES:
            skip = False
            for rep, first in enumerate(BASELINE_FIRST, 1):
                if skip:
                    row = skipped(case, engine, rep, first, timeout)
                else:
                    row = measure(case, engine, rep, first, pono, timeout, workspace)
                    skip = rep == SKIP_SOURCE and all(row[side]["verdict"] == "timeout"
                                                      for side in ("baseline", "constrained"))
                print(json.dumps(row, allow_nan=False), file=trials)
                counter = run_full_suite.paired_progress
                with counter.get_lock():
                    counter.value += 1
                    progress("verification", step=counter.value, m={"trial_pairs": counter.value})
    return trial_file


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmarks", required=True, type=Path)
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--tool-wall-seconds", type=int, default=3600,
                        help="wall seconds from each tool launch through completion")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args(argv)
    if min(args.workers, args.tool_wall_seconds) <= 0:
        parser.error("worker count and tool wall seconds must be positive")
    identity = pono_identity("pono")
    manifest_digest = sha256_file(args.manifest)
    if identity["sha256"] != PONO_SHA256:
        parser.error("this experiment requires the pinned SV-COMP'27 Pono")
    if args.manifest.resolve() == DEFAULT_MANIFEST.resolve() and manifest_digest != MANIFEST_SHA256:
        parser.error("the pinned corpus manifest has changed")
    manifest = json.loads(args.manifest.read_bytes())
    out, scratch = args.out.resolve(), args.scratch.resolve()
    out.mkdir(parents=True, exist_ok=False)
    scratch.mkdir(parents=True, exist_ok=False)
    cases = prepare_inputs(manifest, args.benchmarks, scratch / "inputs")
    cpus = run_full_suite.physical_cpus()[:args.workers]
    properties = {key: entry["bad_ids"] for key, entry in manifest["models"].items()}
    total = len(cases) * len(ENGINES) * len(BASELINE_FIRST)
    protocol = dict(timing="wall time from launching each tool on one bad property through termination",
                    constrained_phases=["startup", "extraction", "replay", "staging", "solving"],
                    tool_wall_seconds=args.tool_wall_seconds, shared_extraction=False,
                    extraction_memory_mib=4096, extraction_cpu_seconds=None, extraction_wall_seconds=None,
                    replay_timeout_ms=5000, replay_backends=["z3", "cvc5"],
                    engines=ENGINES, bound=BOUND, baseline_first=BASELINE_FIRST, pinned_cpus=cpus,
                    repetition_policy=dict(skip_after_paired_timeout=True, source_repetition=SKIP_SOURCE,
                                           skipped_outcome="timeout", par2="penalty",
                                           timing_medians="excluded"),
                    properties=len(cases), pairs=total, manifest_sha256=manifest_digest, pono=identity,
                    commit=os.environ.get("ORX_COMMIT"), run=os.environ.get("ORX_RUN_ID"))
    (out / "protocol.json").write_text(json.dumps(protocol, indent=2) + "\n")
    shutil.copyfile(args.manifest, out / "inputs.json")
    print("End-to-end protocol", json.dumps(protocol), flush=True)
    progress("setup", step=1, of=1)
    progress("verification", step=0, of=total, unit="pairs")
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    for cpu in cpus:
        queue.put(cpu)
    rows = []
    with ProcessPoolExecutor(max_workers=len(cpus), mp_context=context, initializer=run_full_suite.pin_worker,
                             initargs=(queue, context.Value("i", 0))) as pool:
        futures = [pool.submit(measure_case, case, out / "cases" / case.path.parent.name / case.path.stem,
                               scratch, identity["path"], args.tool_wall_seconds) for case in cases]
        with (out / "verification-trials.jsonl").open("x", buffering=1) as ledger:
            for future in as_completed(futures):
                with future.result().open() as stream:
                    for line in stream:
                        ledger.write(line)
                        rows.append(json.loads(line))
    progress("audit", step=0, of=1)
    summary = write_summary(rows, out, manifest=properties, engines=ENGINES, order=BASELINE_FIRST,
                            timeout_seconds=args.tool_wall_seconds, bound=BOUND, skip_source=SKIP_SOURCE)
    code = int(bool(summary["errors"]))
    progress("audit", step=1, of=1, m={"audit_exit": code})
    return code


if __name__ == "__main__":
    sys.exit(main())
