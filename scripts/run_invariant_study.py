"""Measure replayed model invariants and implied facts in Pono: three arms per single-property input.

Preparation runs once and is not timed as solving: induction extraction per model, implied
extraction per property, then Z3 and cvc5 replay of every obligation. Verification then runs
the baseline, induction and induction+implied inputs of each property with each engine under
one wall deadline and memory limit per Pono invocation.
"""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time

from btor2sieve.pono import pono_identity, sha256_file
from scripts import run_full_suite
from scripts.benchmark_deadline import run_tool
from scripts.full_suite_inputs import DEFAULT_MANIFEST
from scripts.full_suite_trial import BOUND, ENGINES
from scripts.invariant_staging import ARMS, BACKENDS, replayed_implied, replayed_invariants, stage
from scripts.invariant_summary import write_summary
from scripts.run_end_to_end import (_publish_json, case_directory, code_digest, completed_rows,
                                    host_memory_mib, open_study, prepare_inputs, resume_cases)
from scripts.run_repaired_suite import MANIFEST_SHA256, PONO_SHA256, progress


TIMEOUT_SECONDS = 60
MEMORY_LIMIT_MIB = 3072
QUERY_TIMEOUT_MS = 1000          # Per extraction query, both methods.
EXTRACTION_SECONDS = 300         # Per model (induction) or per property (implied).
REPLAY_TIMEOUT_MS = 10_000       # Per replayed obligation: ten times the extraction query limit.
REPLAY_SECONDS = 300             # Per replay of one report with one solver.
# Induction uses the C14 matched candidate budgets: uncapped model-derived templates grow
# with the square of the term count and exhaust the time budget on mid-sized models.
INDUCTION_BUDGETS = dict(max_candidates=80, max_terms=12, max_queries=96, max_width=64)
PROFILES = {
    "implied": ["--unlimited"],
    "induction": ["--matched-budgets", *(f"--{name.replace('_', '-')}={value}"
                                         for name, value in INDUCTION_BUDGETS.items())],
}
# Rotated arm orders; every arm goes first once in repetitions 1-3.
ORDERS = (("baseline", "induction", "both"), ("induction", "both", "baseline"),
          ("both", "baseline", "induction"), ("baseline", "both", "induction"))
UNSOLVED = ("timeout", "oom")
SKIP_SOURCE = 1
HEARTBEAT_SECONDS = 300
DEFINITE = ("sat", "unsat")


def limited(command, seconds, log):
    """Run a preparation step in its own process group; return ok, exit <code> or budget."""
    with open(log, "wb") as output:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   start_new_session=True)
        try:
            code = process.wait(timeout=seconds)
            return "ok" if code == 0 else f"exit {code}"
        except subprocess.TimeoutExpired:
            return "budget"
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def _extract(source, output, method, pono, log, property_id=None):
    command = [sys.executable, "-m", "btor2sieve", "batch", str(source), "--out", str(output), "--method", method,
               *PROFILES[method], "--timeout-ms", str(QUERY_TIMEOUT_MS), "--pono", pono, "--pono-timeout", "0"]
    if property_id is not None:
        command += ["--property", str(property_id)]
    start = time.monotonic()
    status = limited(command, EXTRACTION_SECONDS, log)
    report_path = output / "results.json"
    report = json.loads(report_path.read_bytes()) if report_path.is_file() else None
    return report, dict(status=status if report is not None or status != "ok" else "no report",
                        seconds=round(time.monotonic() - start, 3))


def _replay_all(output, log_prefix):
    receipts, statuses = {}, {}
    for backend in BACKENDS:
        command = [sys.executable, "-m", "scripts.run_invariant_study", "replay", str(output), backend]
        statuses[backend] = limited(command, REPLAY_SECONDS, f"{log_prefix}-{backend}.log")
        receipt = output / f"replay-{backend}.json"
        receipts[backend] = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    return receipts, statuses


def prepare_model(cases, source, model_dir, pono):
    """Extract, replay and stage every property of one model; reuse a finished preparation."""
    done = model_dir / "model.json"
    if done.is_file():
        return json.loads(done.read_bytes())
    shutil.rmtree(model_dir, ignore_errors=True)
    model_dir.mkdir(parents=True)
    status_file = model_dir.parent.parent / "active" / f"worker-{os.getpid()}.json"
    _publish_json(status_file, dict(model=cases[0].model, property_id=None, engine="preparation",
                                    repetition=0, started=time.time()))
    report, induction = _extract(source, model_dir / "induction", "induction", pono, model_dir / "induction.log")
    invariants, stats = [], dict(accepted=0, replayed=0, vacuous=None)
    if report is not None and any(r["status"] == "accepted" for r in report["records"]):
        receipts, induction["replay"] = _replay_all(model_dir / "induction", model_dir / "induction-replay")
        invariants, stats = replayed_invariants(report, receipts)
    induction.update(stats)
    properties = []
    for case in cases:
        case_dir = model_dir / case.path.stem
        case_dir.mkdir()
        report, implied = _extract(case.path, case_dir / "implied", "implied", pono, case_dir / "implied.log",
                                   case.property_id)
        facts, stats = [], dict(accepted=0, replayed=0, eligible=0)
        if report is not None and any(r["status"] == "accepted" for r in report["records"]):
            receipts, implied["replay"] = _replay_all(case_dir / "implied", case_dir / "implied-replay")
            facts, stats = replayed_implied(report, receipts, case.property_id)
        implied.update(stats)
        staged = stage(case.path, case.property_id, [r["expression"] for r in invariants],
                       [r["expression"] for r in facts])
        for arm in ARMS:
            (case_dir / f"{arm}.btor2").write_text(staged["texts"][arm])
        record = dict(model=case.model, property_id=case.property_id, input_sha256=case.digest,
                      implied=implied, counts=staged["counts"], staged_sha256=staged["sha256"])
        _publish_json(case_dir / "prepared.json", record)
        properties.append(record)
    summary = dict(model=cases[0].model, induction=induction, properties=properties)
    _publish_json(done, summary)
    status_file.unlink(missing_ok=True)
    return summary


def _arm_path(prepared_root, case, arm):
    return prepared_root / case.path.parent.name / case.path.stem / f"{arm}.btor2"


def skipped(case, engine, repetition, timeout, source):
    arms = {arm: dict(verdict=source["arms"][arm]["verdict"], seconds=None, returncode=None, stage="skipped",
                      phase=None, detail=f"Not run: every arm ended unsolved in repetition {SKIP_SOURCE}")
            for arm in ARMS}
    return dict(model=case.model, property_id=case.property_id, input_sha256=case.digest, engine=engine,
                repetition=repetition, order=list(ORDERS[repetition - 1]), timeout_seconds=timeout, bound=BOUND,
                cpu=next(iter(os.sched_getaffinity(0))), staged_sha256=source["staged_sha256"],
                skipped={"reason": "all_arms_unsolved", "source_repetition": SKIP_SOURCE}, arms=arms)


def measure(case, engine, repetition, pono, timeout, prepared_root, staged_sha256):
    arms = {}
    for arm in ORDERS[repetition - 1]:
        arms[arm] = run_tool([pono, "-e", engine, "-k", str(BOUND), str(_arm_path(prepared_root, case, arm))],
                             timeout_seconds=timeout, memory_limit_mib=MEMORY_LIMIT_MIB)
    return dict(model=case.model, property_id=case.property_id, input_sha256=case.digest, engine=engine,
                repetition=repetition, order=list(ORDERS[repetition - 1]), timeout_seconds=timeout, bound=BOUND,
                cpu=next(iter(os.sched_getaffinity(0))), staged_sha256=staged_sha256,
                arms={arm: arms[arm] for arm in ARMS})


def report_row(row):
    m = {"property": f"{row['model']}#{row['property_id']}", "engine": row["engine"],
         "repetition": row["repetition"]}
    for arm in ARMS:
        m[arm] = row["arms"][arm]["verdict"]
        if row["arms"][arm]["seconds"] is not None:
            m[f"{arm}_s"] = round(row["arms"][arm]["seconds"], 2)
    print("::orx::", json.dumps({"row": "pairs", "m": m}), flush=True)


def measure_case(case, directory, pono, timeout, prepared_root, status_dir=None):
    prepared = json.loads((_arm_path(prepared_root, case, "baseline").parent / "prepared.json").read_bytes())
    for arm in ARMS:
        if sha256_file(_arm_path(prepared_root, case, arm)) != prepared["staged_sha256"][arm]:
            raise ValueError(f"Staged {arm} input changed for {case.model}#{case.property_id}")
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
                    row = measure(case, engine, rep, pono, timeout, prepared_root, prepared["staged_sha256"])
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


def tally(out):
    counts = {f"{arm}_solved": 0 for arm in ARMS} | dict(skipped_rows=0, measured_rows=0, conflicts=0)
    verdicts = {}
    for trial_file in (out / "cases").glob("*/*/trials.jsonl"):
        try:
            lines = trial_file.read_text().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            counts["skipped_rows" if "skipped" in row else "measured_rows"] += 1
            for arm in ARMS:
                verdict = row["arms"][arm]["verdict"]
                if verdict in DEFINITE:
                    counts[f"{arm}_solved"] += 1
                    verdicts.setdefault((row["model"], row["property_id"]), set()).add(verdict)
    counts["conflicts"] = sum(len(found) > 1 for found in verdicts.values())
    return counts


def heartbeat(out, status_dir, phase):
    now, active = time.time(), []
    for path in sorted(status_dir.glob("worker-*.json")):
        try:
            active.append(json.loads(path.read_text()))
        except (FileNotFoundError, ValueError):
            continue
    longest = max((now - item["started"] for item in active), default=0.0)
    counts = tally(out)
    described = "; ".join(f"{item['model']}#{item['property_id']} {item['engine']} rep {item['repetition']} "
                          f"for {(now - item['started']) / 60:.0f} min" for item in active) or "none"
    print(f"Heartbeat ({phase}): {len(active)} active ({described}); " +
          ", ".join(f"{name} {value}" for name, value in counts.items()), flush=True)
    progress(phase, m={**counts, "active_workers": len(active), "longest_active_minutes": round(longest / 60, 1)})


def _pool(cpus, start):
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    for cpu in cpus:
        queue.put(cpu)
    return ProcessPoolExecutor(max_workers=len(cpus), mp_context=context, initializer=run_full_suite.pin_worker,
                               initargs=(queue, context.Value("i", start)))


class Heartbeats:
    def __init__(self, out, status_dir):
        self.out, self.status_dir, self.phase = out, status_dir, "preparation"
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.wait(HEARTBEAT_SECONDS):
            heartbeat(self.out, self.status_dir, self.phase)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join()


def main(argv=None):
    if argv is None and sys.argv[1:2] == ["replay"]:
        return replay_main(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmarks", required=True, type=Path)
    parser.add_argument("--manifest", default=DEFAULT_MANIFEST, type=Path)
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--out", type=Path, help="study directory; one with the same protocol is resumed")
    destination.add_argument("--out-root", type=Path, help="parent of a study directory named after the code digest")
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args(argv)
    if min(args.workers, args.timeout) <= 0:
        parser.error("worker count and timeout must be positive")
    identity = pono_identity("pono")
    manifest_digest = sha256_file(args.manifest)
    if identity["sha256"] != PONO_SHA256:
        parser.error("this experiment requires the pinned SV-COMP'27 Pono")
    if args.manifest.resolve() == DEFAULT_MANIFEST.resolve() and manifest_digest != MANIFEST_SHA256:
        parser.error("the pinned corpus manifest has changed")
    manifest = json.loads(args.manifest.read_bytes())
    code = code_digest()
    run = os.environ.get("ORX_RUN_ID")
    out = (args.out if args.out is not None else args.out_root / f"invariants-{code[:12]}").resolve()
    scratch = args.scratch.resolve()
    scratch.mkdir(parents=True, exist_ok=False)
    cases = prepare_inputs(manifest, args.benchmarks, scratch / "inputs")
    benchmarks = args.benchmarks.resolve()
    models = {}
    for case in cases:
        models.setdefault(case.path.parent.name, []).append(case)
    cpus = run_full_suite.physical_cpus()[:args.workers]
    rows_per_case = len(ENGINES) * len(ORDERS)
    total = len(cases) * rows_per_case
    protocol = dict(
        timing="wall time of one Pono invocation on a prepared input; preparation is not timed as solving",
        arms=dict(baseline="the single-property input", induction="plus constraint C per replayed invariant",
                  both="induction plus constraint (bad or C) per replayed implied fact"),
        timeout_seconds=args.timeout, memory_limit_mib=MEMORY_LIMIT_MIB, memory_limit_scope="every Pono invocation",
        extraction=dict(query_timeout_ms=QUERY_TIMEOUT_MS, budget_seconds=EXTRACTION_SECONDS,
                        induction=dict(scope="once per model", profile="matched", **INDUCTION_BUDGETS),
                        implied=dict(scope="once per property, no reuse", profile="unlimited")),
        replay=dict(backends=list(BACKENDS), timeout_ms=REPLAY_TIMEOUT_MS, budget_seconds=REPLAY_SECONDS,
                    injected="only obligations matching in both solvers, with satisfiable hypotheses"),
        engines=ENGINES, bound=BOUND, orders=[list(order) for order in ORDERS], workers=args.workers,
        pinned_cpus=cpus, repetition_policy=dict(skip_after_all_arms_unsolved=list(UNSOLVED),
                                                 source_repetition=SKIP_SOURCE),
        models=len(models), properties=len(cases), rows=total, manifest_sha256=manifest_digest, pono=identity,
        code_sha256=code, commit=os.environ.get("ORX_COMMIT"), run=run,
        host=dict(memory_mib=host_memory_mib(), cpus=os.cpu_count()))
    lock = open_study(out, protocol)
    if args.out_root is not None and run:
        link = args.out_root / run
        if not link.exists() and not link.is_symlink():
            link.symlink_to(out.name)
    shutil.copyfile(args.manifest, out / "inputs.json")
    prepared_root = out / "prepared"
    status_dir = out / "active"
    shutil.rmtree(status_dir, ignore_errors=True)
    status_dir.mkdir()
    print("Invariant study protocol", json.dumps(protocol), flush=True)
    progress("setup", step=1, of=1)

    with Heartbeats(out, status_dir) as beats:
        ready = [name for name in models if (prepared_root / name / "model.json").is_file()]
        progress("preparation", step=len(ready), of=len(models), unit="models")
        print(f"Preparation: {len(ready)} of {len(models)} models already prepared", flush=True)
        prepared = {}
        with _pool(cpus, len(ready)) as pool:
            futures = {pool.submit(prepare_model, group, benchmarks / group[0].model, prepared_root / name,
                                   identity["path"]): name for name, group in models.items()}
            for count, future in enumerate(as_completed(futures), 1):
                prepared[futures[future]] = future.result()
                progress("preparation", step=count, of=len(models), unit="models")

        beats.phase = "verification"
        done = resume_cases(out, cases, run)
        pending = [case for case in cases if case not in done]
        print(f"Study {out}: {len(done)} of {len(cases)} properties already measured, {len(pending)} to run",
              flush=True)
        finished = len(done) * rows_per_case
        progress("verification", step=finished, of=total, unit="rows", m={"trial_rows": finished})
        heartbeat(out, status_dir, "verification")
        with _pool(cpus, finished) as pool:
            futures = {pool.submit(measure_case, case, case_directory(out, case), identity["path"], args.timeout,
                                   prepared_root, status_dir): case for case in pending}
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
    summary = write_summary(rows, [prepared[name] for name in models], out,
                            manifest={key: entry["bad_ids"] for key, entry in manifest["models"].items()},
                            engines=ENGINES, repetitions=len(ORDERS), timeout_seconds=args.timeout,
                            skip_source=SKIP_SOURCE, memory_limit_mib=MEMORY_LIMIT_MIB,
                            host_memory_mib=protocol["host"]["memory_mib"])
    exit_code = int(bool(summary["integrity_errors"]))
    progress("audit", step=1, of=1, m={"audit_exit": exit_code, "integrity_errors": summary["integrity_errors"]})
    lock.close()
    return exit_code


def replay_main(argv):
    """Replay one report with one solver and write ``replay-<backend>.json`` beside it."""
    from btor2sieve.replay import replay

    report, backend = Path(argv[0]), argv[1]
    result, code = replay(report, backend=backend, timeout_ms=REPLAY_TIMEOUT_MS, accepted_only=True)
    _publish_json(report / f"replay-{backend}.json", result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
