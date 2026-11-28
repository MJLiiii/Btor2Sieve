"""Validate and summarize paired end-to-end trials on the property manifest."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
from math import fsum, inf
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory


SIDES = ("baseline", "constrained")
DEFINITE = {"sat", "unsat"}
VERDICTS = ("sat", "unsat", "unknown", "timeout", "oom", "error")
OUTCOMES = (*VERDICTS, "missing", "invalid")
PHASES = ("startup", "extraction", "replay", "staging", "solving")
RESULT_FIELDS = {"verdict", "seconds", "stage", "phase", "returncode", "detail"}
REPLAY_BACKENDS = ("z3", "cvc5")
PONO_RETURN_CODES = {"sat": 0, "unsat": 1, "unknown": 255}
REPLAY_TIMEOUT_MS = 0  # Replay obligations without a per-check timeout, like extraction.
PREPARATION = ("startup", "extraction", "replay", "staging")
FALLBACK_REASONS = ("preparation_timeout", "preparation_oom", "preparation_error")
# Measured tool behaviour that is reported but does not invalidate the run.
NONFATAL_ISSUES = frozenset({"tool_error", "preparation_error", "late_verdict"})
SHA256 = re.compile(r"[0-9a-f]{64}")
Key = tuple[str, int, str, int]


@dataclass(frozen=True)
class Result:
    verdict: str
    seconds: float | None = None
    solver_seconds: float | None = None
    stage: str | None = None
    phase: str | None = None
    late_verdict: str | None = None
    inferred: bool = False
    fallback: str | None = None


# Resource-limit outcomes after which later repetitions may be skipped.
UNSOLVED_LIMITS = frozenset({"timeout", "oom"})


def _seconds(value):
    return type(value) in (int, float) and 0 <= value < inf


def _count(value):
    return type(value) is int and value >= 0


def _digest(value):
    return isinstance(value, str) and SHA256.fullmatch(value) is not None


def _key_details(key: Key):
    return dict(zip(("model", "property_id", "engine", "repetition"), key))


def _configuration(manifest, engines, order, timeout_seconds, bound):
    if not engines or any(not isinstance(engine, str) or not engine for engine in engines):
        raise ValueError("Expected nonempty engine names")
    if len(set(engines)) != len(engines):
        raise ValueError("Expected unique engine names")
    if not order or any(type(first) is not bool for first in order):
        raise ValueError("Expected one boolean baseline-first value per repetition")
    if not _seconds(timeout_seconds) or not 0 < timeout_seconds < inf / 2:
        raise ValueError("Expected a positive timeout with a finite PAR-2 penalty")
    if type(bound) is not int or bound <= 0:
        raise ValueError("Expected a positive integer bound")
    for model, ids in manifest.items():
        if not isinstance(model, str) or not model:
            raise ValueError("Expected nonempty model names in manifest")
        if not ids or any(type(prop) is not int or prop <= 0 for prop in ids) or len(set(ids)) != len(ids):
            raise ValueError(f"Expected unique positive property IDs for {model!r}")
    return sorted((model, prop, engine, rep) for model, ids in manifest.items()
                  for prop in ids for engine in engines for rep in range(1, len(order) + 1))


def _index_rows(rows, expected, issues):
    indexed = {}
    repeated = set()
    expected_keys = set(expected)
    raw_count = 0
    for row in rows:
        raw_count += 1
        if not isinstance(row, Mapping):
            issues.append({"code": "invalid_key", "row": raw_count})
            continue
        key = tuple(row.get(name) for name in ("model", "property_id", "engine", "repetition"))
        model, prop, engine, rep = key
        if not isinstance(model, str) or type(prop) is not int or not isinstance(engine, str) or type(rep) is not int:
            issues.append({"code": "invalid_key", "row": raw_count, "detail": repr(key)})
        elif key not in expected_keys:
            issues.append({"code": "unexpected_trial", **_key_details(key)})
        elif key in indexed:
            repeated.add(key)
            issues.append({"code": "duplicate_trial", **_key_details(key)})
        else:
            indexed[key] = row
    return indexed, repeated, raw_count


def _evidence_error(evidence, property_id, input_sha256):
    if not isinstance(evidence, Mapping):
        return "Missing constrained evidence"
    if type(evidence.get("schema_version")) is not int or evidence["schema_version"] != 1:
        return "Unsupported evidence schema version"
    if type(evidence.get("property_id")) is not int or evidence["property_id"] != property_id:
        return "Evidence property ID differs from trial property ID"
    if not _digest(evidence.get("input_sha256")) or evidence["input_sha256"] != input_sha256:
        return "Evidence input digest differs from trial input digest"
    digests = ("obligations_sha256", "hypothesis_sha256", "staged_sha256")
    if any(not _digest(evidence.get(field)) for field in digests):
        return "Invalid obligations, hypothesis, or staged digest"
    fields = ("obligations_count", "accepted", "eligible", "injected", "unsupported")
    if any(not _count(evidence.get(field)) for field in fields):
        return "Missing or invalid evidence counts"
    obligations, accepted, eligible, injected, unsupported = (evidence[field] for field in fields)
    if obligations != accepted + 1 or eligible > accepted or eligible != injected + unsupported:
        return "Inconsistent evidence counts"
    if "error" not in evidence or evidence["error"] is not None:
        return "Constrained evidence reports an error"

    replay = evidence.get("replay")
    for backend in REPLAY_BACKENDS:
        receipt = replay.get(backend) if isinstance(replay, Mapping) else None
        if not isinstance(receipt, Mapping) or receipt.get("status") != "passed":
            return f"{backend} replay did not pass"
        if (type(receipt.get("returncode")) is not int or receipt["returncode"] != 0
                or type(receipt.get("timeout_ms")) is not int or receipt["timeout_ms"] != REPLAY_TIMEOUT_MS
                or not _count(receipt.get("checked")) or receipt["checked"] != obligations
                or not _count(receipt.get("mismatched")) or receipt["mismatched"] != 0):
            return f"{backend} replay has inconsistent counts or settings"
        outcomes = receipt.get("outcomes")
        if (not isinstance(outcomes, Mapping) or outcomes.keys() - DEFINITE
                or any(not _count(value) for value in outcomes.values())
                or sum(outcomes.values()) != obligations):
            return f"{backend} replay outcomes do not cover the obligations"
        if outcomes.get("sat", 0) > 1 or (accepted and outcomes.get("sat", 0) != 1):
            return f"{backend} replay outcomes disagree with accepted implications"
    if Counter(replay["z3"]["outcomes"]) != Counter(replay["cvc5"]["outcomes"]):
        return "Replay backends disagree on outcome counts"
    return None


def _replay_mismatch(evidence):
    """Return a description when either replay disagreed with an accepted verdict."""
    replay = evidence.get("replay") if isinstance(evidence, Mapping) else None
    if not isinstance(replay, Mapping):
        return None
    mismatched = [backend for backend in REPLAY_BACKENDS if isinstance(replay.get(backend), Mapping)
                  and isinstance(replay[backend].get("mismatched"), int) and replay[backend]["mismatched"] > 0]
    return f"Replay mismatch with {', '.join(mismatched)}" if mismatched else None


def _fallback_reason(raw, seconds, prepare_seconds):
    record = raw.get("fallback")
    if (not isinstance(record, Mapping) or record.get("reason") not in FALLBACK_REASONS
            or record.get("phase") not in PREPARATION or not _seconds(record.get("seconds"))
            or record["seconds"] > seconds):
        return None
    if record["reason"] == "preparation_timeout" and prepare_seconds is not None \
            and record["seconds"] < prepare_seconds:
        return None
    return record["reason"]


def _read_result(row, key, side, timeout_seconds, issues, prepare_seconds=None):
    raw = row.get(side)
    context = {**_key_details(key), "side": side}
    if not isinstance(raw, Mapping) or RESULT_FIELDS - raw.keys():
        issues.append({"code": "invalid_result", **context, "detail": "Missing result fields"})
        return Result("invalid")

    verdict, seconds, stage, phase, returncode, detail = (raw[field] for field in (
        "verdict", "seconds", "stage", "phase", "returncode", "detail"))
    if (verdict not in VERDICTS or not _seconds(seconds)
            or not isinstance(stage, str) or not stage
            or (phase is not None and phase not in PHASES)
            or (returncode is not None and type(returncode) is not int)
            or (detail is not None and not isinstance(detail, str))):
        issues.append({"code": "invalid_result", **context, "detail": "Invalid result field values"})
        return Result("invalid")

    solver_seconds = seconds if side == "baseline" and stage == "execution" and returncode is not None else None
    if stage not in (("execution",) if side == "baseline" else ("execution", "fallback")):
        issues.append({"code": "invalid_result", **context, "detail": f"Unexpected stage {stage!r}"})
        return Result("invalid", seconds, solver_seconds, stage, phase)
    fallback = None
    if stage == "fallback":
        fallback = _fallback_reason(raw, seconds, prepare_seconds)
        if fallback is None or phase != "solving":
            issues.append({"code": "invalid_result", **context, "detail": "Invalid fallback record"})
            return Result("invalid", seconds, solver_seconds, stage, phase)
        mismatch = _replay_mismatch(raw.get("evidence"))
        if mismatch is not None:
            issues.append({"code": "replay_mismatch", **context, "detail": mismatch})
        if fallback == "preparation_error":
            issues.append({"code": "preparation_error", **context, "phase": raw["fallback"]["phase"],
                           "detail": raw["fallback"].get("detail")})
    result = Result(verdict, seconds, solver_seconds, stage, phase, fallback=fallback)
    if side == "baseline" and raw.get("evidence") is not None:
        issues.append({"code": "invalid_evidence", **context, "detail": "Unexpected baseline evidence"})
        return Result("invalid", seconds, solver_seconds, stage, phase)

    if verdict == "error":
        issues.append({"code": "tool_error", **context, "stage": stage, "phase": phase,
                       "returncode": returncode, "detail": detail})

    if verdict in PONO_RETURN_CODES:
        if phase != "solving" or returncode not in (0, PONO_RETURN_CODES[verdict]):
            issues.append({"code": "invalid_result", **context, "detail": "Invalid solver phase, stage, or exit status"})
            return Result("invalid", seconds, solver_seconds, stage, phase)
        if seconds > timeout_seconds:
            issues.append({"code": "late_verdict", **context, "verdict": verdict, "seconds": seconds})
            return Result("timeout", seconds, solver_seconds, stage, phase, late_verdict=verdict)
        if side == "constrained" and stage == "execution":
            error = _evidence_error(raw.get("evidence"), key[1], row["input_sha256"])
            if error is not None:
                issues.append({"code": "invalid_evidence", **context, "detail": error})
                return Result("invalid", seconds, solver_seconds, stage, phase)
    return result


def _skipped_result(row, key, skip_source, issues):
    """Accept a repetition not run because both sides of ``skip_source`` hit a resource limit.

    Each side repeats its source verdict (timeout or oom); the source is checked later.
    """
    context = _key_details(key)
    marker = {"reason": "paired_unsolved", "source_repetition": skip_source}
    sides = [row.get(side) for side in SIDES]
    if (skip_source is None or row.get("skipped") != marker or key[3] <= skip_source
            or any(not isinstance(raw, Mapping) or raw.get("verdict") not in UNSOLVED_LIMITS
                   or raw.get("stage") != "skipped" or raw.get("seconds") is not None
                   or raw.get("returncode") is not None for raw in sides)
            or sides[1].get("evidence") is not None):
        issues.append({"code": "invalid_skip", **context, "detail": "Invalid skipped repetition record"})
        return {side: Result("invalid") for side in SIDES}
    return {side: Result(raw["verdict"], stage="skipped", inferred=True) for side, raw in zip(SIDES, sides)}


def _check_skip_sources(trials, skip_source, issues):
    """Require each skipped side to repeat an executed resource-limit verdict of its source."""
    for key, pair in trials.items():
        if not any(result.inferred for result in pair.values()):
            continue
        source = trials.get((*key[:3], skip_source), {})
        if not all(side in source and source[side].verdict in UNSOLVED_LIMITS
                   and source[side].verdict == pair[side].verdict and not source[side].inferred
                   and source[side].stage in ("execution", "fallback") for side in SIDES):
            issues.append({"code": "invalid_skip", **_key_details(key),
                           "detail": f"Repetition {skip_source} does not match a paired resource limit"})
            trials[key] = {side: Result("invalid") for side in SIDES}


def _collect(rows, expected, order, timeout_seconds, bound, issues, skip_source=None, prepare_seconds=None):
    indexed, repeated, raw_count = _index_rows(rows, expected, issues)
    trials = {}
    hashes = defaultdict(set)
    for key in expected:
        row = indexed.get(key)
        if row is None:
            issues.append({"code": "missing_trial", **_key_details(key)})
            trials[key] = {side: Result("missing") for side in SIDES}
            continue
        if key in repeated:
            trials[key] = {side: Result("invalid") for side in SIDES}
            continue
        fields = []
        if row.get("baseline_first") is not order[key[3] - 1]:
            fields.append("baseline_first")
        if type(row.get("bound")) is not int or row["bound"] != bound:
            fields.append("bound")
        if not _seconds(row.get("timeout_seconds")) or row["timeout_seconds"] != timeout_seconds:
            fields.append("timeout_seconds")
        if not _digest(row.get("input_sha256")):
            fields.append("input_sha256")
        else:
            hashes[key[:2]].add(row["input_sha256"])
        if fields:
            issues.append({"code": "invalid_trial_settings", **_key_details(key), "fields": fields})
            trials[key] = {side: Result("invalid") for side in SIDES}
            continue
        if "skipped" in row:
            trials[key] = _skipped_result(row, key, skip_source, issues)
            continue
        trials[key] = {side: _read_result(row, key, side, timeout_seconds, issues, prepare_seconds)
                       for side in SIDES}
    _check_skip_sources(trials, skip_source, issues)
    conflicting_inputs = set()
    for (model, prop), digests in hashes.items():
        if len(digests) > 1:
            conflicting_inputs.add((model, prop))
            issues.append({"code": "input_digest_conflict", "model": model, "property_id": prop,
                           "digests": sorted(digests)})
    for key, pair in trials.items():
        if key[:2] in conflicting_inputs:
            trials[key] = {side: Result("invalid") if result.verdict != "missing" else result
                           for side, result in pair.items()}
    return trials, len(indexed), raw_count


def _verdict_conflicts(trials):
    by_property = defaultdict(lambda: defaultdict(list))
    for (model, prop, engine, rep), pair in trials.items():
        for side, result in pair.items():
            if result.verdict in DEFINITE:
                by_property[model, prop][result.verdict].append(
                    {"engine": engine, "repetition": rep, "side": side})
    return [{"code": "definite_verdict_conflict", "model": model, "property_id": prop, "observations": dict(verdicts)}
            for (model, prop), verdicts in by_property.items() if verdicts.keys() == DEFINITE]


def _per_side(results, penalty):
    outcomes = Counter(result.verdict for result in results)
    interruptions = Counter((result.verdict, result.stage, result.phase or "unrecorded")
                            for result in results if result.verdict in {"timeout", "oom", "error"})
    tool = [result.seconds for result in results if result.seconds is not None]
    solver = [result.solver_seconds for result in results if result.solver_seconds is not None]
    return {
        "outcomes": {outcome: outcomes[outcome] for outcome in OUTCOMES},
        "solved": sum(outcomes[verdict] for verdict in DEFINITE),
        "late_verdicts": sum(result.late_verdict is not None for result in results),
        "inferred_unsolved": sum(result.inferred for result in results),
        "fallbacks": {reason: sum(result.fallback == reason for result in results) for reason in FALLBACK_REASONS},
        "par2_seconds": fsum((result.seconds if result.verdict in DEFINITE else penalty) / len(results)
                             for result in results) if results else None,
        "tool_timing": {"samples": len(tool), "median_seconds": median(tool) if tool else None},
        "solver_timing": {"samples": len(solver), "median_seconds": median(solver) if solver else None},
        "limits_and_failures": [
            {"outcome": outcome, "stage": stage, "phase": phase, "trials": count}
            for (outcome, stage, phase), count in sorted(interruptions.items())
        ],
    }


def _metrics(pairs, penalty):
    counts = Counter()
    for pair in pairs:
        baseline, constrained = (pair[side].verdict for side in SIDES)
        if baseline in DEFINITE and constrained in DEFINITE:
            counts["both_definite"] += 1
            counts["definite_mismatch"] += baseline != constrained
        elif baseline in DEFINITE:
            counts["baseline_only_solved"] += 1
        elif constrained in DEFINITE:
            counts["constrained_only_solved"] += 1
    return {
        "trials": len(pairs),
        **{side: _per_side([pair[side] for pair in pairs], penalty) for side in SIDES},
        **{name: counts[name] for name in (
            "both_definite", "definite_mismatch", "baseline_only_solved", "constrained_only_solved")},
    }


def _summarize(rows, *, manifest, engines, order, timeout_seconds, bound, skip_source=None,
               prepare_seconds=None, memory_limit_mib=None, host_memory_mib=None):
    engines, order = tuple(engines), tuple(order)
    expected = _configuration(manifest, engines, order, timeout_seconds, bound)
    issues = []
    if skip_source is not None and (type(skip_source) is not int or not 1 <= skip_source < len(order)):
        raise ValueError("Expected a skip source repetition before the last repetition")
    if prepare_seconds is not None and (not _seconds(prepare_seconds) or not 0 < prepare_seconds < timeout_seconds):
        raise ValueError("Expected a preparation budget shorter than the timeout")
    trials, observed, raw_count = _collect(rows, expected, order, timeout_seconds, bound, issues, skip_source,
                                           prepare_seconds)
    conflicts = _verdict_conflicts(trials)
    issues.extend(conflicts)
    by_engine = {engine: [] for engine in engines}
    by_property = defaultdict(list)
    for (model, prop, engine, _), pair in trials.items():
        by_engine[engine].append(pair)
        by_property[model, prop, engine].append(pair)
    penalty = 2 * timeout_seconds
    return {
        "bound": bound,
        "timeout_seconds": timeout_seconds,
        "baseline_first": list(order),
        "skip_after_paired_unsolved_in_repetition": skip_source,
        "preparation_budget_seconds": prepare_seconds,
        "memory": {"limit_mib_per_invocation": memory_limit_mib, "host_mib": host_memory_mib},
        "timing": {
            "tool_seconds": "Supervisor wall time per side through observed completion or cutoff",
            "baseline_solver_seconds": "Wall time of completed direct Pono invocations, including parsing",
            "constrained_solver_seconds": None,
        },
        "coverage": {"models": len(manifest), "properties": sum(map(len, manifest.values())),
                     "expected_rows": len(expected), "observed_rows": observed, "raw_rows": raw_count},
        "errors": len(issues),
        "integrity_errors": sum(issue["code"] not in NONFATAL_ISSUES for issue in issues),
        "issues": issues,
        "definite_verdict_conflicts": len(conflicts),
        "overall": _metrics(list(trials.values()), penalty),
        "engines": {engine: _metrics(pairs, penalty) for engine, pairs in by_engine.items()},
        "properties": [
            {"model": model, "property_id": prop, "engine": engine, "trials": len(pairs),
             **{f"{side}_solved": sum(pair[side].verdict in DEFINITE for pair in pairs) for side in SIDES}}
            for (model, prop, engine), pairs in by_property.items()
        ],
    }


def _format_seconds(value):
    return "—" if value is None else f"{value:.4g}"


def _report(summary):
    coverage = summary["coverage"]
    timeout = summary["timeout_seconds"]
    lines = [
        "# End-to-end paired verification", "",
        f"Observed {coverage['observed_rows']:,} of {coverage['expected_rows']:,} scheduled pairs "
        f"across {coverage['properties']:,} properties in {coverage['models']:,} models. "
        f"Each side has a {timeout:g} s wall-clock budget and a solver bound of {summary['bound']:,}.",
        "",
        "## Outcomes and timing", "",
        "Tool time is the wall time for the whole side, including preparation and any "
        "extraction, replay, staging, and solving it performs. The baseline invokes Pono "
        "directly, so its completed Pono invocation times include parsing. The constrained "
        "tool's solver-only timing is unavailable. Sample counts accompany each median.",
        "",
        f"PAR-2 averages all scheduled trials. Each on-time SAT or UNSAT contributes its "
        f"tool time. Every other outcome contributes {2 * timeout:g} s.",
        "",
        *([f"When both sides of repetition {summary['skip_after_paired_unsolved_in_repetition']} end "
           "unsolved at the deadline or the memory limit, the later repetitions of that property and engine "
           "are not run. Each side repeats its recorded outcome with the PAR-2 penalty, has no timing "
           "samples, and appears with stage `skipped` under limits and failures.", ""]
          if summary["skip_after_paired_unsolved_in_repetition"] is not None else []),
        *([f"Each invocation, on either side, is limited to {summary['memory']['limit_mib_per_invocation']:,} MiB "
           "of sampled resident plus swapped memory"
           + (f" on a host with {summary['memory']['host_mib']:,} MiB in total" if summary['memory']['host_mib'] else "")
           + ". OOM means that this host's memory limit ended the invocation, not that the tool failed; "
           "with more memory such a property may be solved or time out instead. Several memory-heavy "
           "invocations running at once can also push the host into swap, which slows the timings of "
           "that period.", ""]
          if summary["memory"]["limit_mib_per_invocation"] is not None else []),
        *([f"The constrained tool falls back to direct Pono on the original input when its preparation "
           f"(startup, extraction, replay and staging) has not finished within "
           f"{summary['preparation_budget_seconds']:g} s, exceeds the memory limit, or fails. The fallback "
           "runs for the time left under the same deadline, so preparation time stays in the tool time.", ""]
          if summary["preparation_budget_seconds"] is not None else []),
        "| Engine | Side | Scheduled | SAT | UNSAT | Unknown | Timeout | OOM | Error | Missing | Invalid | "
        "PAR-2 (s) | Median tool (s) | Tool samples | Median solver (s) | Solver samples |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    scopes = [("All", summary["overall"]), *summary["engines"].items()]
    for engine, metrics in scopes:
        for side in SIDES:
            result = metrics[side]
            outcomes = " | ".join(f"{result['outcomes'][outcome]:,}" for outcome in OUTCOMES)
            tool, solver = result["tool_timing"], result["solver_timing"]
            lines.append(f"| {engine} | {side} | {metrics['trials']:,} | {outcomes} | "
                         f"{_format_seconds(result['par2_seconds'])} | {_format_seconds(tool['median_seconds'])} | "
                         f"{tool['samples']:,} | {_format_seconds(solver['median_seconds'])} | {solver['samples']:,} |")
    lines.extend([
        "", "## Paired outcomes", "",
        "| Engine | Both definite | Definite mismatch | Baseline only solved | Constrained only solved |",
        "|---|---:|---:|---:|---:|",
    ])
    for engine, metrics in scopes:
        lines.append(f"| {engine} | {metrics['both_definite']:,} | {metrics['definite_mismatch']:,} | "
                     f"{metrics['baseline_only_solved']:,} | {metrics['constrained_only_solved']:,} |")
    lines.extend(["", "## Constrained fallbacks", "",
                  "| Engine | Preparation timeout | Preparation OOM | Preparation error |", "|---|---:|---:|---:|"])
    for engine, metrics in scopes:
        counts = metrics["constrained"]["fallbacks"]
        lines.append(f"| {engine} | " + " | ".join(f"{counts[reason]:,}" for reason in FALLBACK_REASONS) + " |")
    lines.extend(["", "## Limits and failures", "",
                  "| Side | Outcome | Stage | Phase | Trials |", "|---|---|---|---|---:|"])
    for side in SIDES:
        for item in summary["overall"][side]["limits_and_failures"]:
            lines.append(f"| {side} | {item['outcome']} | {item['stage']} | {item['phase']} | {item['trials']:,} |")
    issue_counts = Counter(issue["code"] for issue in summary["issues"])
    lines.extend([
        "", f"Issues totaled {summary['errors']:,}, of which {summary['integrity_errors']:,} affect "
        "data integrity; tool errors, preparation errors and late verdicts are measured outcomes. "
        f"Definite verdicts conflict for {summary['definite_verdict_conflicts']:,} properties.", "",
        *(f"- {code.replace('_', ' ').capitalize()} ({count:,})" for code, count in sorted(issue_counts.items())),
        "", "[Summary data](end_to_end_summary.json) includes per-property solved counts and issue details.", "",
    ])
    return "\n".join(lines)


def write_summary(
    rows: Iterable[Mapping], destination: Path | str, *, manifest: dict[str, list[int]],
    engines: Iterable[str], order: Iterable[bool], timeout_seconds: float, bound: int,
    skip_source: int | None = None, prepare_seconds: float | None = None,
    memory_limit_mib: int | None = None, host_memory_mib: int | None = None,
) -> dict:
    """Write end-to-end JSON and Markdown summaries for the scheduled pairs.

    Repetitions start at one and follow the supplied baseline-first order.
    PAR-2 retains every scheduled side, including missing and invalid trials.
    The returned error count includes integrity issues and tool failures.
    With ``skip_source``, a repetition after it may be a skipped record when
    both sides of that source repetition timed out; it counts as a timeout.
    """
    summary = _summarize(rows, manifest=manifest, engines=engines, order=order,
                         timeout_seconds=timeout_seconds, bound=bound, skip_source=skip_source,
                         prepare_seconds=prepare_seconds, memory_limit_mib=memory_limit_mib,
                         host_memory_mib=host_memory_mib)
    output = Path(destination)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        data = Path(staging) / "end_to_end_summary.json"
        report = Path(staging) / "end_to_end_report.md"
        data.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        report.write_text(_report(summary), encoding="utf-8")
        data.replace(output / data.name)
        report.replace(output / report.name)
    return summary
