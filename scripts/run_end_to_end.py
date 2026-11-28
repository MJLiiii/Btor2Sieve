"""Compare two complete tools with one wall-clock budget per single-property input."""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
import fcntl
from hashlib import sha256
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import time

from btor2sieve.pono import pono_identity, scan, sha256_file
from scripts import run_full_suite
from scripts.benchmark_deadline import run_tool
from scripts.end_to_end_summary import REPLAY_TIMEOUT_MS, write_summary
from scripts.full_suite_inputs import DEFAULT_MANIFEST, checked_corpus
from scripts.full_suite_trial import BASELINE_FIRST, BOUND, ENGINES
from scripts.run_repaired_suite import MANIFEST_SHA256, PONO_SHA256, progress


# Later repetitions are skipped when both sides time out in this repetition.
SKIP_SOURCE = 1
# Sampled resident plus swapped memory of each invocation's process group, both sides.
MEMORY_LIMIT_MIB = 3072
# The constrained tool falls back to direct Pono if it has not started solving by then.
PREPARE_SECONDS = 300
ROWS_PER_CASE = len(ENGINES) * len(BASELINE_FIRST)
# Protocol fields that may differ between runs resuming the same study.
RUN_FIELDS = ("run", "runs", "commit", "pinned_cpus")
REPOSITORY = Path(__file__).resolve().parents[1]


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


def code_digest(root=REPOSITORY):
    """Hash the measured code so that only identical code resumes a study."""
    digest = sha256()
    for directory in ("src/btor2sieve", "scripts"):
        for path in sorted((root / directory).rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix in {".py", ".sh"}:
                digest.update(path.relative_to(root).as_posix().encode() + b"\0")
                digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def baseline_command(case, engine, pono):
    return [pono, "-e", engine, "-k", str(BOUND), str(case.path)]


def constrained_call(case, engine, pono, timeout, workspace, evidence_root):
    with TemporaryDirectory(dir=workspace) as temporary:
        work = Path(temporary)
        command = [sys.executable, "-m", "scripts.constrained_tool", "--input", str(case.path),
                   "--engine", engine, "--bound", str(BOUND), "--work", str(work), "--pono", pono]
        result = run_tool(command, timeout_seconds=timeout, phase_file=work / "phase",
                          memory_limit_mib=MEMORY_LIMIT_MIB, prepare_seconds=PREPARE_SECONDS,
                          fallback_command=baseline_command(case, engine, pono))
        evidence = work / "evidence.json"
        result["evidence"] = json.loads(evidence.read_bytes()) if evidence.is_file() else None
        receipt = result["evidence"]
        if result["stage"] == "execution" and receipt and receipt.get("staged_sha256") and all(
                receipt["replay"][backend]["status"] == "passed" for backend in ("z3", "cvc5")):
            # Archive after timing. Each case belongs to just one worker; later
            # repetitions always regenerate their evidence before reaching here.
            archive = (evidence_root / case.path.parent.name / case.path.stem /
                       receipt["obligations_sha256"] / receipt["staged_sha256"])
            if not archive.exists():
                archive.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(work / "extraction", archive)
                shutil.move(work / "constrained.btor2", archive / "constrained.btor2")
            result["evidence_directory"] = str(archive)
        return result


def measure(case, engine, repetition, baseline_first, pono, timeout, workspace, evidence_root):
    row = dict(model=case.model, property_id=case.property_id, input_sha256=case.digest,
               engine=engine, repetition=repetition, baseline_first=baseline_first,
               timeout_seconds=timeout, bound=BOUND, cpu=next(iter(os.sched_getaffinity(0))))
    for tool in (("baseline", "constrained") if baseline_first else ("constrained", "baseline")):
        if tool == "baseline":
            row[tool] = run_tool(baseline_command(case, engine, pono), timeout_seconds=timeout,
                                 memory_limit_mib=MEMORY_LIMIT_MIB)
        else:
            row[tool] = constrained_call(case, engine, pono, timeout, workspace, evidence_root)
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


def measure_case(case, directory, workspace, pono, timeout, evidence_root=None):
    evidence_root = workspace / "evidence" if evidence_root is None else evidence_root
    directory.mkdir(parents=True)
    trial_file = directory / "trials.jsonl"
    with trial_file.open("x", buffering=1) as trials:
        for engine in ENGINES:
            skip = False
            for rep, first in enumerate(BASELINE_FIRST, 1):
                if skip:
                    row = skipped(case, engine, rep, first, timeout)
                else:
                    row = measure(case, engine, rep, first, pono, timeout, workspace, evidence_root)
                    skip = rep == SKIP_SOURCE and all(row[side]["verdict"] == "timeout"
                                                      for side in ("baseline", "constrained"))
                print(json.dumps(row, allow_nan=False), file=trials)
                counter = run_full_suite.paired_progress
                with counter.get_lock():
                    counter.value += 1
                    progress("verification", step=counter.value, m={"trial_pairs": counter.value})
    return trial_file


def case_directory(out, case):
    return out / "cases" / case.path.parent.name / case.path.stem


def completed_rows(directory):
    """Return a finished case's rows, or None when it must be measured again."""
    try:
        rows = [json.loads(line) for line in (directory / "trials.jsonl").read_text().splitlines()]
    except (FileNotFoundError, ValueError):
        return None
    keys = {(row.get("engine"), row.get("repetition")) for row in rows}
    expected = {(engine, rep) for engine in ENGINES for rep in range(1, len(BASELINE_FIRST) + 1)}
    return rows if len(rows) == ROWS_PER_CASE and keys == expected else None


def resume_cases(out, cases, run):
    """Keep finished cases. Move incomplete case directories aside for audit."""
    done = {}
    stamp = run or time.strftime("%Y%m%dT%H%M%S")
    for case in cases:
        directory = case_directory(out, case)
        rows = completed_rows(directory)
        if rows is not None:
            done[case] = rows
        elif directory.exists():
            target = out / "interrupted" / stamp / directory.relative_to(out)
            target.parent.mkdir(parents=True, exist_ok=True)
            directory.rename(target)
    return done


def open_study(out, protocol):
    """Create the study directory, or check that an existing one ran the same protocol."""
    out.mkdir(parents=True, exist_ok=True)
    lock = (out / ".lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise SystemExit(f"another run is writing {out}")
    path = out / "protocol.json"
    runs = []
    if path.is_file():
        previous = json.loads(path.read_bytes())
        current = json.loads(json.dumps(protocol))  # Compare as stored: tuples become lists.
        if {k: v for k, v in previous.items() if k not in RUN_FIELDS} != \
                {k: v for k, v in current.items() if k not in RUN_FIELDS}:
            lock.close()
            raise SystemExit(f"{out} holds a study with a different protocol; use another --out")
        runs = previous.get("runs", [])
    protocol["runs"] = [*runs, protocol.get("run")]
    path.write_text(json.dumps(protocol, indent=2) + "\n")
    return lock


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmarks", required=True, type=Path)
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST, type=Path)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--out", type=Path,
                             help="study directory; an existing one with the same protocol is resumed")
    destination.add_argument("--out-root", type=Path,
                             help="parent of a study directory named after the code digest, so that "
                                  "reruns of the same code resume it")
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--tool-wall-seconds", type=int, default=3600,
                        help="wall seconds from each tool launch through completion")
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args(argv)
    if min(args.workers, args.tool_wall_seconds) <= 0:
        parser.error("worker count and tool wall seconds must be positive")
    if args.tool_wall_seconds <= PREPARE_SECONDS:
        parser.error(f"tool wall seconds must exceed the {PREPARE_SECONDS} s preparation budget")
    identity = pono_identity("pono")
    manifest_digest = sha256_file(args.manifest)
    if identity["sha256"] != PONO_SHA256:
        parser.error("this experiment requires the pinned SV-COMP'27 Pono")
    if args.manifest.resolve() == DEFAULT_MANIFEST.resolve() and manifest_digest != MANIFEST_SHA256:
        parser.error("the pinned corpus manifest has changed")
    manifest = json.loads(args.manifest.read_bytes())
    code = code_digest()
    run = os.environ.get("ORX_RUN_ID")
    out = (args.out if args.out is not None else args.out_root / f"end-to-end-{code[:12]}").resolve()
    scratch = args.scratch.resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    cases = prepare_inputs(manifest, args.benchmarks, scratch / "inputs")
    cpus = run_full_suite.physical_cpus()[:args.workers]
    properties = {key: entry["bad_ids"] for key, entry in manifest["models"].items()}
    total = len(cases) * ROWS_PER_CASE
    protocol = dict(timing="wall time from launching each tool on one bad property through termination",
                    constrained_phases=["startup", "extraction", "replay", "staging", "solving"],
                    tool_wall_seconds=args.tool_wall_seconds, shared_extraction=False,
                    memory_limit_mib=MEMORY_LIMIT_MIB, memory_limit_scope="both sides, every phase",
                    extraction_cpu_seconds=None, extraction_wall_seconds=None,
                    replay_timeout_ms=REPLAY_TIMEOUT_MS, replay_backends=["z3", "cvc5"],
                    fallback=dict(preparation_seconds=PREPARE_SECONDS,
                                  triggers=["preparation_timeout", "preparation_oom", "preparation_error"],
                                  action="direct Pono on the original input for the remaining time"),
                    engines=ENGINES, bound=BOUND, baseline_first=BASELINE_FIRST, workers=args.workers,
                    pinned_cpus=cpus,
                    repetition_policy=dict(skip_after_paired_timeout=True, source_repetition=SKIP_SOURCE,
                                           skipped_outcome="timeout", par2="penalty",
                                           timing_medians="excluded"),
                    properties=len(cases), pairs=total, manifest_sha256=manifest_digest, pono=identity,
                    code_sha256=code, commit=os.environ.get("ORX_COMMIT"), run=run)
    lock = open_study(out, protocol)
    if args.out_root is not None and run:
        link = args.out_root / run
        if not link.exists() and not link.is_symlink():
            link.symlink_to(out.name)
    shutil.copyfile(args.manifest, out / "inputs.json")
    done = resume_cases(out, cases, run)
    pending = [case for case in cases if case not in done]
    print("End-to-end protocol", json.dumps(protocol), flush=True)
    print(f"Study {out}: {len(done)} of {len(cases)} properties already measured, {len(pending)} to run",
          flush=True)
    progress("setup", step=1, of=1)
    finished = len(done) * ROWS_PER_CASE
    progress("verification", step=finished, of=total, unit="pairs", m={"trial_pairs": finished})
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    for cpu in cpus:
        queue.put(cpu)
    evidence_root = out / "evidence"
    with ProcessPoolExecutor(max_workers=len(cpus), mp_context=context, initializer=run_full_suite.pin_worker,
                             initargs=(queue, context.Value("i", finished))) as pool:
        futures = {pool.submit(measure_case, case, case_directory(out, case), scratch, identity["path"],
                               args.tool_wall_seconds, evidence_root): case for case in pending}
        for future in as_completed(futures):
            future.result()
            case = futures[future]
            done[case] = completed_rows(case_directory(out, case))
    rows = [row for case in cases for row in done[case]]
    ledger = out / "verification-trials.jsonl"
    temporary = ledger.with_suffix(".tmp")
    temporary.write_text("".join(json.dumps(row, allow_nan=False) + "\n" for row in rows))
    temporary.replace(ledger)
    progress("audit", step=0, of=1)
    summary = write_summary(rows, out, manifest=properties, engines=ENGINES, order=BASELINE_FIRST,
                            timeout_seconds=args.tool_wall_seconds, bound=BOUND, skip_source=SKIP_SOURCE,
                            prepare_seconds=PREPARE_SECONDS)
    exit_code = int(bool(summary["integrity_errors"]))
    progress("audit", step=1, of=1, m={"audit_exit": exit_code, "issues": summary["errors"],
                                       "integrity_errors": summary["integrity_errors"]})
    lock.close()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
