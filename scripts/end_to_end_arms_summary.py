"""Validate and summarize the one-hour, three-arm end-to-end study.

Each treatment time runs from launching the tool to Pono's verdict, so it includes
extraction, replay and staging. Where the tool reached solving, the summary also
compares solving alone (tool time minus its recorded preparation time).
"""

from __future__ import annotations

from collections import Counter, defaultdict
import json
from math import exp, fsum, log
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from scripts.invariant_summary import (ARMS, DEFINITE, NONFATAL_ISSUES, OUTCOMES, RATIO_FLOOR_SECONDS, TREATMENTS,
                                       UNSOLVED, VERDICTS, _arm_metrics, _conflicts, _fmt, _number, _paired)


FALLBACK_REASONS = ("preparation_timeout", "preparation_oom", "preparation_error")


def _read(row, arm, timeout, issues, context):
    """Return (verdict, seconds, solve_seconds, stage, fallback reason) for one arm of one row."""
    raw = row.get("arms", {}).get(arm)
    if not isinstance(raw, dict) or raw.get("verdict") not in VERDICTS:
        issues.append({"code": "invalid_result", **context, "arm": arm})
        return "invalid", None, None, None, None
    verdict, seconds, stage = raw["verdict"], raw.get("seconds"), raw.get("stage")
    if stage == "skipped":
        return verdict, None, None, stage, None
    allowed = ("execution",) if arm == "baseline" else ("execution", "fallback")
    if not _number(seconds) or stage not in allowed:
        issues.append({"code": "invalid_result", **context, "arm": arm})
        return "invalid", None, None, None, None
    reason = None
    solve = seconds
    if stage == "fallback":
        reason = (raw.get("fallback") or {}).get("reason")
        if reason not in FALLBACK_REASONS:
            issues.append({"code": "invalid_fallback", **context, "arm": arm})
            return "invalid", None, None, None, None
        solve = None
    elif arm != "baseline":
        evidence = raw.get("evidence") or {}
        prepared = evidence.get("preparation_seconds")
        if (raw.get("phase") != "solving" or evidence.get("arm") != arm or not _number(prepared)
                or evidence.get("input_sha256") != row.get("input_sha256")
                or evidence.get("staged_sha256") is None):
            issues.append({"code": "invalid_evidence", **context, "arm": arm})
            return "invalid", None, None, None, None
        solve = max(seconds - prepared, 0.0)
    if verdict in DEFINITE and seconds > timeout:
        verdict = "timeout"
    if verdict == "error":
        issues.append({"code": "tool_error", **context, "arm": arm, "detail": raw.get("detail")})
    return verdict, seconds, solve, stage, reason


def _collect(rows, manifest, engines, repetitions, timeout, skip_source, issues):
    expected = {(model, prop, engine, rep) for model, ids in manifest.items() for prop in ids
                for engine in engines for rep in range(1, repetitions + 1)}
    trials, evidence, seen = {}, {}, set()
    invalid = ("invalid", None, None, None, None)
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
            trials[key] = {arm: invalid for arm in ARMS}
            continue
        trials[key] = {arm: _read(row, arm, timeout, issues, context) for arm in ARMS}
        for arm in TREATMENTS:
            found = (row["arms"].get(arm) or {}).get("evidence")
            if found and found.get("counts") is not None:
                evidence.setdefault((key[0], key[1], arm), found)
        if "skipped" in row:
            source = trials.get((*key[:3], skip_source))
            if (row["skipped"] != {"reason": "all_arms_unsolved", "source_repetition": skip_source}
                    or key[3] <= skip_source or source is None
                    or any(source[arm][0] not in UNSOLVED or source[arm][0] != trials[key][arm][0] for arm in ARMS)):
                issues.append({"code": "invalid_skip", **context})
                trials[key] = {arm: invalid for arm in ARMS}
    for key in sorted(expected - seen):
        issues.append({"code": "missing_trial", **dict(zip(("model", "property_id", "engine", "repetition"), key))})
        trials[key] = {arm: ("missing", None, None, None, None) for arm in ARMS}
    return trials, evidence


def _solve_only(pairs):
    ratios = [treated[2] / base[1] for base, treated in pairs
              if base[0] in DEFINITE and treated[0] in DEFINITE and treated[2] is not None
              and base[1] is not None and base[1] >= RATIO_FLOOR_SECONDS]
    return {"ratio_samples": len(ratios),
            "geomean_time_ratio": exp(fsum(log(max(r, 1e-6)) for r in ratios) / len(ratios)) if ratios else None,
            "faster_by_20_percent": sum(r < 0.8 for r in ratios),
            "slower_by_20_percent": sum(r > 1.25 for r in ratios)}


def _scope(trials, keys, timeout):
    selected = [trials[key] for key in keys]
    pairs = {arm: [(t["baseline"], t[arm]) for t in selected] for arm in TREATMENTS}
    stages = {arm: Counter((t[arm][4] or t[arm][3]) for t in selected if t[arm][3] not in (None, "skipped"))
              for arm in TREATMENTS}
    return {"trials": len(selected),
            "arms": {arm: _arm_metrics([t[arm][:2] for t in selected], timeout) for arm in ARMS},
            "vs_baseline": {arm: _paired([(b[:2], x[:2]) for b, x in pairs[arm]]) for arm in TREATMENTS},
            "vs_baseline_solving_only": {arm: _solve_only(pairs[arm]) for arm in TREATMENTS},
            "treatment_stages": {arm: dict(stages[arm]) for arm in TREATMENTS}}


def _preparation(evidence, properties):
    totals = {arm: Counter() for arm in TREATMENTS}
    seconds = defaultdict(list)
    for (model, prop, arm), found in evidence.items():
        total = totals[arm]
        total["properties_with_evidence"] += 1
        for name, value in (found.get("counts") or {}).items():
            total[name] += value
        induction = found.get("induction") or {}
        total["properties_with_invariants"] += (found.get("counts") or {}).get("invariants_injected", 0) > 0
        total["vacuous"] += bool(induction.get("vacuous"))
        if _number(found.get("preparation_seconds")):
            seconds[arm].append(found["preparation_seconds"])
    return {arm: {**dict(totals[arm]), "properties": properties,
                  "median_preparation_seconds": median(seconds[arm]) if seconds[arm] else None,
                  "max_preparation_seconds": max(seconds[arm]) if seconds[arm] else None}
            for arm in TREATMENTS}


def _summarize(rows, *, manifest, engines, repetitions, timeout_seconds, skip_source, prepare_seconds,
               memory_limit_mib=None, host_memory_mib=None):
    issues = []
    trials, evidence = _collect(rows, manifest, tuple(engines), repetitions, timeout_seconds, skip_source, issues)
    conflicts = _conflicts({key: {arm: value[:2] for arm, value in arms.items()} for key, arms in trials.items()})
    issues.extend(conflicts)
    keys = sorted(trials)
    with_invariants = [k for k in keys
                       if (evidence.get((k[0], k[1], "induction")) or {}).get("counts", {})
                       .get("invariants_injected", 0) > 0]
    scopes = {"all": _scope(trials, keys, timeout_seconds),
              "with_invariants": _scope(trials, with_invariants, timeout_seconds)}
    for engine in engines:
        scopes[f"engine:{engine}"] = _scope(trials, [k for k in keys if k[2] == engine], timeout_seconds)
        scopes[f"with_invariants:{engine}"] = _scope(trials, [k for k in with_invariants if k[2] == engine],
                                                     timeout_seconds)
    return {"timeout_seconds": timeout_seconds, "repetitions": repetitions, "skip_source": skip_source,
            "prepare_seconds": prepare_seconds,
            "memory": {"limit_mib_per_invocation": memory_limit_mib, "host_mib": host_memory_mib},
            "ratio_floor_seconds": RATIO_FLOOR_SECONDS,
            "coverage": {"models": len(manifest), "properties": sum(map(len, manifest.values())),
                         "expected_rows": len(trials), "rows": len(rows)},
            "preparation": _preparation(evidence, sum(map(len, manifest.values()))),
            "errors": len(issues),
            "integrity_errors": sum(issue["code"] not in NONFATAL_ISSUES for issue in issues),
            "definite_verdict_conflicts": len(conflicts),
            "scopes": scopes, "issues": issues}


def _report(summary):
    mem = summary["memory"]
    lines = ["# One-hour end-to-end: baseline, induction, induction + implied", "",
             f"Each tool has {summary['timeout_seconds']:,} s of wall time from launch to verdict and "
             f"{_fmt(mem['limit_mib_per_invocation'])} MiB on a host with {_fmt(mem['host_mib'])} MiB. OOM means "
             "this host's memory limit ended the invocation. Treatment times include extraction, replay and staging; "
             f"a treatment that has not started solving after {summary['prepare_seconds']} s, exceeds the memory "
             "limit or fails before solving falls back to direct Pono for the time left.", "",
             "Arms: `baseline` is the single-property input; `induction` extracts model invariants on that input and "
             "adds `constraint C` for every one whose initiation and consecution replayed in Z3 and cvc5; `both` also "
             "extracts this property's implied facts and adds `constraint (bad or C)` for every replayed one.", "",
             f"When all arms end unsolved in repetition {summary['skip_source']}, later repetitions are recorded "
             "with the same outcomes and no times.", "",
             "## Preparation (first recorded evidence per property and arm)", "",
             "| | induction | both |", "|---|---:|---:|"]
    names = sorted(set().union(*(summary["preparation"][arm] for arm in TREATMENTS)))
    for name in names:
        lines.append(f"| {name.replace('_', ' ')} | " +
                     " | ".join(_fmt(summary["preparation"][arm].get(name)) for arm in TREATMENTS) + " |")
    for title, scope in summary["scopes"].items():
        lines += ["", f"## Scope: {title} ({scope['trials']:,} trials)", "",
                  "| Arm | Solved | SAT | UNSAT | Unknown | Timeout | OOM | Error | Missing | Invalid | PAR-2 (s) | "
                  "Median solved (s) |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for arm, metrics in scope["arms"].items():
            o = metrics["outcomes"]
            lines.append(f"| {arm} | {metrics['solved']:,} | " + " | ".join(f"{o[k]:,}" for k in OUTCOMES) +
                         f" | {_fmt(metrics['par2_seconds'])} | {_fmt(metrics['median_solved_seconds'])} |")
        lines += ["", "| Versus baseline (end to end) | Both solved | Only arm solved | Only baseline solved | "
                      "Ratio samples | Geomean time ratio | Faster >20% | Slower >20% |",
                  "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for arm, p in scope["vs_baseline"].items():
            lines.append(f"| {arm} | {p['both_solved']:,} | {p['only_treatment_solved']:,} | "
                         f"{p['only_baseline_solved']:,} | {p['ratio_samples']:,} | {_fmt(p['geomean_time_ratio'])} | "
                         f"{p['faster_by_20_percent']:,} | {p['slower_by_20_percent']:,} |")
        lines += ["", "| Versus baseline (solving only) | Ratio samples | Geomean time ratio | Faster >20% | "
                      "Slower >20% | Treatment stages |", "|---|---:|---:|---:|---:|---|"]
        for arm, p in scope["vs_baseline_solving_only"].items():
            stages = ", ".join(f"{k} {v:,}" for k, v in sorted(scope["treatment_stages"][arm].items())) or "—"
            lines.append(f"| {arm} | {p['ratio_samples']:,} | {_fmt(p['geomean_time_ratio'])} | "
                         f"{p['faster_by_20_percent']:,} | {p['slower_by_20_percent']:,} | {stages} |")
    codes = Counter(issue["code"] for issue in summary["issues"])
    lines += ["", f"Issues: {summary['errors']:,}, of which {summary['integrity_errors']:,} affect integrity. "
              f"Definite verdict conflicts: {summary['definite_verdict_conflicts']:,}.", "",
              *(f"- {code} ({count:,})" for code, count in sorted(codes.items())), ""]
    return "\n".join(lines)


def write_summary(rows, destination, **settings) -> dict:
    summary = _summarize(list(rows), **settings)
    output = Path(destination)
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as staging:
        data, report = Path(staging) / "end_to_end_arms_summary.json", Path(staging) / "end_to_end_arms_report.md"
        data.write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n")
        report.write_text(_report(summary))
        data.replace(output / data.name)
        report.replace(output / report.name)
    return summary
