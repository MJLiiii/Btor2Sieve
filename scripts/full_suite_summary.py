"""Summarize repeated, paired Pono trials on the public benchmark manifest."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
import json
from math import fsum, isfinite
from pathlib import Path, PurePosixPath
import re
from statistics import geometric_mean, median
from tempfile import TemporaryDirectory


ENGINES = ("ic3ia", "ind")
VARIANTS = ("baseline", "constrained")
SOLVED = {"sat", "unsat"}
PRE_EXECUTION_ERRORS = {"prep_error", "invocation_error"}
OUTCOMES = ("sat", "unsat", "timeout", "unknown", "error", "prep_error", "invocation_error")
EXTRACTION_LIMITS = {"cpu-limit", "wall-limit", "memory-limit"}
SUBSET_LABELS = {
    "all": "All properties",
    "injected": "Constraints injected",
    "no_constraints": "Zero constraints",
    "extraction_limit_fallback": "Extraction-limit fallback",
}
CAV_SPLIT = re.compile(r"(.+)-b[0-9]+\.btor2")


def _outcome(result: Mapping, location: str) -> tuple[str, float | None]:
    verdict = result.get("verdict", result.get("status"))
    seconds = result["seconds"]
    stage = result.get("stage")
    if stage in PRE_EXECUTION_ERRORS:
        if verdict not in ("error", stage):
            raise ValueError(f"Invalid verdict {verdict!r} for stage {stage!r} in {location}")
        verdict = stage
    if verdict not in OUTCOMES:
        raise ValueError(f"Invalid verdict {verdict!r} in {location}")
    if seconds is not None and (type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0):
        raise ValueError(f"Invalid solver time {seconds!r} in {location}")
    if seconds is None and (verdict in SOLVED or stage == "execution"):
        raise ValueError(f"Missing solver time for executed trial in {location}")
    if seconds is not None and verdict in PRE_EXECUTION_ERRORS:
        raise ValueError(f"Unexpected solver time for {verdict!r} in {location}")
    return verdict, seconds


def _coverage_keys(trials, properties, engines, repetitions):
    expected = {(model, prop, engine, rep) for model, ids in properties.items() for prop in ids
                for engine in engines for rep in range(1, repetitions + 1)}
    unexpected = sorted(trials.keys() - expected)
    missing = sorted(expected - trials.keys())
    if unexpected or missing:
        issues = []
        if unexpected:
            issues.append(f"Unexpected trial keys ({len(unexpected)}): {unexpected[:3]!r}")
        if missing:
            issues.append(f"Missing trial keys ({len(missing)}): {missing[:3]!r}")
        raise ValueError(". ".join(issues))
    return len(expected)


def _collect_trials(rows, manifest, engines, repetitions, timeout_seconds):
    trials = {}
    observed_properties = defaultdict(set)
    for row in rows:
        model, prop, engine, rep = (row[k] for k in ("model", "property_id", "engine", "repetition"))
        key = (model, prop, engine, rep)
        if not isinstance(model, str) or not isinstance(engine, str) or type(prop) is not int or type(rep) is not int:
            raise ValueError(f"Invalid trial key {key!r}")
        if key in trials:
            raise ValueError(f"Duplicate trial key {key!r}")
        if "timeout_seconds" in row and row["timeout_seconds"] != timeout_seconds:
            raise ValueError(f"Unexpected timeout {row['timeout_seconds']!r} in {key!r}. Expected {timeout_seconds!r}")
        constraints = row.get("constraints", row.get("constraint_count"))
        status = row["extraction_status"]
        if type(constraints) is not int or constraints < 0:
            raise ValueError(f"Invalid injected constraint count {constraints!r} in {key!r}")
        if not isinstance(status, str) or not status:
            raise ValueError(f"Invalid extraction status {status!r} in {key!r}")
        outcomes = {variant: _outcome(row[variant], f"{key!r} {variant}") for variant in VARIANTS}
        trials[key] = {**outcomes, "constraints": constraints, "extraction_status": status}
        observed_properties[model].add(prop)

    properties = observed_properties if manifest is None else manifest
    for model, ids in properties.items():
        if any(type(prop) is not int for prop in ids) or len(set(ids)) != len(ids):
            raise ValueError(f"Expected unique integer property IDs for {model!r}")
    expected_rows = _coverage_keys(trials, properties, engines, repetitions)
    grouped = defaultdict(list)
    for key, trial in sorted(trials.items()):
        grouped[key[:3]].append(trial)
    return grouped, properties, expected_rows


def _pair_metrics(key, trials, penalty):
    model, prop, engine = key
    configurations = {(row["constraints"], row["extraction_status"]) for row in trials}
    if len(configurations) != 1:
        raise ValueError(f"Changed extraction status or injected constraint count across repetitions for {key!r}")
    constraints, extraction_status = configurations.pop()
    pair = {"model": model, "property_id": prop, "engine": engine, "trials": len(trials),
            "constraints": constraints, "extraction_status": extraction_status}
    verdicts = set()
    for variant in VARIANTS:
        results = [row[variant] for row in trials]
        counts = Counter(verdict for verdict, _ in results)
        verdicts.update(SOLVED.intersection(counts))
        stable = len(counts) == 1 and counts.keys() <= SOLVED
        pair[f"{variant}_outcomes"] = {outcome: counts[outcome] for outcome in OUTCOMES}
        pair[f"{variant}_solved_all_trials"] = stable
        pair[f"{variant}_untimed_trials"] = sum(seconds is None for _, seconds in results)
        pair[f"{variant}_par2_total_seconds"] = fsum(
            seconds if verdict in SOLVED else penalty for verdict, seconds in results)

    pair["comparable"] = len(verdicts) == 1 and all(pair[f"{v}_solved_all_trials"] for v in VARIANTS)
    pair["cross_trial_verdict_conflict"] = verdicts == SOLVED
    for variant in VARIANTS:
        pair[f"{variant}_median_seconds"] = median(row[variant][1] for row in trials) if pair["comparable"] else None
    baseline = pair["baseline_median_seconds"]
    constrained = pair["constrained_median_seconds"]
    pair["speedup"] = baseline / constrained if baseline and constrained else None

    solved_pairs = Counter()
    for row in trials:
        baseline_verdict, constrained_verdict = (row[v][0] for v in VARIANTS)
        jointly_solved = baseline_verdict in SOLVED and constrained_verdict in SOLVED
        solved_pairs["discordant"] += jointly_solved and baseline_verdict != constrained_verdict
        solved_pairs["baseline_only"] += baseline_verdict in SOLVED and constrained_verdict not in SOLVED
        solved_pairs["constrained_only"] += constrained_verdict in SOLVED and baseline_verdict not in SOLVED
    pair["discordant_trials"] = solved_pairs["discordant"]
    pair["baseline_only_solved_trials"] = solved_pairs["baseline_only"]
    pair["constrained_only_solved_trials"] = solved_pairs["constrained_only"]
    return pair


def _aggregate(pairs):
    row_count = sum(pair["trials"] for pair in pairs)
    speedups = [pair["speedup"] for pair in pairs if pair["speedup"] is not None]
    metrics = {
        "rows": row_count,
        "pairs": len(pairs),
        "comparable_pairs": sum(pair["comparable"] for pair in pairs),
        "pairs_in_geomean": len(speedups),
        "geomean_speedup": geometric_mean(speedups) if speedups else None,
        "discordant_trials": sum(pair["discordant_trials"] for pair in pairs),
        "cross_trial_verdict_conflicts": sum(pair["cross_trial_verdict_conflict"] for pair in pairs),
        "extraction_statuses": dict(sorted(Counter(pair["extraction_status"] for pair in pairs).items())),
    }
    for variant in VARIANTS:
        counts = {outcome: sum(p[f"{variant}_outcomes"][outcome] for p in pairs) for outcome in OUTCOMES}
        metrics[f"{variant}_outcomes"] = counts
        metrics[f"{variant}_solved_trials"] = sum(counts[outcome] for outcome in SOLVED)
        for field in ("only_solved_trials", "solved_all_trials", "untimed_trials"):
            metrics[f"{variant}_{field}"] = sum(pair[f"{variant}_{field}"] for pair in pairs)
        total = fsum(pair[f"{variant}_par2_total_seconds"] for pair in pairs)
        metrics[f"{variant}_par2_seconds"] = total / row_count if row_count else None
    baseline = metrics["baseline_par2_seconds"]
    constrained = metrics["constrained_par2_seconds"]
    metrics["par2_speedup"] = baseline / constrained if constrained else None
    return metrics


def _by_engine(pairs, engines):
    grouped = {engine: [] for engine in engines}
    for pair in pairs:
        grouped[pair["engine"]].append(pair)
    result = {}
    for engine, items in grouped.items():
        zero = [p for p in items if p["constraints"] == 0]
        result[engine] = {
            "all": _aggregate(items),
            "injected": _aggregate([p for p in items if p["constraints"] > 0]),
            "no_constraints": _aggregate(zero),
            "extraction_limit_fallback": _aggregate([p for p in zero if p["extraction_status"] in EXTRACTION_LIMITS]),
        }
    return result


def _definite_verdict_conflicts(pairs):
    by_property = defaultdict(set)
    for pair in pairs:
        verdicts = by_property[pair["model"], pair["property_id"]]
        for variant in VARIANTS:
            verdicts.update(v for v in SOLVED if pair[f"{variant}_outcomes"][v])
    return [{"model": model, "property_id": prop}
            for (model, prop), verdicts in sorted(by_property.items()) if verdicts == SOLVED]


def _infer_cav_splits(properties):
    splits = set()
    for model, ids in properties.items():
        parts = PurePosixPath(model).parts
        if len(parts) != 6 or parts[:3] != ("cav18", "2018", "single") or len(ids) != 1:
            continue
        track, design, filename = parts[3:]
        match = CAV_SPLIT.fullmatch(filename)
        if match and match[1] == design:
            source = f"cav18/2018/multi/{track}/{design}.btor2"
            if next(iter(ids)) in properties.get(source, ()):
                splits.add(model)
    return splits


def summarize_full_suite(
    rows: Iterable[Mapping], *, timeout_seconds: float, repetitions: int = 4,
    manifest: Mapping[str, list[int]] | None = None, split_models: Iterable[str] | None = None,
    engines: tuple[str, ...] = ENGINES,
) -> dict:
    """Check trial coverage and summarize solver-only timing and all-suite PAR-2.

    A manifest maps benchmark-relative filenames to BTOR2 bad IDs. Without one,
    the expected grid uses the model/property cases present in the trial rows.
    ``split_models`` can identify validated CAV split counterparts explicitly.
    """
    if type(repetitions) is not int or repetitions < 1:
        raise ValueError("Repetitions must be a positive integer")
    if not engines or len(set(engines)) != len(engines):
        raise ValueError("Expected a nonempty list of unique engines")
    if type(timeout_seconds) not in (int, float) or timeout_seconds <= 0 or not isfinite(2 * timeout_seconds):
        raise ValueError("Timeout must be positive and finite with a finite PAR-2 penalty")

    grouped, properties, expected_rows = _collect_trials(rows, manifest, engines, repetitions, timeout_seconds)
    pairs = [_pair_metrics(key, trials, 2 * timeout_seconds) for key, trials in grouped.items()]
    conflicts = _definite_verdict_conflicts(pairs)
    splits = _infer_cav_splits(properties) if split_models is None else set(split_models)
    if unknown := sorted(splits - properties.keys()):
        raise ValueError(f"Unknown split models: {unknown!r}")
    deduplicated = [pair for pair in pairs if pair["model"] not in splits]
    property_count = sum(len(ids) for ids in properties.values())
    return {
        "timeout_seconds": timeout_seconds,
        "repetitions": repetitions,
        "coverage": {"source": "manifest" if manifest is not None else "trial rows", "models": len(properties),
                     "properties": property_count, "rows": sum(p["trials"] for p in pairs),
                     "expected_rows": expected_rows},
        "engines": _by_engine(pairs, engines),
        "definite_verdict_conflicts": len(conflicts),
        "conflicting_properties": conflicts,
        "cav_split_sensitivity": {
            "source": "model path and property ID" if split_models is None else "manifest split metadata",
            "excluded_models": sorted(splits),
            "removed_models": len(splits),
            "removed_properties": sum(len(properties[model]) for model in splits),
            "removed_rows": sum(p["trials"] for p in pairs) - sum(p["trials"] for p in deduplicated),
            "engines": _by_engine(deduplicated, engines),
        },
        "pairs": pairs,
    }


def _formatted(value, suffix=""):
    return "—" if value is None else f"{value:.4g}{suffix}"


def _timing_table(engines, subsets):
    lines = [
        "| Engine | Scope | Properties | Baseline solved all reps | Constrained solved all reps | "
        "Matching pairs in geomean | Solver geomean | Baseline PAR-2 (s) | Constrained PAR-2 (s) | PAR-2 speedup |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for engine, groups in engines.items():
        for subset in subsets:
            m = groups[subset]
            lines.append(f"| {engine} | {SUBSET_LABELS[subset]} | {m['pairs']:,} | "
                         f"{m['baseline_solved_all_trials']:,} | {m['constrained_solved_all_trials']:,} | "
                         f"{m['pairs_in_geomean']:,} | {_formatted(m['geomean_speedup'], '×')} | "
                         f"{_formatted(m['baseline_par2_seconds'])} | {_formatted(m['constrained_par2_seconds'])} | "
                         f"{_formatted(m['par2_speedup'], '×')} |")
    return lines


def _report(summary):
    coverage = summary["coverage"]
    engines = summary["engines"]
    timeout = summary["timeout_seconds"]
    lines = [
        "# Full public-suite speedup", "",
        f"Coverage spans {coverage['models']:,} models and {coverage['properties']:,} model-property cases "
        f"from the {coverage['source']}. The dataset contains all {coverage['rows']:,} expected paired trials, "
        f"with {summary['repetitions']} repetitions per engine and a {timeout:g} s timeout per Pono call.", "",
        "## Solver timing and PAR-2", "",
        "A property is solved in all repetitions for a variant if every run returns the same definite verdict. "
        "The solver geomean uses one ratio of baseline to constrained median wall time per property, with "
        "matching SAT or UNSAT across both variants and all repetitions, and positive medians. "
        "Pono wall time includes parsing. Extraction and model preparation are outside the timed calls.", "",
        f"PAR-2 averages every scheduled trial, using measured time for SAT or UNSAT and {2 * timeout:g} s "
        "(twice the timeout) for every other outcome, including untimed failures. "
        "Both speedup columns use baseline time divided by constrained time. "
        "The extraction-limit fallback rows are included in the zero-constraint subset.", "",
        *_timing_table(engines, SUBSET_LABELS), "",
        "## Trial outcomes", "",
        "| Engine | Variant | Scheduled | Solved | Timeout | Unknown | Error | Prep error | Invocation error | Untimed |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for engine, groups in engines.items():
        metrics = groups["all"]
        for variant in VARIANTS:
            counts = metrics[f"{variant}_outcomes"]
            unsolved = " | ".join(f"{counts[outcome]:,}" for outcome in OUTCOMES if outcome not in SOLVED)
            lines.append(f"| {engine} | {variant} | {metrics['rows']:,} | {metrics[f'{variant}_solved_trials']:,} | "
                         f"{unsolved} | {metrics[f'{variant}_untimed_trials']:,} |")
    lines += [
        "", "| Engine | Baseline-only solved trials | Constrained-only solved trials | Conflicting trials | "
        "Conflicting property/engine pairs |",
        "|---|---:|---:|---:|---:|",
    ]
    for engine, groups in engines.items():
        m = groups["all"]
        lines.append(f"| {engine} | {m['baseline_only_solved_trials']:,} | {m['constrained_only_solved_trials']:,} | "
                     f"{m['discordant_trials']:,} | {m['cross_trial_verdict_conflicts']:,} |")
    sensitivity = summary["cav_split_sensitivity"]
    lines += [
        "", f"**Conflicting definite verdicts across variants, repetitions, or engines** occurred for "
        f"{summary['definite_verdict_conflicts']:,} model-property cases. "
        "The paired timing calculation uses verdict agreement within each engine.", "",
        "## CAV split sensitivity", "",
        f"Using {sensitivity['source']}, this analysis removes {sensitivity['removed_models']:,} "
        f"split counterparts covering {sensitivity['removed_properties']:,} model-property cases and "
        f"{sensitivity['removed_rows']:,} paired trials.", "",
        *_timing_table(sensitivity["engines"], ("all", "injected")), "",
        "[Summary data](full_suite_summary.json) records per-property outcomes, median times, "
        "extraction statuses and the split exclusions.", "",
    ]
    return "\n".join(lines)


def write_full_suite_summary(
    rows: Iterable[Mapping], output_dir: Path | str, *, timeout_seconds: float, repetitions: int = 4,
    manifest: Mapping[str, list[int]] | None = None, split_models: Iterable[str] | None = None,
    engines: tuple[str, ...] = ENGINES,
) -> dict:
    """Write the Markdown report and JSON data to the run's output directory."""
    summary = summarize_full_suite(rows, timeout_seconds=timeout_seconds, repetitions=repetitions,
                                   manifest=manifest, split_models=split_models, engines=engines)
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        data = Path(staging) / "full_suite_summary.json"
        report = Path(staging) / "full_suite_report.md"
        data.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        report.write_text(_report(summary), encoding="utf-8")
        data.replace(output / data.name)
        report.replace(output / report.name)
    return summary
