"""Validate and summarize the three-arm invariant study."""

from __future__ import annotations

from collections import Counter, defaultdict
import json
from math import exp, fsum, log
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory


ARMS = ("baseline", "induction", "both")
TREATMENTS = ("induction", "both")
DEFINITE = {"sat", "unsat"}
VERDICTS = ("sat", "unsat", "unknown", "timeout", "oom", "error")
OUTCOMES = (*VERDICTS, "missing", "invalid")
UNSOLVED = {"timeout", "oom"}
# Pairs where the baseline needed at least this long enter the time ratios.
RATIO_FLOOR_SECONDS = 0.5
# Measured tool behaviour that is reported but does not invalidate the run.
NONFATAL_ISSUES = frozenset({"tool_error"})


def _number(value):
    return type(value) in (int, float) and value >= 0


def _read(row, arm, timeout, issues, context):
    raw = row.get("arms", {}).get(arm)
    if not isinstance(raw, dict) or raw.get("verdict") not in VERDICTS:
        issues.append({"code": "invalid_result", **context, "arm": arm})
        return "invalid", None
    verdict, seconds = raw["verdict"], raw.get("seconds")
    if raw.get("stage") == "skipped":
        return verdict, None
    if not _number(seconds) or raw.get("stage") != "execution":
        issues.append({"code": "invalid_result", **context, "arm": arm})
        return "invalid", None
    if verdict in DEFINITE and seconds > timeout:
        return "timeout", seconds
    if verdict == "error":
        issues.append({"code": "tool_error", **context, "arm": arm, "detail": raw.get("detail")})
    return verdict, seconds


def _collect(rows, manifest, engines, repetitions, timeout, skip_source, issues):
    expected = {(model, prop, engine, rep) for model, ids in manifest.items() for prop in ids
                for engine in engines for rep in range(1, repetitions + 1)}
    trials, seen = {}, set()
    for row in rows:
        key = (row.get("model"), row.get("property_id"), row.get("engine"), row.get("repetition"))
        context = dict(zip(("model", "property_id", "engine", "repetition"), key))
        if key not in expected:
            issues.append({"code": "unexpected_trial", **context})
            continue
        if key in seen:
            issues.append({"code": "duplicate_trial", **context})
            continue
        seen.add(key)
        if row.get("timeout_seconds") != timeout:
            issues.append({"code": "invalid_trial_settings", **context})
            trials[key] = {arm: ("invalid", None) for arm in ARMS}
            continue
        trials[key] = {arm: _read(row, arm, timeout, issues, context) for arm in ARMS}
        if "skipped" in row:
            source = trials.get((*key[:3], skip_source))
            if (row["skipped"] != {"reason": "all_arms_unsolved", "source_repetition": skip_source}
                    or key[3] <= skip_source or source is None
                    or any(source[arm][0] not in UNSOLVED or source[arm][0] != trials[key][arm][0] for arm in ARMS)):
                issues.append({"code": "invalid_skip", **context})
                trials[key] = {arm: ("invalid", None) for arm in ARMS}
    for key in sorted(expected - seen):
        issues.append({"code": "missing_trial", **dict(zip(("model", "property_id", "engine", "repetition"), key))})
        trials[key] = {arm: ("missing", None) for arm in ARMS}
    return trials


def _conflicts(trials):
    found = defaultdict(lambda: defaultdict(list))
    for (model, prop, engine, rep), arms in trials.items():
        for arm, (verdict, _) in arms.items():
            if verdict in DEFINITE:
                found[model, prop][verdict].append({"engine": engine, "repetition": rep, "arm": arm})
    return [{"code": "definite_verdict_conflict", "model": model, "property_id": prop,
             "observations": dict(verdicts)} for (model, prop), verdicts in found.items() if len(verdicts) > 1]


def _arm_metrics(results, timeout):
    outcomes = Counter(verdict for verdict, _ in results)
    times = [seconds for verdict, seconds in results if verdict in DEFINITE]
    return {"outcomes": {name: outcomes[name] for name in OUTCOMES},
            "solved": sum(outcomes[name] for name in DEFINITE),
            "par2_seconds": fsum((s if v in DEFINITE else 2 * timeout) for v, s in results) / len(results)
            if results else None,
            "median_solved_seconds": median(times) if times else None}


def _paired(pairs):
    """Compare one treatment arm with the baseline on the same trials."""
    counts = Counter()
    ratios = []
    for base, treated in pairs:
        if base[0] in DEFINITE and treated[0] in DEFINITE:
            counts["both_solved"] += 1
            if base[1] is not None and treated[1] is not None and base[1] >= RATIO_FLOOR_SECONDS:
                ratios.append(treated[1] / base[1])
        elif treated[0] in DEFINITE:
            counts["only_treatment_solved"] += 1
        elif base[0] in DEFINITE:
            counts["only_baseline_solved"] += 1
    return {**{name: counts[name] for name in ("both_solved", "only_treatment_solved", "only_baseline_solved")},
            "ratio_samples": len(ratios),
            "geomean_time_ratio": exp(fsum(map(log, ratios)) / len(ratios)) if ratios else None,
            "faster_by_20_percent": sum(r < 0.8 for r in ratios),
            "slower_by_20_percent": sum(r > 1.25 for r in ratios)}


def _scope(trials, keys, timeout):
    selected = [trials[key] for key in keys]
    return {"trials": len(selected),
            "arms": {arm: _arm_metrics([t[arm] for t in selected], timeout) for arm in ARMS},
            "vs_baseline": {arm: _paired([(t["baseline"], t[arm]) for t in selected]) for arm in TREATMENTS}}


def _preparation(prepared):
    induction = Counter()
    implied = Counter()
    statuses = Counter()
    injected = {}
    for model in prepared:
        stats = model["induction"]
        statuses[f"induction:{stats['status']}"] += 1
        induction["models"] += 1
        induction["accepted"] += stats.get("accepted", 0)
        induction["replayed"] += stats.get("replayed", 0)
        induction["models_with_invariants"] += stats.get("replayed", 0) > 0
        induction["vacuous_models"] += bool(stats.get("vacuous"))
        for prop in model["properties"]:
            statuses[f"implied:{prop['implied']['status']}"] += 1
            implied["properties"] += 1
            implied["accepted"] += prop["implied"].get("accepted", 0)
            implied["eligible"] += prop["implied"].get("eligible", 0)
            for name, value in prop["counts"].items():
                (induction if name.startswith("invariants") else implied)[name] += value
            injected[prop["model"], prop["property_id"]] = prop["counts"]
    return {"induction": dict(induction), "implied": dict(implied), "statuses": dict(statuses)}, injected


def _summarize(rows, prepared, *, manifest, engines, repetitions, timeout_seconds, skip_source,
               memory_limit_mib=None, host_memory_mib=None):
    issues = []
    trials = _collect(rows, manifest, tuple(engines), repetitions, timeout_seconds, skip_source, issues)
    conflicts = _conflicts(trials)
    issues.extend(conflicts)
    preparation, injected = _preparation(prepared)
    keys = sorted(trials)
    with_invariants = [k for k in keys if injected.get(k[:2], {}).get("invariants_injected", 0) > 0]
    scopes = {"all": _scope(trials, keys, timeout_seconds),
              "with_invariants": _scope(trials, with_invariants, timeout_seconds)}
    for engine in engines:
        scopes[f"engine:{engine}"] = _scope(trials, [k for k in keys if k[2] == engine], timeout_seconds)
        scopes[f"with_invariants:{engine}"] = _scope(trials, [k for k in with_invariants if k[2] == engine],
                                                     timeout_seconds)
    return {"timeout_seconds": timeout_seconds, "repetitions": repetitions, "skip_source": skip_source,
            "memory": {"limit_mib_per_invocation": memory_limit_mib, "host_mib": host_memory_mib},
            "ratio_floor_seconds": RATIO_FLOOR_SECONDS,
            "coverage": {"models": len(manifest), "properties": sum(map(len, manifest.values())),
                         "expected_rows": len(trials), "rows": len(rows)},
            "preparation": preparation,
            "errors": len(issues),
            "integrity_errors": sum(issue["code"] not in NONFATAL_ISSUES for issue in issues),
            "definite_verdict_conflicts": len(conflicts),
            "scopes": scopes, "issues": issues}


def _fmt(value, digits=3):
    return "—" if value is None else (f"{value:,}" if isinstance(value, int) else f"{value:.{digits}g}")


def _report(summary):
    prep, mem = summary["preparation"], summary["memory"]
    lines = ["# Model invariants and implied facts in Pono", "",
             f"Each Pono invocation has {summary['timeout_seconds']} s and {_fmt(mem['limit_mib_per_invocation'])} MiB "
             f"on a host with {_fmt(mem['host_mib'])} MiB. OOM means this host's memory limit ended the "
             "invocation, not that the tool failed. Preparation (extraction and replay) is not timed as solving.",
             "",
             "Arms: `baseline` is the single-property input; `induction` adds `constraint C` for every model "
             "invariant whose initiation and consecution replayed in Z3 and cvc5; `both` also adds "
             "`constraint (bad or C)` for every replayed property-implied fact.", "",
             f"When all arms end unsolved in repetition {summary['skip_source']}, later repetitions are recorded "
             "with the same outcomes and no times.", "",
             "## Preparation", "",
             "| | Value |", "|---|---:|"]
    for group in ("induction", "implied"):
        for name, value in sorted(prep[group].items()):
            lines.append(f"| {group}: {name.replace('_', ' ')} | {value:,} |")
    for name, value in sorted(prep["statuses"].items()):
        lines.append(f"| status {name} | {value:,} |")
    for title, scope in summary["scopes"].items():
        lines += ["", f"## Scope: {title} ({scope['trials']:,} trials)", "",
                  "| Arm | Solved | SAT | UNSAT | Unknown | Timeout | OOM | Error | Missing | Invalid | PAR-2 (s) | Median solved (s) |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for arm, metrics in scope["arms"].items():
            o = metrics["outcomes"]
            lines.append(f"| {arm} | {metrics['solved']:,} | " + " | ".join(f"{o[k]:,}" for k in OUTCOMES) +
                         f" | {_fmt(metrics['par2_seconds'])} | {_fmt(metrics['median_solved_seconds'])} |")
        lines += ["", "| Versus baseline | Both solved | Only arm solved | Only baseline solved | Ratio samples | "
                      "Geomean time ratio | Faster >20% | Slower >20% |", "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for arm, p in scope["vs_baseline"].items():
            lines.append(f"| {arm} | {p['both_solved']:,} | {p['only_treatment_solved']:,} | "
                         f"{p['only_baseline_solved']:,} | {p['ratio_samples']:,} | {_fmt(p['geomean_time_ratio'])} | "
                         f"{p['faster_by_20_percent']:,} | {p['slower_by_20_percent']:,} |")
    codes = Counter(issue["code"] for issue in summary["issues"])
    lines += ["", f"Issues: {summary['errors']:,}, of which {summary['integrity_errors']:,} affect integrity. "
              f"Definite verdict conflicts: {summary['definite_verdict_conflicts']:,}.", "",
              *(f"- {code} ({count:,})" for code, count in sorted(codes.items())), ""]
    return "\n".join(lines)


def write_summary(rows, prepared, destination, **settings) -> dict:
    summary = _summarize(list(rows), prepared, **settings)
    output = Path(destination)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        data, report = Path(staging) / "invariant_summary.json", Path(staging) / "invariant_report.md"
        data.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
        report.write_text(_report(summary))
        data.replace(output / data.name)
        report.replace(output / report.name)
    return summary
