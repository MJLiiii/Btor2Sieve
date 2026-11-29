"""Run one treatment arm as a complete tool: extract, replay, stage, then exec Pono.

The caller's supervisor (``benchmark_deadline.run_tool``) times the whole process
group from launch, enforces the memory limit, and falls back to direct Pono when
this tool has not reached ``solving`` within the preparation budget.

Arms, with the extraction settings of the 60 s three-arm study:

* ``induction``: induction extraction on this single-property input with the C14
  matched budgets, Z3 and cvc5 replay, then ``constraint C`` per replayed invariant;
* ``both``: the induction arm plus implied extraction for this property (uncapped),
  replay, and ``constraint (bad or C)`` per replayed implied fact.

Every extraction and replay step runs in this process group, so the supervisor's
deadline and memory limit cover it. An input without anything to inject is solved
as it is, after the tool has paid for looking.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from btor2sieve.pono import ENGINES, scan
from scripts.invariant_staging import BACKENDS, replayed_implied, replayed_invariants, stage
from scripts.run_invariant_study import PROFILES, QUERY_TIMEOUT_MS, REPLAY_TIMEOUT_MS


TREATMENTS = ("induction", "both")


def _publish(path: Path, text: str) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _step(command: list[str], log: Path) -> int:
    """Run one step in this process group, so the supervisor can stop and measure it."""
    with open(log, "wb") as output:
        # Temporary files stay in the trial directory even if the supervisor kills the group.
        env = dict(os.environ, TMPDIR=str(log.parent))
        return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                              env=env).returncode


def _extract(source: Path, output: Path, method: str, pono: str, property_id: int | None) -> dict | None:
    command = [sys.executable, "-m", "btor2sieve", "batch", str(source), "--out", str(output), "--method", method,
               *PROFILES[method], "--timeout-ms", str(QUERY_TIMEOUT_MS), "--pono", pono, "--pono-timeout", "0"]
    if property_id is not None:
        command += ["--property", str(property_id)]
    code = _step(command, output.parent / f"{method}.log")
    report = output / "results.json"
    if code != 0 or not report.is_file():
        raise RuntimeError(f"{method} extraction exited {code}" + ("" if report.is_file() else " without a report"))
    return json.loads(report.read_bytes())


def _replay(output: Path, method: str) -> tuple[dict, dict]:
    receipts, statuses = {}, {}
    for backend in BACKENDS:
        command = [sys.executable, "-m", "scripts.run_invariant_study", "replay", str(output), backend]
        statuses[backend] = _step(command, output.parent / f"{method}-replay-{backend}.log")
        receipt = output / f"replay-{backend}.json"
        receipts[backend] = json.loads(receipt.read_bytes()) if receipt.is_file() else {}
    return receipts, statuses


def _run(input_path: Path, arm: str, engine: str, bound: int, work: Path, pono: str) -> int:
    started = time.monotonic()
    evidence = dict(schema_version=1, arm=arm, property_id=None, input_sha256=None, staged_sha256=None,
                    induction=None, implied=None, counts=None, preparation_seconds=None, error=None,
                    replay_timeout_ms=REPLAY_TIMEOUT_MS)

    def save() -> None:
        _publish(work / "evidence.json", json.dumps(evidence, sort_keys=True) + "\n")

    _publish(work / "phase", "extraction")
    save()
    try:
        source = input_path.read_bytes()
        evidence["input_sha256"] = sha256(source).hexdigest()
        bads = [line.id for line in scan(source.decode("utf-8")) if line.op == "bad"]
        if len(bads) != 1:
            raise ValueError(f"Expected exactly one bad directive in {input_path}, found {len(bads)}")
        (property_id,) = bads
        evidence["property_id"] = property_id
        snapshot = work / "source.btor2"
        snapshot.write_bytes(source)
        del source

        methods = ["induction"] + (["implied"] if arm == "both" else [])
        reports = {}
        for method in methods:
            directory = work / "extraction" / method
            directory.parent.mkdir(exist_ok=True)
            start = time.monotonic()
            reports[method] = _extract(snapshot, directory, method, pono,
                                       property_id if method == "implied" else None)
            evidence[method] = dict(extraction_seconds=round(time.monotonic() - start, 3), replay=None)
            save()

        _publish(work / "phase", "replay")
        invariants, facts = [], []
        for method in methods:
            report, record = reports[method], evidence[method]
            stats = dict(accepted=0, replayed=0) | (dict(vacuous=None) if method == "induction" else dict(eligible=0))
            if any(row["status"] == "accepted" for row in report["records"]):
                start = time.monotonic()
                receipts, record["replay"] = _replay(work / "extraction" / method, method)
                record["replay_seconds"] = round(time.monotonic() - start, 3)
                if method == "induction":
                    invariants, stats = replayed_invariants(report, receipts)
                else:
                    facts, stats = replayed_implied(report, receipts, property_id)
            record.update(stats)
            save()

        _publish(work / "phase", "staging")
        if sha256(snapshot.read_bytes()).hexdigest() != evidence["input_sha256"]:
            raise ValueError("Input snapshot changed before staging")
        staged = stage(snapshot, property_id, [r["expression"] for r in invariants],
                       [r["expression"] for r in facts])
        target = work / "staged.btor2"
        target.write_text(staged["texts"][arm], encoding="utf-8")
        evidence.update(counts=staged["counts"], staged_sha256=staged["sha256"][arm],
                        preparation_seconds=round(time.monotonic() - started, 3))
        save()

        _publish(work / "phase", "solving")
        os.execvp(pono, [pono, "-e", engine, "-k", str(bound), str(target)])
    except Exception as exc:  # Any failure before solving hands over to the fallback.
        evidence["error"] = (str(exc) or type(exc).__name__)[:500]
        save()
        print(f"{arm} tool: {evidence['error']}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--arm", choices=TREATMENTS, required=True)
    parser.add_argument("--engine", choices=ENGINES, required=True)
    parser.add_argument("--bound", type=int, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--pono", required=True)
    args = parser.parse_args(argv)
    if args.bound <= 0:
        parser.error("--bound must be positive")
    return _run(args.input, args.arm, args.engine, args.bound, args.work.resolve(), args.pono)


if __name__ == "__main__":
    raise SystemExit(main())
