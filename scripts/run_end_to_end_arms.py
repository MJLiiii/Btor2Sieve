"""Compare baseline, induction and induction+implied as complete tools with one hour each.

Every invocation of a treatment tool extracts on its own single-property input, replays
in Z3 and cvc5, stages and then solves, all inside the tool's wall budget (see
``scripts.arm_tool``). Arms, orders, repetitions, the skip rule and the memory limit are
those of the 60 s three-arm study; the fallback and resume rules are those of the
two-tool hourly study.
"""

import argparse
from concurrent.futures import as_completed
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import time

from btor2sieve.pono import pono_identity, sha256_file
from scripts import run_full_suite
from scripts.benchmark_deadline import run_tool
from scripts.end_to_end_arms_summary import write_summary
from scripts.full_suite_inputs import DEFAULT_MANIFEST
from scripts.full_suite_trial import BOUND, ENGINES
from scripts.invariant_staging import ARMS
from scripts.run_end_to_end import (PREPARE_SECONDS, _publish_json, baseline_command, case_directory, code_digest,
                                    completed_rows, host_memory_mib, open_study, prepare_inputs, resume_cases)
from scripts.run_invariant_study import (EXTRACTION_SECONDS, INDUCTION_BUDGETS, MEMORY_LIMIT_MIB, ORDERS,
                                         QUERY_TIMEOUT_MS, REPLAY_TIMEOUT_MS, SKIP_SOURCE, UNSOLVED, Heartbeats,
                                         _pool, heartbeat, report_row)
from scripts.run_repaired_suite import MANIFEST_SHA256, PONO_SHA256, progress


TOOL_WALL_SECONDS = 3600


def treatment_call(case, arm, engine, pono, timeout, workspace, evidence_root):
    with TemporaryDirectory(dir=workspace) as temporary:
        work = Path(temporary)
        command = [sys.executable, "-m", "scripts.arm_tool", "--input", str(case.path), "--arm", arm,
                   "--engine", engine, "--bound", str(BOUND), "--work", str(work), "--pono", pono]
        result = run_tool(command, timeout_seconds=timeout, phase_file=work / "phase",
                          memory_limit_mib=MEMORY_LIMIT_MIB, prepare_seconds=PREPARE_SECONDS,
                          fallback_command=baseline_command(case, engine, pono))
        path = work / "evidence.json"
        try:
            result["evidence"] = json.loads(path.read_bytes())
        except (FileNotFoundError, ValueError):
            result["evidence"] = None
        receipt = result["evidence"]
        if result["stage"] == "execution" and receipt and receipt.get("staged_sha256"):
            # Archive after timing, once per staged input.
            archive = evidence_root / case.path.parent.name / case.path.stem / arm / receipt["staged_sha256"]
            if not archive.exists():
                archive.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(work / "extraction", archive)
                for name in ("staged.btor2", "evidence.json"):
                    shutil.copyfile(work / name, archive / name)
            result["evidence_directory"] = str(archive)
        return result


def measure(case, engine, repetition, pono, timeout, workspace, evidence_root):
    arms = {}
    for arm in ORDERS[repetition - 1]:
        if arm == "baseline":
            arms[arm] = run_tool(baseline_command(case, engine, pono), timeout_seconds=timeout,
                                 memory_limit_mib=MEMORY_LIMIT_MIB)
        else:
            arms[arm] = treatment_call(case, arm, engine, pono, timeout, workspace, evidence_root)
    return dict(model=case.model, property_id=case.property_id, input_sha256=case.digest, engine=engine,
                repetition=repetition, order=list(ORDERS[repetition - 1]), timeout_seconds=timeout, bound=BOUND,
                cpu=next(iter(os.sched_getaffinity(0))), arms={arm: arms[arm] for arm in ARMS})


def skipped(case, engine, repetition, timeout, source):
    arms = {arm: dict(verdict=source["arms"][arm]["verdict"], seconds=None, returncode=None, stage="skipped",
                      phase=None, evidence=None,
                      detail=f"Not run: every arm ended unsolved in repetition {SKIP_SOURCE}")
            for arm in ARMS}
    return dict(model=case.model, property_id=case.property_id, input_sha256=case.digest, engine=engine,
                repetition=repetition, order=list(ORDERS[repetition - 1]), timeout_seconds=timeout, bound=BOUND,
                cpu=next(iter(os.sched_getaffinity(0))),
                skipped={"reason": "all_arms_unsolved", "source_repetition": SKIP_SOURCE}, arms=arms)


def measure_case(case, directory, workspace, pono, timeout, evidence_root, status_dir=None):
    directory.mkdir(parents=True)
    trial_file = directory / "trials.jsonl"
    status = None if status_dir is None else status_dir / f"worker-{os.getpid()}.json"
    with trial_file.open("x", buffering=1) as trials:
        for engine in ENGINES:
            source = None
            for rep in range(1, len(ORDERS) + 1):
                if source is not None:
                    row = skipped(case, engine, rep, timeout, source)
                else:
                    if status is not None:
                        _publish_json(status, dict(model=case.model, property_id=case.property_id, engine=engine,
                                                   repetition=rep, started=time.time()))
                    row = measure(case, engine, rep, pono, timeout, workspace, evidence_root)
                    if rep == SKIP_SOURCE and all(row["arms"][arm]["verdict"] in UNSOLVED for arm in ARMS):
                        source = row
                print(json.dumps(row, allow_nan=False), file=trials)
                report_row(row)
                counter = run_full_suite.paired_progress
                with counter.get_lock():
                    counter.value += 1
                    progress("verification", step=counter.value, m={"trial_rows": counter.value})
    if status is not None:
        status.unlink(missing_ok=True)
    return trial_file


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmarks", required=True, type=Path)
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST, type=Path)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--out", type=Path, help="study directory; one with the same protocol is resumed")
    destination.add_argument("--out-root", type=Path, help="parent of a study directory named after the code digest")
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--tool-wall-seconds", type=int, default=TOOL_WALL_SECONDS)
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
    out = (args.out if args.out is not None else args.out_root / f"end-to-end-arms-{code[:12]}").resolve()
    scratch = args.scratch.resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    cases = prepare_inputs(manifest, args.benchmarks, scratch / "inputs")
    cpus = run_full_suite.physical_cpus()[:args.workers]
    rows_per_case = len(ENGINES) * len(ORDERS)
    total = len(cases) * rows_per_case
    protocol = dict(
        timing="wall time from launching each tool on one bad property through termination",
        arms=dict(baseline="Pono on the single-property input",
                  induction="extract model invariants on the input, replay, add constraint C, then Pono",
                  both="induction plus this property's implied facts as constraint (bad or C), then Pono"),
        treatment_phases=["startup", "extraction", "replay", "staging", "solving"],
        tool_wall_seconds=args.tool_wall_seconds, shared_extraction=False,
        memory_limit_mib=MEMORY_LIMIT_MIB, memory_limit_scope="every arm, every phase",
        extraction=dict(query_timeout_ms=QUERY_TIMEOUT_MS, per_step_budget_seconds=None,
                        induction=dict(scope="every treatment invocation", profile="matched", **INDUCTION_BUDGETS),
                        implied=dict(scope="every invocation of both, no reuse", profile="unlimited"),
                        study_60s_step_budget_seconds=EXTRACTION_SECONDS),
        replay=dict(backends=["z3", "cvc5"], timeout_ms=REPLAY_TIMEOUT_MS,
                    injected="only obligations matching in both solvers, with satisfiable hypotheses"),
        fallback=dict(preparation_seconds=PREPARE_SECONDS,
                      triggers=["preparation_timeout", "preparation_oom", "preparation_error"],
                      action="direct Pono on the original input for the remaining time"),
        engines=ENGINES, bound=BOUND, orders=[list(order) for order in ORDERS], workers=args.workers,
        pinned_cpus=cpus, repetition_policy=dict(skip_after_all_arms_unsolved=list(UNSOLVED),
                                                 source_repetition=SKIP_SOURCE,
                                                 skipped_outcome="each arm repeats its source outcome"),
        properties=len(cases), rows=total, manifest_sha256=manifest_digest, pono=identity,
        code_sha256=code, commit=os.environ.get("ORX_COMMIT"), run=run,
        host=dict(memory_mib=host_memory_mib(), cpus=os.cpu_count()))
    lock = open_study(out, protocol)
    if args.out_root is not None and run:
        link = args.out_root / run
        if not link.exists() and not link.is_symlink():
            link.symlink_to(out.name)
    shutil.copyfile(args.manifest, out / "inputs.json")
    done = resume_cases(out, cases, run)
    pending = [case for case in cases if case not in done]
    print("End-to-end three-arm protocol", json.dumps(protocol), flush=True)
    print(f"Study {out}: {len(done)} of {len(cases)} properties already measured, {len(pending)} to run",
          flush=True)
    progress("setup", step=1, of=1)
    finished = len(done) * rows_per_case
    progress("verification", step=finished, of=total, unit="rows", m={"trial_rows": finished})
    evidence_root = out / "evidence"
    status_dir = out / "active"
    shutil.rmtree(status_dir, ignore_errors=True)  # Workers of an earlier, interrupted run.
    status_dir.mkdir()
    with Heartbeats(out, status_dir) as beats:
        beats.phase = "verification"
        heartbeat(out, status_dir, "verification")
        with _pool(cpus, finished) as pool:
            futures = {pool.submit(measure_case, case, case_directory(out, case), scratch, identity["path"],
                                   args.tool_wall_seconds, evidence_root, status_dir): case for case in pending}
            for future in as_completed(futures):
                future.result()
                case = futures[future]
                done[case] = completed_rows(case_directory(out, case))
        heartbeat(out, status_dir, "verification")
    rows = [row for case in cases for row in done[case]]
    ledger = out / "verification-trials.jsonl"
    temporary = ledger.with_suffix(".tmp")
    temporary.write_text("".join(json.dumps(row, allow_nan=False) + "\n" for row in rows))
    temporary.replace(ledger)
    progress("audit", step=0, of=1)
    summary = write_summary(rows, out, manifest={key: entry["bad_ids"] for key, entry in manifest["models"].items()},
                            engines=ENGINES, repetitions=len(ORDERS), timeout_seconds=args.tool_wall_seconds,
                            skip_source=SKIP_SOURCE, prepare_seconds=PREPARE_SECONDS,
                            memory_limit_mib=MEMORY_LIMIT_MIB, host_memory_mib=protocol["host"]["memory_mib"])
    exit_code = int(bool(summary["integrity_errors"]))
    progress("audit", step=1, of=1, m={"audit_exit": exit_code, "integrity_errors": summary["integrity_errors"]})
    lock.close()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
