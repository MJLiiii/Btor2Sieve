"""Run one extraction process per benchmark in parallel, then merge the reports.

How it works:

1. ``run_parallel`` starts up to ``args.jobs`` worker threads. Each worker runs
   ``btor2sieve batch`` for one model in a fresh process (so every model gets
   its own solver state), then replays its obligations with Z3 (and cvc5).
2. ``_supervise`` enforces each extraction's memory, CPU and wall-time limits
   (Linux only) and records the resources it used.
3. ``_Aggregate`` merges the per-model reports one at a time into combined
   JSON/CSV files, streaming large lists to disk instead of holding them.

Worker threads never import the solver; they only handle paths and exit codes.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import resource
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from time import perf_counter

from btor2sieve.reporting import CONSTRAINT_FIELDS, FAMILY_FIELDS, SUMMARY_FIELDS, family_rows, render_html
from btor2sieve.web.parallel import render_parallel_index


ROOT = Path(__file__).resolve().parents[1]
MODE = "implied"
OUTPUT_DIRECTORY = "implied-constraints"
LIMIT_STATUSES = ("memory-limit", "cpu-limit", "wall-limit")
FINISHED = {"completed", "failed", *LIMIT_STATUSES}
POLL_SECONDS = 0.1
TERMINATION_GRACE_SECONDS = 3
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK")
SEARCH_COUNTS = ("term_count", "predicate_count", "total_candidates", "discovery_queries", "discovery_unknown")


def _write_atomic(path, document):
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(document)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _save_status(path, status):
    _write_atomic(path, json.dumps(status, indent=2) + "\n")


def _command(args, path, directory):
    """The `btor2sieve batch` command line for one model."""
    command = [sys.executable, "-m", "btor2sieve", "batch", path, "--out", str(directory),
               "--method", "implied", "--scopes", args.scopes,
               "--timeout-ms", str(args.timeout_ms), "--pono-timeout", str(args.pono_timeout),
               "--reuse", "--max-reuse", "30"]
    if args.budget_policy == "unlimited":
        command.append("--unlimited")
    else:
        command.extend(["--max-width", str(args.max_width), "--max-candidates", str(args.max_candidates),
                        "--max-terms", str(args.max_terms), "--max-queries", str(args.max_queries)])
    if args.budget_policy == "matched":
        command.append("--matched-budgets")
    return command


def _proc_stat(pid):
    try:
        with open(f"/proc/{pid}/stat", "rb") as stat:
            # Fields after the parenthesized command start at state (field 3).
            return stat.read().rsplit(b")", 1)[1].split()
    except (OSError, IndexError):
        return None


class _ProcessGroups:
    """Share the /proc membership scans across concurrent workers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.refresh_at = 0.0
        self.groups = {}

    def members(self, pgid):
        leader = str(pgid)
        with self.lock:
            if perf_counter() >= self.refresh_at:
                groups = {}
                with os.scandir("/proc") as entries:
                    for entry in entries:
                        if entry.name.isdecimal() and (fields := _proc_stat(entry.name)):
                            groups.setdefault(fields[2], []).append(entry.name)
                self.groups = groups
                self.refresh_at = perf_counter() + POLL_SECONDS / 2
            return self.groups.get(leader.encode(), (leader,))


def _sample(pgid, groups):
    """Sample group CPU, combined current memory, and individual RSS peaks."""
    ticks, current, individual_peak = 0, 0, 0
    leader = str(pgid)
    group = leader.encode()
    descendants = []
    for pid in groups.members(pgid):
        fields = _proc_stat(pid)
        if fields is None or fields[2] != group:
            continue
        # utime, stime, cutime and cstime include each task's waited children.
        task_ticks = sum(map(int, fields[11:15]))
        task_memory, task_peak = 0, 0
        try:
            status = Path(f"/proc/{pid}/status").read_bytes()
        except OSError:
            status = b""
        for line in status.splitlines():
            key, _, value = line.partition(b":")
            if key in {b"VmRSS", b"VmSwap"}:
                task_memory += int(value.split()[0]) << 10
            elif key == b"VmHWM":
                task_peak = int(value.split()[0]) << 10
        if pid == leader:
            ticks, current, individual_peak = task_ticks, task_memory, task_peak
        else:
            descendants.append((pid, fields[19], task_ticks, task_memory, task_peak))
    # A descendant reaped during the scan may already be in its parent's CPU
    # total. Count it separately only if the same task is still present.
    for pid, start, task_ticks, task_memory, task_peak in descendants:
        fields = _proc_stat(pid)
        if fields is not None and fields[2] == group and fields[19] == start and fields[0] != b"X":
            ticks += task_ticks
            current += task_memory
            individual_peak = max(individual_peak, task_peak)
    # Individual high-water marks may have been reached at different times.
    return ticks / _CLOCK_TICKS, max(current, individual_peak)


def _signal_group(process, signum):
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


def _stop_and_reap(process):
    """Stop remaining group members while the unreaped leader still owns its PID."""
    _signal_group(process, signal.SIGKILL)
    _, status, usage = os.wait4(process.pid, 0)
    process.returncode = os.waitstatus_to_exitcode(status)
    return usage


def _supervise(process, launched, limits, stopping, groups):
    """Supervise one worker. Extraction limits leave replays unaffected.

    Zero CPU and wall limits disable their respective checks.
    Group memory is sampled, so brief simultaneous peaks can fall between
    polls. Linux wait4 adds the largest individual resident high-water mark,
    including pre-exec startup and any descendants reaped by the worker.
    """
    if limits is not None:
        memory_limit = limits["memory_limit_mib"] << 20
        cpu_limit, wall_limit = limits["cpu_limit_s"], limits["wall_limit_s"]
        wall_deadline = launched + wall_limit if wall_limit else None
        try:
            resource.prlimit(process.pid, resource.RLIMIT_CORE, (0, 0))
            if cpu_limit:
                # Kernel backstop in case sampling is delayed.
                backstop = cpu_limit + 1
                resource.prlimit(process.pid, resource.RLIMIT_CPU, (backstop, backstop))
        except ProcessLookupError:
            pass
    exceeded, cpu, peak, terminate_at = None, 0.0, 0, None
    try:
        # A pidfd becomes readable at exit, so wall time is not rounded to a poll.
        pidfd = os.pidfd_open(process.pid)
    except (AttributeError, OSError):
        pidfd = None
    try:
        while not os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
            interval = POLL_SECONDS
            if stopping.is_set():
                if terminate_at is None:
                    _signal_group(process, signal.SIGTERM)
                    terminate_at = perf_counter() + TERMINATION_GRACE_SECONDS
                elif perf_counter() >= terminate_at:
                    break
            elif limits is not None:
                sampled_cpu, memory = _sample(process.pid, groups)
                cpu = max(cpu, sampled_cpu)
                peak = max(peak, memory)
                remaining = wall_deadline - perf_counter() if wall_deadline is not None else interval
                if peak > memory_limit:
                    exceeded = "memory-limit"
                elif cpu_limit and cpu >= cpu_limit:
                    exceeded = "cpu-limit"
                elif remaining <= 0:
                    exceeded = "wall-limit"
                if exceeded is not None:
                    break
                interval = min(interval, remaining)
            if pidfd is None:
                time.sleep(interval)
            else:
                select.select([pidfd], [], [], interval)
        wall = perf_counter() - launched
        usage = _stop_and_reap(process)
    finally:
        if pidfd is not None:
            os.close(pidfd)
    code = process.returncode
    cpu = max(cpu, usage.ru_utime + usage.ru_stime)
    peak = max(peak, usage.ru_maxrss << 10)
    if limits is not None and exceeded is None and not stopping.is_set():
        if peak > memory_limit:
            exceeded = "memory-limit"
        elif cpu_limit and cpu >= cpu_limit:
            exceeded = "cpu-limit"
        elif wall_limit and wall >= wall_limit:
            exceeded = "wall-limit"
    return code, {"cpu_seconds": cpu, "wall_seconds": wall, "peak_memory_bytes": peak,
                  "exceeded": exceeded}


def _discard_partial_output(directory):
    """Delete a killed extraction's unreported files and return its obligation count."""
    obligations = directory / "obligations"
    count = sum(1 for _ in obligations.iterdir()) if obligations.is_dir() else 0
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir()
    return count


def _usage(receipt):
    """Per-benchmark resource columns for comparison rows."""
    resources = receipt.get("resources") or {}
    seconds = {key: None if resources.get(key) is None else round(resources[key], 3)
               for key in ("cpu_seconds", "wall_seconds")}
    peak = resources.get("peak_memory_bytes")
    return {**seconds, "peak_memory_mib": None if peak is None else round(peak / (1 << 20), 1)}


def _remap(value, model_id, prefix):
    """Rewrite identifiers and relative evidence paths, never SMT text/hashes."""
    if isinstance(value, list):
        for child in value:
            _remap(child, model_id, prefix)
    elif isinstance(value, dict):
        for key, child in value.items():
            if key in {"id", "model_id"} and isinstance(child, str):
                if child == "m0000" or child.startswith(("m0000-", "m0000:")):
                    value[key] = model_id + child[5:]
            elif key == "implication_ids":
                value[key] = [model_id + item[5:] if item.startswith("m0000-") else item for item in child]
            elif key == "obligation" or (key == "path" and "sha256" in value and "id" not in value):
                value[key] = f"{prefix}/{child}"
            else:
                _remap(child, model_id, prefix)


class _Aggregate:
    """Spool large collections to disk and retain only small evaluation rows."""

    def __init__(self, out, jobs, limits):
        self.out, self.limits = out, limits
        self.header = {"schema_version": 1, "configuration": {}, "scope_definitions": {}}
        self.parts = {key: (out / f".{key}.json.part").open("w")
                      for key in ("models", "summaries", "records", "errors")}
        self.lengths = Counter()
        self.csv_streams, self.writers = [], {}
        for name, fields in (("summary", SUMMARY_FIELDS), ("constraints", CONSTRAINT_FIELDS),
                             ("families", FAMILY_FIELDS)):
            stream = (out / f"{name}.csv").open("w", newline="")
            self.csv_streams.append(stream)
            self.writers[name] = csv.DictWriter(stream, fields, extrasaction="ignore")
            self.writers[name].writeheader()
        self.run = {"method": MODE,
                    "output_directory": OUTPUT_DIRECTORY, "jobs": jobs, "returncode": 0,
                    "errors": [], "replay": {}, "models": 0, "scopes": 0, "candidates": 0,
                    "counts": Counter(), "reuse": Counter(), "families": {}, "analysis_seconds": 0,
                    "extraction_seconds": 0, "validation_seconds": 0, "worker_seconds": 0,
                    "resource_limits": []}
        self.rows, self.links = [], []
        self.searches = []
        # Presentation only: process exit codes can disagree with parsed replay
        # evidence. Keep validated per-model results without changing receipts.
        self.replay_results = {}

    def append(self, key, row):
        if self.lengths[key]:
            self.parts[key].write(",\n")
        json.dump(row, self.parts[key])
        self.lengths[key] += 1

    def error(self, path, message):
        row = {"model": path, "error": message}
        self.run["errors"].append(row)
        self.append("errors", row)
        self.run["returncode"] = 1

    def limit(self, receipt):
        """Record a benchmark whose extraction was stopped at a resource limit."""
        resources = receipt["resources"]
        limits = {"memory-limit": f"{self.limits['memory_limit_mib']} MiB memory",
                  "cpu-limit": f"{self.limits['cpu_limit_s']} s CPU time",
                  "wall-limit": f"{self.limits['wall_limit_s']} s wall time"}
        entry = {"model": receipt["path"], "resource_limit": receipt["status"],
                 "error": f"{receipt['status']}: extraction exceeded {limits[receipt['status']]}",
                 **{key: resources[key] for key in ("cpu_seconds", "wall_seconds", "peak_memory_bytes")},
                 "discarded_obligations": receipt.get("discarded_obligations", 0)}
        # Listed with errors so replaying the aggregate still reports missing evidence.
        self.append("errors", entry)
        self.run["resource_limits"].append(entry)

    def add(self, receipt):
        directory = self.out / "models" / receipt["id"]
        self.run["worker_seconds"] += receipt.get("duration_seconds", 0)
        self.links.append(receipt)
        if receipt["status"] in LIMIT_STATUSES:
            self.limit(receipt)
            return
        self.run["returncode"] |= int(bool(receipt.get("returncode") or receipt.get("error") or
                                          receipt["status"] in {"cancelled", "interrupted"}))
        if receipt.get("error"):
            self.error(receipt["path"], receipt["error"])
        try:
            with (directory / "results.json").open() as stream:
                report = json.load(stream)
            for key in ("models", "summaries", "records", "errors"):
                if not isinstance(report[key], list):
                    raise ValueError(f"{key} must be an array")
            if not report["models"] and not report["errors"]:
                raise ValueError("extraction contains no model or input error")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.error(receipt["path"], f"Cannot read extraction report: {exc}")
            receipt["status"] = "failed"
            return
        self.header = {key: value for key, value in report.items()
                       if key not in {*self.parts, "duration_seconds"}}
        _remap(report, receipt["id"], f"models/{receipt['id']}")
        for key in self.parts:
            for row in report[key]:
                self.append(key, row)
        if report["errors"]:
            receipt["status"] = "failed"
        self.run["errors"].extend(report["errors"])
        self.run["returncode"] |= int(bool(report["errors"]))
        self.run["models"] += len(report["models"])
        self.run["scopes"] += len(report["summaries"])
        self.run["analysis_seconds"] += report["duration_seconds"]
        self.run["workflow"] = report["configuration"].get("implied_workflow")
        configuration = report["configuration"]
        if ("extraction_configuration" in self.run and
                self.run["extraction_configuration"] != configuration):
            self.error(receipt["path"], "Extraction settings differ between model workers")
            receipt["status"] = "failed"
        self.run["extraction_configuration"] = configuration
        for record in report["records"]:
            self.writers["constraints"].writerow(record)
            if record["reuse_from"]:
                self.run["reuse"][record["status"]] += 1
            else:
                self.run["candidates"] += 1
                self.run["counts"][record["status"]] += 1
                self.run["families"].setdefault(record["family"], Counter())[record["status"]] += 1
        for summary in report["summaries"]:
            self.writers["summary"].writerow(summary)
            self.writers["families"].writerows(family_rows([summary]))
            for key in ("extraction_seconds", "validation_seconds"):
                self.run[key] += summary[key]
            search = summary.get("search", {})
            self.searches.append(search)
            if not (search.get("complete") and search.get("validation_complete")):
                receipt["status"] = "failed"
                receipt.setdefault("incomplete_scopes", []).append({
                    "scope": summary["scope"],
                    "reason": search.get("reason") or ("validation incomplete"
                              if not search.get("validation_complete") else "search incomplete"),
                })
            self.rows.append({"mode": MODE, "method": MODE,
                "workflow": self.run.get("workflow"), "output_directory": OUTPUT_DIRECTORY,
                **{key: summary.get(key) for key in SUMMARY_FIELDS},
                **{f"search_{key}": value for key, value in search.items()}})
        del report

    def replay(self, receipts, backend):
        result = {"backend": backend, "checked": 0, "mismatched": 0,
                  "incomplete_run_errors": 0, "returncode": 0}
        part = self.out / f".replay-{backend}.checks.part"
        checks_written = 0
        with part.open("w") as stream:
            for receipt in receipts:
                if receipt["status"] in LIMIT_STATUSES:
                    continue
                code = receipt.get("replay", {}).get(backend, {}).get("returncode", 1)
                try:
                    with (self.out / "models" / receipt["id"] / f"replay-{backend}.json").open() as source:
                        replay = json.load(source)
                    if not isinstance(replay, dict) or not isinstance(replay.get("checks"), list):
                        raise ValueError("expected replay object with checks")
                    for key in ("checked", "mismatched", "incomplete_run_errors"):
                        if not isinstance(replay.get(key), int):
                            raise ValueError(f"missing replay counter: {key}")
                        result[key] += replay[key]
                    if (not replay["checked"] or replay["mismatched"] or
                            replay["incomplete_run_errors"] or len(replay["checks"]) != replay["checked"]):
                        code = code or 1
                    for key in ("solver_version", "solver_options"):
                        result[key] = replay.get(key)
                    _remap(replay["checks"], receipt["id"], f"models/{receipt['id']}")
                    for check in replay["checks"]:
                        if checks_written:
                            stream.write(",\n")
                        json.dump(check, stream)
                        checks_written += 1
                    del replay
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    result.setdefault("errors", []).append({"model": receipt["path"], "error": str(exc)})
                    code = code or 1
                if code:
                    receipt["status"] = "failed"
                self.replay_results.setdefault(receipt["id"], {})[backend] = {"returncode": code}
                result["returncode"] |= int(bool(code))
        with (self.out / f"replay-{backend}.json").open("w") as stream:
            stream.write(json.dumps(result)[:-1] + ', "checks": [')
            with part.open() as source:
                shutil.copyfileobj(source, stream)
            stream.write("]}\n")
        part.unlink()
        self.run["replay"][backend] = result

    def finish(self, wall_seconds, interrupted):
        self.run["duration_seconds"] = self.run["parallel_wall_seconds"] = wall_seconds
        # Make back links usable during refresh, and include any publication
        # failures in the final JSON, CSV and HTML outcomes.
        self._write_index(wall_seconds, status="aggregating")
        self._refresh_model_reports()
        complete = sum(bool(s.get("complete")) for s in self.searches)
        validated = sum(bool(s.get("validation_complete")) for s in self.searches)
        self.run["search"] = {"kind": "property-word-level",
            **{key: sum(search.get(key, 0) for search in self.searches) for key in SEARCH_COUNTS},
            "complete_scopes": complete, "incomplete_scopes": len(self.searches) - complete,
            "complete": bool(self.searches) and complete == len(self.searches),
            "validation_complete": bool(self.searches) and validated == len(self.searches),
            "coverage": "budgeted" if self.header["configuration"].get("matched_budgets") else "finite-cone",
            "budget_exhausted": dict(Counter(limit for search in self.searches
                                             for limit in search.get("budget_exhausted", [])))}
        failed = bool(interrupted or self.run["returncode"] or not self.run["search"]["complete"]
                      or not self.run["search"]["validation_complete"]
                      or any(replay["returncode"] for replay in self.run["replay"].values()))
        self.run["returncode"] = 130 if interrupted else int(failed)
        self.run["status"] = "interrupted" if interrupted else "failed" if failed else "completed"
        self.run["outcomes"] = dict(Counter(receipt["status"] for receipt in self.links))
        by_model = {}
        for row in self.rows:
            by_model.setdefault(row["model"], []).append(row)
        self.rows = []
        for receipt in self.links:
            rows = by_model.get(receipt["path"]) or [
                {"mode": MODE, "method": MODE, "workflow": self.run.get("workflow"),
                 "output_directory": OUTPUT_DIRECTORY, "model": receipt["path"]}]
            for row in rows:
                row.update(outcome=receipt["status"], **_usage(receipt))
            self.rows.extend(rows)
        self.header.update({"duration_seconds": wall_seconds,
                            "parallel_execution": {"jobs": self.run["jobs"], "status": self.run["status"],
                                "worker_seconds": self.run["worker_seconds"],
                                "analysis_seconds": self.run["analysis_seconds"],
                                "resource_limits": self.limits, "outcomes": self.run["outcomes"]}})
        for stream in [*self.parts.values(), *self.csv_streams]:
            stream.close()
        temporary = self.out / "results.json.tmp"
        with temporary.open("w") as stream:
            stream.write(json.dumps(self.header)[:-1])
            for key in self.parts:
                stream.write(f', "{key}": [')
                with (self.out / f".{key}.json.part").open() as source:
                    shutil.copyfileobj(source, stream)
                stream.write("]")
            stream.write("}\n")
        temporary.replace(self.out / "results.json")
        for key in self.parts:
            (self.out / f".{key}.json.part").unlink()
        self._write_index(wall_seconds)
        return self.run, self.rows, failed

    def _write_index(self, wall_seconds, *, status=None):
        """A small top-level report.html linking to each model's own report."""
        links = {receipt["id"]: f'models/{receipt["id"]}/report.html'
                 for receipt in self.links
                 if (self.out / "models" / receipt["id"] / "report.html").is_file()}
        receipts = [{**receipt, "replay": {
            **receipt.get("replay", {}), **self.replay_results.get(receipt["id"], {})}}
            for receipt in self.links]
        _write_atomic(self.out / "report.html", render_parallel_index(
            {**self.run, "status": status or self.run["status"], "parallel_wall_seconds": wall_seconds},
            self.rows, receipts, self.limits, links,
            run_name=self.out.parent.name))

    def _refresh_model_reports(self):
        """Add navigation only once the benchmark overview is available.

        Read original child JSON one model at a time. The in-memory aggregation
        remaps obligation paths for the top-level evidence and cannot be used
        to render a page inside that child's directory.
        """
        if not (self.out / "report.html").is_file():
            return
        for receipt in self.links:
            directory = self.out / "models" / receipt["id"]
            destination = directory / "report.html"
            if not destination.is_file():
                continue
            try:
                report = json.loads((directory / "results.json").read_text())
                document = render_html(
                    report, parent_report=f'../../report.html#model-{receipt["id"]}',
                    run_name=self.out.parent.name)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                # Malformed/missing worker output already has an execution
                # outcome. Preserve its available page and evidence.
                continue
            try:
                _write_atomic(destination, document)
            except OSError as exc:
                receipt["status"] = "failed"
                self.error(receipt["path"], f"Cannot update model report: {exc}")


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def run_parallel(args, files, out):
    """Run one fresh extraction and independent replays per file, then aggregate.

    Returns (run summary, comparison rows, failed). SIGTERM is treated like Ctrl+C.
    """
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        return _run_parallel(args, files, out)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _run_parallel(args, files, out):
    started = perf_counter()
    (out / "models").mkdir(parents=True)
    backends = ("z3",) if args.skip_cvc5 else ("z3", "cvc5")
    limits = {"memory_limit_mib": args.memory_limit_mib, "cpu_limit_s": args.cpu_limit_s,
              "wall_limit_s": args.wall_limit_s}
    status = {"status": "running", "jobs": args.jobs, "limits": limits, "total": len(files), "completed": 0,
              "started_utc": datetime.now(timezone.utc).isoformat(), "models": [
                  {"id": f"m{index:04d}", "path": path, "status": "queued", "replay": {}}
                  for index, path in enumerate(files)]}
    lock, stopping, groups = threading.Lock(), threading.Event(), _ProcessGroups()

    def update(receipt, **values):
        with lock:
            receipt.update(values)
            status["completed"] = sum(row["status"] in FINISHED for row in status["models"])
            status["elapsed_seconds"] = perf_counter() - started
            _save_status(out / "run-status.json", status)

    def execute(command, stdout, stderr, receipt, phase, limited=False):
        with stdout.open("w") as output, stderr.open("w") as errors:
            with lock:
                if stopping.is_set():
                    raise InterruptedError("evaluation interrupted")
                launched = perf_counter()
                process = subprocess.Popen(command, cwd=ROOT, stdout=output, stderr=errors,
                                           start_new_session=True)
            try:
                update(receipt, status=phase, pid=process.pid)
                code, resources = _supervise(process, launched, limits if limited else None, stopping, groups)
                if limited:
                    update(receipt, resources=resources)
                return code
            finally:
                if process.returncode is None:
                    _stop_and_reap(process)

    def worker(receipt):
        begin = perf_counter()
        directory = out / "models" / receipt["id"]
        logs = [out / "models" / f'{receipt["id"]}.extract.{kind}.txt' for kind in ("stdout", "stderr")]
        try:
            command = _command(args, receipt["path"], directory)
            update(receipt, command=command)
            code = execute(command, *logs, receipt, "extracting", limited=True)
            if stopping.is_set():
                raise InterruptedError("evaluation interrupted")
            update(receipt, returncode=code)
            exceeded = receipt["resources"]["exceeded"]
            if exceeded:
                # A run stopped at a limit has no report, so its partial
                # obligations cannot be replayed; large models write gigabytes.
                update(receipt, status=exceeded, discarded_obligations=_discard_partial_output(directory))
                return receipt
            directory.mkdir(exist_ok=True)
            for backend in backends:
                command = [sys.executable, "-m", "btor2sieve", "replay", str(directory),
                           "--accepted-only", "--backend", backend, "--timeout-ms", "5000"]
                code = execute(command, directory / f"replay-{backend}.json",
                               directory / f"replay-{backend}.stderr.txt", receipt, f"replaying-{backend}")
                update(receipt, replay={**receipt["replay"], backend: {"returncode": code}})
            if stopping.is_set():
                raise InterruptedError("evaluation interrupted")
            failed = receipt["returncode"] or any(r["returncode"] for r in receipt["replay"].values())
            update(receipt, status="failed" if failed else "completed")
        except InterruptedError:
            update(receipt, status="interrupted")
        except Exception as exc:
            update(receipt, status="failed", error=f"Worker failed: {type(exc).__name__}: {exc}")
        finally:
            directory.mkdir(exist_ok=True)
            for path in logs:
                if path.exists():
                    path.replace(directory / path.name.split(".", 1)[1])
            update(receipt, duration_seconds=perf_counter() - begin, pid=None)
        return receipt

    _save_status(out / "run-status.json", status)
    pool = ThreadPoolExecutor(max_workers=args.jobs)
    futures = []
    interrupted = False
    try:
        for receipt in status["models"]:
            futures.append(pool.submit(worker, receipt))
        for future in as_completed(futures):
            receipt = future.result()
            print(f"{MODE}: {status['completed']}/{len(files)} {receipt['status']} {receipt['path']}", flush=True)
    except BaseException:
        interrupted = True
        stopping.set()
        for future in futures:
            future.cancel()
        # SIGINT is deliberately reported as interrupted; unexpected scheduler
        # exceptions are re-raised after the finally block has stopped workers.
        if not isinstance(sys.exception(), KeyboardInterrupt):
            raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        if interrupted:
            for receipt in status["models"]:
                if receipt["status"] == "queued":
                    receipt["status"] = "cancelled"
                elif receipt["status"] not in FINISHED:
                    receipt["status"] = "interrupted"
            status["status"] = "interrupted"
            _save_status(out / "run-status.json", status)
    if interrupted:
        raise KeyboardInterrupt
    status["status"] = "aggregating"
    _save_status(out / "run-status.json", status)
    aggregation = _Aggregate(out, args.jobs, limits)
    try:
        for receipt in status["models"]:
            aggregation.add(receipt)
        for backend in backends:
            aggregation.replay(status["models"], backend)
        run, rows, failed = aggregation.finish(perf_counter() - started, interrupted)
        status["status"] = run["status"]
        status["elapsed_seconds"] = run["parallel_wall_seconds"]
        _save_status(out / "run-status.json", status)
        return run, rows, failed
    except BaseException as exc:
        status["status"] = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        _save_status(out / "run-status.json", status)
        raise
    finally:
        for stream in [*aggregation.parts.values(), *aggregation.csv_streams]:
            stream.close()
