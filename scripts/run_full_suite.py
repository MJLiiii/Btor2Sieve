"""Time baseline and property-implied Pono on every bad directive in a pinned corpus."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from importlib.metadata import version
import json
import multiprocessing
import os
from pathlib import Path
import platform
import shutil
import sys
from time import monotonic

from btor2sieve.pono import pono_identity, sha256_file
from scripts.full_suite_inputs import DEFAULT_MANIFEST, iter_fresh_models, iter_models
from scripts.full_suite_summary import write_full_suite_summary
from scripts.full_suite_trial import BASELINE_FIRST, BOUND, ENGINES, TIMEOUT_SECONDS, run_model

# Installed by the process-pool initializer in each spawned worker.
paired_progress = None

def physical_cpus():
    """Choose at most one logical CPU per physical core allowed to this process."""
    cores = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        topology = Path(f"/sys/devices/system/cpu/cpu{cpu}/topology")
        siblings = (topology / "thread_siblings_list").read_text().strip()
        cores.setdefault(siblings, cpu)
    return list(cores.values())


def pin_worker(cpu_queue, shared_progress):
    # Pono inherits this affinity. Both sides of a pair share a core, and only
    # one timed Pono command from this worker is in flight at any time.
    os.sched_setaffinity(0, {cpu_queue.get()})
    global paired_progress
    paired_progress = shared_progress


def measure_model(entry, directory, timeout_seconds):
    key, path, report, status = entry
    directory.mkdir()
    target = directory / "trials.jsonl"
    cpu, = os.sched_getaffinity(0)
    total = len(report["models"][0]["scopes"])
    rows_per_property = len(ENGINES) * len(BASELINE_FIRST)
    with target.open("x", buffering=1) as handle:
        for index, row in enumerate(run_model(path, report, directory, timeout_seconds=timeout_seconds), 1):
            row.update(model=key, extraction_status=status, cpu=cpu)
            print(json.dumps(row, allow_nan=False), file=handle)
            with paired_progress.get_lock():
                paired_progress.value += 1
                done = paired_progress.value
                if done == 1 or done % rows_per_property == 0:
                    print("::orx::", json.dumps({"phase": "verification", "step": done,
                          "m": {"trial_pairs": done}}), flush=True)
            if total > 1 and index % rows_per_property == 0:
                print(f"Full-suite model {key}: {index // rows_per_property}/{total} properties", flush=True)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmarks", type=Path, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--history", type=Path)
    source.add_argument("--extraction", type=Path, help="new evaluation and per-model replay receipts")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=TIMEOUT_SECONDS,
                        help="wall seconds per baseline or constrained Pono invocation")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    if args.timeout < 1:
        parser.error("--timeout must be positive")

    start = monotonic()
    evidence_errors = {}
    if args.extraction:
        models = list(iter_fresh_models(args.manifest, benchmark_root=args.benchmarks,
                                       extraction_root=args.extraction, evidence_errors=evidence_errors))
    else:
        models = list(iter_models(args.manifest, benchmark_root=args.benchmarks, history_root=args.history))
    properties = {key: [s["property_id"] for s in report["models"][0]["scopes"]]
                  for key, _, report, _ in models}
    cpu_ids = physical_cpus()[:args.workers]
    settings = dict(engines=list(ENGINES), repetitions=len(BASELINE_FIRST), timeout_seconds=args.timeout,
                    bound=BOUND, baseline_first=list(BASELINE_FIRST))
    manifest = json.loads(args.manifest.read_text())
    protocol = dict(**settings, models=len(models), properties=sum(map(len, properties.values())),
                    extraction_status=dict(Counter(status for _, _, _, status in models)),
                    pinned_cpus=cpu_ids, timing="Pono invocation wall seconds, excluding extraction and BTOR2 staging",
                    manifest_sha256=sha256_file(args.manifest), pono=pono_identity("pono"),
                    benchmark_root=str(args.benchmarks.resolve()),
                    run=os.environ.get("ORX_RUN_ID"), commit=os.environ.get("ORX_COMMIT"),
                    python=sys.version, platform=platform.platform(), z3_solver=version("z3-solver"))
    if args.extraction:
        receipt = args.extraction / "implied-constraints/run-status.json"
        protocol.update(fresh_extraction=str(args.extraction.resolve()),
                        extraction_status_sha256=sha256_file(receipt),
                        evaluation_sha256=sha256_file(args.extraction / "evaluation.json"),
                        evidence_errors=evidence_errors, cvc5=version("cvc5"))
    else:
        protocol["historical_extraction"] = str(args.history.resolve())
    archive = manifest["historical_extraction"]
    if args.history and "run_status" in archive:
        path = args.history / archive["run_status"]
        if sha256_file(path) != archive["run_status_sha256"]:
            raise ValueError(f"Historical extraction status changed: {path}")
        original = json.loads(path.read_text())
        protocol["historical_preprocessing"] = dict(elapsed_seconds=original["elapsed_seconds"],
                                                    workers=original["jobs"])
    output = args.out.resolve()
    output.mkdir(parents=True, exist_ok=False)
    (output / "models").mkdir()
    shutil.copyfile(args.manifest, output / "inputs.json")
    split_models = {key for key, item in manifest["models"].items() if "split_of" in item}
    (output / "protocol.json").write_text(json.dumps(protocol, indent=2) + "\n")
    print("Full-suite protocol", json.dumps(protocol), flush=True)

    # Dispatch larger multi-property models first so their verification overlaps
    # other models. Property order and variant order within a model are fixed.
    work = sorted(enumerate(models), key=lambda item: -len(properties[item[1][0]]))
    context = multiprocessing.get_context("spawn")
    cpu_queue = context.Queue()
    for cpu in cpu_ids:
        cpu_queue.put(cpu)
    measured = []
    completed_properties = 0
    total_pairs = protocol["properties"] * len(ENGINES) * len(BASELINE_FIRST)
    print("::orx::", json.dumps({"phase": "verification", "step": 0, "of": total_pairs, "unit": "pairs"}),
          flush=True)
    progress = context.Value("i", 0)
    with ProcessPoolExecutor(max_workers=len(cpu_ids), mp_context=context, initializer=pin_worker,
                             initargs=(cpu_queue, progress)) as pool:
        futures = {pool.submit(measure_model, entry, output / "models" / f"m{index:04d}", args.timeout): entry[0]
                   for index, entry in work}
        with (output / "verification-trials.jsonl").open("x", buffering=1) as trials:
            for count, future in enumerate(as_completed(futures), 1):
                key = futures[future]
                try:
                    trial_file = future.result()
                except Exception:
                    print(f"Full-suite worker failed while processing {key}", file=sys.stderr, flush=True)
                    raise
                with trial_file.open() as handle:
                    for line in handle:
                        measured.append(json.loads(line))
                        trials.write(line)
                completed_properties += len(properties[key])
                print(f"Full-suite progress {count}/{len(models)} models, "
                      f"{completed_properties}/{protocol['properties']} properties, "
                      f"{len(measured)} trial pairs, {monotonic() - start:.0f}s", flush=True)

    summary = write_full_suite_summary(measured, output, timeout_seconds=settings["timeout_seconds"],
                                       repetitions=settings["repetitions"], manifest=properties,
                                       split_models=split_models)
    for engine, metrics in summary["engines"].items():
        print("Full-suite engine", engine, json.dumps(metrics["all"]), flush=True)
    if "historical_preprocessing" in protocol:
        cost = protocol["historical_preprocessing"]
        with (output / "full_suite_report.md").open("a") as report:
            report.write(f"\nThe archived extraction and replay took {cost['elapsed_seconds']:,.1f} wall "
                         f"seconds with {cost['workers']} workers. This study reused those outputs. "
                         "The paired speedups measure the subsequent Pono calls.\n")
    print(f"Full-suite report {output / 'full_suite_report.md'}", flush=True)
    if summary["definite_verdict_conflicts"]:
        raise SystemExit("Conflicting definite safety verdicts. Inspect the affected properties before using the timing.")


if __name__ == "__main__":
    main()
