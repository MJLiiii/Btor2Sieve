"""Audit the SV-COMP 2027 full-suite rerun from its saved evidence."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path, PurePosixPath
import re


ENGINES = ("ic3ia", "ind")
SIDES = ("baseline", "constrained")
ABBA = (True, False, False, True)
BOUND = 1000
BACKENDS = ("z3", "cvc5")
LIMITS = {"cpu-limit", "memory-limit", "wall-limit"}
STATUSES = LIMITS | {"completed", "failed"}
DEFINITE = {"sat", "unsat"}
EXIT_CODES = {"sat": {0}, "unsat": {0, 1}, "unknown": {0, 255}}
TOOL_ERRORS = {"error", "prep_error", "invocation_error"}
OUTCOMES = ("sat", "unsat", "timeout", "unknown", "error", "prep_error", "invocation_error", "invalid")
SHAS = {
    "rerun": "8d1906b951033dfe07beecee48ced5d2674d4644870dc36b507229dcc1bd52cd",
    "parent": "5e5b26d6eb718a548d3db62d7de75d66eb5db5bf1b81a28ae541803dcb14d3e6",
}
TIMEOUTS = {"rerun": 60, "parent": 10}
# Archived parent crashes and the single, same-input SV-COMP 2027 follow-up
# documented in pono-upgrade-review-2026-11-27.md. Order matches that report.
PRIOR_CHECKS = (
    ("m0003", 181, "constrained", "timeout"),
    ("m0003", 197, "constrained", "timeout"),
    ("m0003", 215, "baseline", "timeout"),
    ("m0020", 177, "constrained", "timeout"),
    ("m0027", 215, "baseline", "timeout"),
    ("m0028", 221, "constrained", "unsat"),
)


def add(issues, kind, **location):
    issues[kind].append(location)


def read_object(path, issues, source, **location):
    try:
        with path.open(encoding="utf-8") as stream:
            value = json.load(stream)
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value
    except (OSError, ValueError) as error:
        add(issues, "unreadable_artifact", source=source, file=str(path), error=str(error), **location)
        return {}


def check(issues, kind, expected, observed, **location):
    if observed != expected:
        add(issues, kind, **location, expected=expected, observed=observed)


def object_fields(value):
    return value if isinstance(value, dict) else {}


def count(value):
    return type(value) is int and value >= 0


def case_id(key):
    return dict(model=key[0], property_id=key[1])


def trial_id(key):
    return {**case_id(key), "engine": key[2], "repetition": key[3]}


def manifest_models(path, source, issues):
    manifest = read_object(path, issues, source)
    check(issues, "manifest_schema", 1, manifest.get("schema_version"), source=source)
    entries = manifest.get("models")
    if not isinstance(entries, dict) or not entries:
        add(issues, "missing_manifest_inventory", source=source)
        return {}
    valid = {}
    for model, entry in entries.items():
        if not isinstance(entry, dict):
            add(issues, "bad_manifest_entry", source=source, model=model)
            continue
        ids = entry.get("bad_ids")
        if (not isinstance(ids, list) or not all(type(prop) is int and prop > 0 for prop in ids)
                or len(ids) != len(set(ids)) or not re.fullmatch("[0-9a-f]{64}", str(entry.get("sha256")))):
            add(issues, "bad_manifest_entry", source=source, model=model)
            continue
        valid[model] = entry
    expected = {"models": len(valid), "bad_properties": sum(len(e["bad_ids"]) for e in valid.values())}
    for field_name, total in expected.items():
        check(issues, "manifest_count", total, object_fields(manifest.get("counts")).get(field_name),
              source=source, field=field_name)
    return valid


def property_keys(models):
    return {(model, prop) for model, entry in models.items() for prop in entry["bad_ids"]}


def check_protocol(root, source, models, issues):
    protocol = read_object(root / "protocol.json", issues, source)
    settings = dict(engines=list(ENGINES), repetitions=len(ABBA), baseline_first=list(ABBA),
                    timeout_seconds=TIMEOUTS[source], bound=BOUND, models=len(models),
                    properties=len(property_keys(models)))
    for name, expected in settings.items():
        check(issues, "protocol_setting", expected, protocol.get(name), source=source, field=name)
    identity = object_fields(protocol.get("pono"))
    check(issues, "pono_identity", SHAS[source], identity.get("sha256"), source=source)
    try:
        contents = (root / "inputs.json").read_bytes()
        check(issues, "manifest_digest", sha256(contents).hexdigest(), protocol.get("manifest_sha256"),
              source=source)
    except OSError:
        pass  # The manifest read already recorded the missing or unreadable file.
    return protocol


def check_extraction_binding(root, protocol, issues):
    for field_name, filename in (("extraction_status_sha256", "implied-constraints/run-status.json"),
                                 ("evaluation_sha256", "evaluation.json")):
        path = root / filename
        try:
            digest = sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue  # The extraction reader records the input error.
        check(issues, "extraction_receipt_digest", digest, protocol.get(field_name), file=filename)


def read_outcome(result):
    """Normalize the actual invocation state independently of the pair's consistency flag."""
    if not isinstance(result, dict):
        return "invalid", "missing or invalid result"
    verdict, stage = result.get("verdict"), result.get("stage")
    seconds, returncode = result.get("seconds"), result.get("returncode")
    if stage in ("prep_error", "invocation_error"):
        if verdict == "error" and seconds is None and returncode is None:
            return stage, None
        return "invalid", "invalid pre-execution result"
    if stage != "execution" or verdict not in ("sat", "unsat", "unknown", "timeout", "error"):
        return "invalid", "unrecognized execution outcome"
    if type(seconds) not in (int, float) or not isfinite(seconds) or seconds < 0:
        return "invalid", "invalid execution duration"
    if verdict in EXIT_CODES and (type(returncode) is not int or returncode not in EXIT_CODES[verdict]):
        return "invalid", "verdict incompatible with exit code"
    if verdict == "timeout" and returncode is not None:
        return "invalid", "timeout has an exit code"
    return verdict, None


AGREEMENT_COUNTS = ("rows", "both_definite", "agree", "disagree", "both_inconclusive",
                    "baseline_only_definite", "constrained_only_definite", "pairs_with_tool_error",
                    "pairs_with_invalid_result")


def agreement_counts(counts):
    return {**{key: counts[key] for key in AGREEMENT_COUNTS},
            "agreement_fraction": counts["agree"] / counts["both_definite"] if counts["both_definite"] else None}


@dataclass
class TrialEvidence:
    verdicts: dict = field(default_factory=lambda: defaultdict(dict))
    configurations: dict = field(default_factory=lambda: defaultdict(dict))
    tracked: dict = field(default_factory=lambda: defaultdict(list))
    prep_cases: set = field(default_factory=set)
    tool_errors: dict = field(default_factory=lambda: defaultdict(list))
    sides: dict = field(default_factory=lambda: defaultdict(Counter))
    agreements: dict = field(default_factory=lambda: defaultdict(Counter))
    seen: dict = field(default_factory=dict)
    rows: int = 0

    def outcomes(self, engine):
        return {side: {name: self.sides[engine, side][name] for name in OUTCOMES} for side in SIDES}


def collect_trial(stream, source, models, tracked, evidence, issues):
    for line_number, line in enumerate(stream, 1):
        evidence.rows += 1
        if line_number % 1000 == 0:
            print(f"Audit {source}: {line_number} paired trial rows read", flush=True)
        try:
            row = json.loads(line)
        except ValueError as error:
            add(issues, "invalid_trial", source=source, line=line_number, reason=str(error))
            continue
        if not isinstance(row, dict):
            add(issues, "invalid_trial", source=source, line=line_number, reason="expected an object")
            continue

        model, prop, engine, rep = (row.get(k) for k in ("model", "property_id", "engine", "repetition"))
        valid_case = isinstance(model, str) and type(prop) is int
        valid_key = valid_case and isinstance(engine, str) and type(rep) is int
        key = (model, prop, engine, rep)
        case = (model, prop)
        location = {"source": source, "line": line_number}
        if valid_key:
            location.update(trial_id(key))
            if key in evidence.seen:
                add(issues, "duplicate_trial", **location, first_line=evidence.seen[key])
            evidence.seen.setdefault(key, line_number)
            if 1 <= rep <= len(ABBA) and row.get("baseline_first") is not ABBA[rep - 1]:
                add(issues, "trial_order", **location, expected_baseline_first=ABBA[rep - 1])
        else:
            add(issues, "invalid_trial_key", **location)
        engine_label = engine if isinstance(engine, str) and engine in ENGINES else "unexpected_engine"
        for name, expected in (("bound", BOUND), ("timeout_seconds", TIMEOUTS[source])):
            check(issues, "trial_setting", expected, row.get(name), **location, field=name)

        status, injected, unsupported = (row.get(k) for k in
                                        ("extraction_status", "constraints", "constraints_unsupported"))
        if not (isinstance(status, str) and status in STATUSES and count(injected) and count(unsupported)):
            add(issues, "invalid_constraint_counts", **location)
        elif valid_case:
            evidence.configurations[case].setdefault((status, injected, unsupported), line_number)
            if status in LIMITS | {"failed"} and (injected or unsupported):
                add(issues, "nonempty_fallback", **location, status=status,
                    injected=injected, unsupported=unsupported)
            if source == "parent" and model in models:
                check(issues, "parent_extraction_status", models[model].get("extraction_status"), status, **location)

        outcomes = []
        for side in SIDES:
            result = row.get(side)
            outcome, reason = read_outcome(result)
            outcomes.append(outcome)
            evidence.sides[engine_label, side][outcome] += 1
            if reason is not None:
                add(issues, "invalid_solver_result", **location, side=side, reason=reason)
            elif result["verdict"] == "error":
                error_key = (*case, engine_label, side, outcome) if valid_case else (None, None, engine_label, side, outcome)
                evidence.tool_errors[error_key].append({"line": line_number, "repetition": rep,
                                                        "returncode": result.get("returncode")})
                if outcome == "prep_error" and valid_case:
                    evidence.prep_cases.add(case)
            if valid_case and outcome in DEFINITE:
                evidence.verdicts[case].setdefault(outcome, {"line": line_number, "engine": engine, "side": side,
                                                             "repetition": rep})
            if valid_case and isinstance(engine, str) and (*case, engine, side) in tracked:
                evidence.tracked[(*case, engine, side)].append({"line": line_number, "repetition": rep,
                                                                "verdict": outcome,
                                                                "returncode": result.get("returncode")
                                                                if isinstance(result, dict) else None})

        baseline, constrained = outcomes
        agreement = evidence.agreements[engine_label]
        agreement["rows"] += 1
        if baseline in DEFINITE and constrained in DEFINITE:
            agreement["both_definite"] += 1
            agreement["agree" if baseline == constrained else "disagree"] += 1
        elif baseline in DEFINITE:
            agreement["baseline_only_definite"] += 1
        elif constrained in DEFINITE:
            agreement["constrained_only_definite"] += 1
        else:
            agreement["both_inconclusive"] += 1
        agreement["pairs_with_tool_error"] += bool(TOOL_ERRORS.intersection(outcomes))
        agreement["pairs_with_invalid_result"] += "invalid" in outcomes


def audit_trials(root, source, models, tracked, protocol, issues):
    evidence = TrialEvidence()
    try:
        with (root / "verification-trials.jsonl").open(encoding="utf-8") as stream:
            collect_trial(stream, source, models, tracked, evidence, issues)
    except (OSError, UnicodeError) as error:
        add(issues, "unreadable_artifact", source=source, file="verification-trials.jsonl", error=str(error))

    properties = property_keys(models)
    expected = {(*case, engine, rep) for case in properties for engine in ENGINES for rep in range(1, len(ABBA) + 1)}
    missing = expected - evidence.seen.keys()
    extra = evidence.seen.keys() - expected
    for key in sorted(missing):
        add(issues, "missing_trial", source=source, **trial_id(key))
    for key in sorted(extra):
        add(issues, "unexpected_trial", source=source, line=evidence.seen[key], **trial_id(key))
    conflicts = [{**case_id(case), "witnesses": verdicts} for case, verdicts in sorted(evidence.verdicts.items())
                 if verdicts.keys() == DEFINITE]
    for case, configs in sorted(evidence.configurations.items()):
        if len(configs) != 1:
            entries = [dict(status=status, injected=injected, unsupported=unsupported, line=line)
                       for (status, injected, unsupported), line in configs.items()]
            add(issues, "changed_property_configuration", source=source, **case_id(case), configurations=entries)

    coverage = dict(models=len(models), properties=len(properties), rows=evidence.rows, expected_rows=len(expected))
    summary = read_object(root / "full_suite_summary.json", issues, source)
    reported_coverage = object_fields(summary.get("coverage"))
    for key, value in dict(**coverage, source="manifest").items():
        check(issues, "summary_disagreement", value, reported_coverage.get(key),
              source=source, field=f"coverage.{key}")
    for key, value in (("timeout_seconds", TIMEOUTS[source]), ("repetitions", len(ABBA)),
                       ("definite_verdict_conflicts", len(conflicts)),
                       ("conflicting_properties", [{k: c[k] for k in ("model", "property_id")} for c in conflicts])):
        check(issues, "summary_disagreement", value, summary.get(key), source=source, field=key)
    reported_engines = object_fields(summary.get("engines"))
    for engine in ENGINES:
        reported = object_fields(object_fields(reported_engines.get(engine)).get("all"))
        for side, outcomes in evidence.outcomes(engine).items():
            check(issues, "summary_disagreement", {k: outcomes[k] for k in OUTCOMES if k != "invalid"},
                  reported.get(f"{side}_outcomes"), source=source, field=f"{engine}.{side}_outcomes")

    totals = dict(coverage, unique_trial_keys=len(evidence.seen), missing_trial_keys=len(missing),
                  unexpected_trial_keys=len(extra), observed_property_cases=len({key[:2] for key in evidence.seen}))
    tool_errors = [{"model": model, "property_id": prop, "engine": engine, "side": side, "outcome": outcome,
                    "observations": observations}
                   for (model, prop, engine, side, outcome), observations in evidence.tool_errors.items()]
    agreements = dict(evidence.agreements)
    agreements["all"] = sum(agreements.values(), Counter())
    return {
        "coverage": totals,
        "pono": protocol.get("pono"),
        "timeout_seconds": TIMEOUTS[source],
        "outcomes": {engine: evidence.outcomes(engine) for engine in
                     dict.fromkeys((*ENGINES, *(engine for engine, _ in evidence.sides)))},
        "agreement": {engine: agreement_counts(agreements.get(engine, Counter()))
                      for engine in dict.fromkeys((*ENGINES, *agreements))},
        "definite_conflicts": conflicts,
        "tool_error_invocations": sum(len(group["observations"]) for group in tool_errors),
        "tool_errors": tool_errors,
    }, evidence


def report_rows(report, key, issues, **location):
    value = report.get(key)
    if not isinstance(value, list):
        add(issues, "extraction_evidence", **location, field=key, reason="expected an array")
        return []
    if any(not isinstance(row, dict) for row in value):
        add(issues, "extraction_evidence", **location, field=key, reason="expected object entries")
    return [row for row in value if isinstance(row, dict)]


def benchmark_key(filename, benchmark_root):
    if not isinstance(filename, str) or not filename:
        return None
    path = PurePosixPath(filename)
    if not path.is_absolute():
        return str(path) if ".." not in path.parts else None
    try:
        return str(path.relative_to(benchmark_root)) if benchmark_root else None
    except ValueError:
        return None


def add_obligation(obligations, obligation_id, expected, kind, issues, **location):
    if not isinstance(obligation_id, str) or obligation_id in obligations:
        add(issues, "invalid_extraction_obligation", **location, id=obligation_id)
    else:
        obligations[obligation_id] = (expected, kind)


def inspect_model(directory, item, receipt, totals, issues, **location):
    report = read_object(directory / "results.json", issues, "extraction", **location)
    models, summaries, records, errors = (report_rows(report, key, issues, **location)
                                          for key in ("models", "summaries", "records", "errors")) if report else (
                                              [], [], [], [])
    if errors:
        add(issues, "extraction_report_errors", **location, count=len(errors),
            reasons=[str(row.get("error"))[:250] for row in errors[:3]])
    totals["models"] += len(models)
    totals["scopes"] += len(summaries)
    check(issues, "extraction_model_count", 1, len(models), **location)
    expected_ids = item["bad_ids"]
    entry = models[0] if models else {}
    report_id = entry.get("id")
    check(issues, "extraction_source", item["sha256"], entry.get("sha256"), **location)
    check(issues, "extraction_source_path", receipt.get("path"), entry.get("path"), **location)
    frontend = object_fields(object_fields(report.get("frontend")).get("pono"))
    check(issues, "extraction_pono_identity", SHAS["rerun"], frontend.get("sha256"), **location)

    scopes = report_rows(entry, "scopes", issues, **location) if models else []
    for name, rows in (("scopes", scopes), ("summaries", summaries)):
        props = [row.get("property_id") for row in rows]
        if any(type(prop) is not int for prop in props) or sorted(props) != sorted(expected_ids):
            add(issues, "extraction_property_coverage", **location, field=name,
                expected=expected_ids, observed=props)
    partial = []
    for row in summaries:
        search = object_fields(row.get("search"))
        if search.get("complete") is not True or search.get("validation_complete") is not True:
            partial.append({"property_id": row.get("property_id"), "search_complete": search.get("complete"),
                            "validation_complete": search.get("validation_complete"),
                            "reason": str(search.get("reason") or "")[:250]})
    if partial:
        add(issues, "partial_extraction", **location, scopes=partial)

    obligations = {}
    for scope in scopes:
        add_obligation(obligations, f"{report_id}:{scope.get('name')}:hypothesis",
                       scope.get("hypothesis_result"), "hypothesis", issues, **location)
    eligible = Counter()
    counts = {"candidates": Counter(), "reuse": Counter()}
    for record in records:
        prop, status = record.get("property_id"), record.get("status")
        if (record.get("model_id") != report_id or type(prop) is not int or prop not in expected_ids
                or status not in ("accepted", "rejected", "unknown", "vacuous")):
            add(issues, "invalid_extraction_record", **location, id=record.get("id"))
            continue
        counts["reuse" if record.get("reuse_from") else "candidates"][status] += 1
        if status == "accepted":
            check(issues, "accepted_obligation_status", "unsat", record.get("solver_result"),
                  **location, id=record.get("id"))
            add_obligation(obligations, record.get("id"), "unsat", "implication", issues, **location)
            if not record.get("syntactically_same_as_hypothesis"):
                eligible[prop] += 1
    return eligible, counts, obligations, bool(partial), len(errors)


def inspect_replay(path, backend, receipt, obligations, report_errors, protocol, issues, **location):
    replay = read_object(path, issues, "extraction", **location)
    checks = report_rows(replay, "checks", issues, **location) if replay else []
    by_status = Counter()
    seen = set()
    repeat_ids = 0
    failures = 0
    mismatched_flags = 0
    examples = []
    for row in checks:
        obligation_id, actual = row.get("id"), row.get("status")
        expected, kind = obligations.get(obligation_id, (None, None)) if isinstance(obligation_id, str) else (None, None)
        duplicate = isinstance(obligation_id, str) and obligation_id in seen
        repeat_ids += duplicate
        if isinstance(obligation_id, str):
            seen.add(obligation_id)
        by_status[actual if actual in ("sat", "unsat", "unknown", "error", "timeout") else "invalid"] += 1
        matched = (expected in ("sat", "unsat") and actual == expected and row.get("expected") == expected
                   and row.get("kind") == kind)
        mismatched_flags += row.get("matches") is not True
        if not matched or row.get("matches") is not True or duplicate:
            failures += 1
            if len(examples) < 5:
                examples.append({"id": obligation_id, "expected": expected, "status": actual,
                                 "expected_kind": kind, "kind": row.get("kind"),
                                 "reason": str(row.get("reason") or "")[:250]})
    counters = {"checked": len(checks), "mismatched": mismatched_flags, "incomplete_run_errors": report_errors}
    version = protocol.get("z3_solver" if backend == "z3" else "cvc5")
    wrong_fields = [key for key, value in {"backend": backend, "solver_version": version, **counters}.items()
                    if replay.get(key) != value]
    timeout_key = "timeout" if backend == "z3" else "tlimit-per"
    if object_fields(replay.get("solver_options")).get(timeout_key) != 5000:
        wrong_fields.append(f"solver_options.{timeout_key}")
    missing = obligations.keys() - seen
    extra = seen - obligations.keys()
    code = object_fields(object_fields(receipt.get("replay")).get(backend)).get("returncode")
    if (code != 0 or not checks or failures or missing or extra or wrong_fields or report_errors):
        add(issues, "replay_failure", **location, backend=backend, returncode=code,
            **counters, failed_checks=failures, duplicate_ids=repeat_ids, missing_checks=len(missing),
            unexpected_checks=len(extra), incorrect_fields=wrong_fields, outcomes=dict(by_status),
            examples=examples, other_failed_checks=failures - len(examples), missing_examples=sorted(missing)[:5])
        failed = True
    else:
        failed = False
    return counters, by_status, failed


def audit_extraction(root, models, protocol, issues):
    evaluation = read_object(root / "evaluation.json", issues, "extraction")
    configuration = object_fields(evaluation.get("configuration"))
    method = object_fields(object_fields(evaluation.get("runs")).get("implied"))
    implied = root / "implied-constraints"
    status = read_object(implied / "run-status.json", issues, "extraction")
    root_path = configuration.get("benchmarks")
    check(issues, "extraction_benchmark_root", protocol.get("benchmark_root"), root_path, source="extraction")
    benchmark_root = PurePosixPath(root_path) if isinstance(root_path, str) else None
    inputs = evaluation.get("input_files")
    index = Counter(benchmark_key(path, benchmark_root) for path in inputs) if isinstance(inputs, list) else Counter()
    check(issues, "evaluation_model_count", len(models), evaluation.get("benchmarks"), source="extraction")
    for model, occurrences in index.items():
        if model not in models or occurrences != 1:
            add(issues, "evaluation_input_coverage", model=model, occurrences=occurrences)
    for model in sorted(models.keys() - index.keys()):
        add(issues, "evaluation_input_coverage", model=model, occurrences=0)
    receipts = report_rows(status, "models", issues, source="extraction")
    settings = object_fields(method.get("effective_settings"))
    check(issues, "replay_backends", sorted(BACKENDS),
          sorted(settings["replay_backends"]) if isinstance(settings.get("replay_backends"), list)
          and all(isinstance(b, str) for b in settings["replay_backends"]) else settings.get("replay_backends"),
          source="extraction")
    statuses = Counter()
    record_counts = {"candidates": Counter(), "reuse": Counter()}
    replay_totals = {backend: Counter() for backend in BACKENDS}
    replay_outcomes = {backend: Counter() for backend in BACKENDS}
    totals = Counter()
    resource_limits = []
    by_model = {}
    seen_ids = set()
    eligible_by_case = {}
    for number, receipt in enumerate(receipts, 1):
        if number % 50 == 0:
            print(f"Audit extraction: {number}/{len(receipts)} model receipts read", flush=True)
        model = benchmark_key(receipt.get("path"), benchmark_root)
        model_id = receipt.get("id")
        state = receipt.get("status")
        location = dict(model=model or receipt.get("path"), model_id=model_id)
        if not isinstance(state, str) or state not in STATUSES:
            add(issues, "unfinished_extraction", **location, status=state)
            state = "invalid"
        statuses[state] += 1
        if model not in models or model in by_model:
            add(issues, "extraction_receipt_coverage", **location, reason="unexpected or duplicate model")
            continue
        by_model[model] = state
        if not isinstance(model_id, str) or not re.fullmatch(r"m\d+", model_id) or model_id in seen_ids:
            add(issues, "invalid_extraction_receipt_id", **location)
            continue
        seen_ids.add(model_id)
        if state in LIMITS:
            limit_reason = object_fields(receipt.get("resources")).get("exceeded")
            check(issues, "resource_limit_reason", state, limit_reason, **location)
            resource_limits.append({**location, "status": state,
                                    "discarded_obligations": receipt.get("discarded_obligations", 0)})
            continue
        if state == "failed" or receipt.get("returncode") != 0 or receipt.get("error"):
            add(issues, "extraction_worker_failure", **location, status=state,
                returncode=receipt.get("returncode"), reason=str(receipt.get("error") or "")[:250])
        directory = implied / "models" / model_id
        eligible, counts, obligations, partial, report_errors = inspect_model(
            directory, models[model], receipt, totals, issues, **location)
        totals["partial_models"] += partial
        for kind, by_status in counts.items():
            record_counts[kind].update(by_status)
        failures = False
        for backend in BACKENDS:
            counters, by_status, failed = inspect_replay(
                directory / f"replay-{backend}.json", backend, receipt, obligations, report_errors,
                protocol, issues, **location)
            replay_totals[backend].update(counters)
            replay_outcomes[backend].update(by_status)
            failures |= failed
        totals["models_with_replay_failure"] += failures
        if state == "completed":
            for prop in models[model]["bad_ids"]:
                eligible_by_case[model, prop] = eligible[prop]

    for model in sorted(models.keys() - by_model.keys()):
        add(issues, "extraction_receipt_coverage", model=model, reason="missing model")
    totals["candidate_records"] = sum(record_counts["candidates"].values())
    totals["reuse_records"] = sum(record_counts["reuse"].values())
    for name, expected in (("models", totals["models"]), ("scopes", totals["scopes"]),
                           ("candidates", totals["candidate_records"]), ("outcomes", dict(statuses)),
                           ("counts", dict(record_counts["candidates"])), ("reuse", dict(record_counts["reuse"]))):
        check(issues, "evaluation_disagreement", expected, method.get(name), field=name)
    for name, expected in (("total", len(models)), ("completed", len(receipts))):
        check(issues, "evaluation_receipt_count", expected, status.get(name), field=name)
    for backend, counters in replay_totals.items():
        published = object_fields(object_fields(method.get("replay")).get(backend))
        for name in ("checked", "mismatched", "incomplete_run_errors"):
            check(issues, "evaluation_disagreement", counters[name], published.get(name), field=f"replay.{backend}.{name}")
    return {
        "model_statuses": dict(statuses), "resource_limits": resource_limits,
        "counts": {key: totals[key] for key in ("models", "scopes", "candidate_records", "reuse_records",
                                                "partial_models", "models_with_replay_failure")},
        "record_outcomes": dict(record_counts),
        "replay": {backend: {**{key: replay_totals[backend][key] for key in
                               ("checked", "mismatched", "incomplete_run_errors")},
                             "outcomes": dict(replay_outcomes[backend])}
                   for backend in BACKENDS},
    }, by_model, eligible_by_case


def audit_constraints(models, evidence, states, eligible, issues):
    groups = Counter()
    totals = Counter()
    unsupported_cases = []
    for case in sorted(property_keys(models)):
        configs = evidence.configurations.get(case, {})
        if len(configs) != 1:
            groups["missing_or_ambiguous"] += 1
            continue
        (status, injected, unsupported), line = next(iter(configs.items()))
        location = {**case_id(case), "line": line}
        check(issues, "trial_extraction_status", states.get(case[0]), status, **location)
        prep_error = case in evidence.prep_cases
        eligible_count = eligible.get(case)
        if eligible_count is not None and not prep_error:
            check(issues, "constraint_count_disagreement", eligible_count, injected + unsupported, **location)
        if unsupported:
            unsupported_cases.append({**location, "constraints": unsupported})
        totals["injected"] += injected
        totals["unsupported"] += unsupported
        if status in LIMITS:
            group = "resource_limit_fallback"
        elif status == "failed":
            group = "failed_extraction_fallback"
        elif prep_error:
            group = "staging_failure"
        elif injected:
            group = "injected"
        elif unsupported:
            group = "unsupported_only"
        else:
            group = "no_eligible_constraints"
        groups[group] += 1
        totals["zero_injected"] += injected == 0
    return {"properties": {name: groups[name] for name in (
                "injected", "no_eligible_constraints", "unsupported_only", "resource_limit_fallback",
                "failed_extraction_fallback", "staging_failure", "missing_or_ambiguous")},
            "zero_injected_properties": totals["zero_injected"],
            "injected_constraints": totals["injected"], "unsupported_constraints": totals["unsupported"],
            "unsupported_properties": unsupported_cases}


def compare_versions(parent_models, rerun_models, parent, rerun, issues):
    comparable = set()
    for model in sorted(parent_models.keys() | rerun_models.keys()):
        old, new = parent_models.get(model), rerun_models.get(model)
        if old is None or new is None:
            add(issues, "changed_corpus", model=model, in_parent=old is not None, in_rerun=new is not None)
            continue
        if (old["sha256"] != new["sha256"] or set(old["bad_ids"]) != set(new["bad_ids"])
                or old.get("split_of") != new.get("split_of")):
            add(issues, "changed_corpus", model=model, parent_sha256=old["sha256"], rerun_sha256=new["sha256"],
                parent_bad_ids=old["bad_ids"], rerun_bad_ids=new["bad_ids"],
                parent_split_of=old.get("split_of"), rerun_split_of=new.get("split_of"))
            continue
        comparable.update((model, prop) for prop in new["bad_ids"])

    def classify(witnesses):
        if not witnesses:
            return "unresolved"
        if len(witnesses) == 2:
            return "conflict"
        return next(iter(witnesses))

    transitions = defaultdict(Counter)
    flips = []
    for case in sorted(comparable):
        before, after = (ev.verdicts.get(case, {}) for ev in (parent, rerun))
        old, new = classify(before), classify(after)
        transitions[old][new] += 1
        if old != new and old in DEFINITE and new in DEFINITE:
            flips.append({**case_id(case), "parent": {old: before[old]}, "rerun": {new: after[new]}})
    orders = ("sat", "unsat", "unresolved", "conflict")
    return {"matched_properties": len(comparable), "definite_flips": flips,
            "transitions": {old: {new: transitions[old][new] for new in orders} for old in orders}}


def prior_check_receipts(foci, parent, rerun):
    def observations(evidence, key):
        return [
            {"repetition": rep, "observations": [row for row in evidence.tracked.get(key, [])
                                                 if row["repetition"] == rep]}
            for rep in range(1, len(ABBA) + 1)
        ]

    return [{**case_id(key), "historical_id": model_id, "engine": key[2], "side": key[3],
             "prior_svcomp27_at_10s": old_verdict,
             "parent_at_10s": observations(parent, key), "rerun_at_60s": observations(rerun, key)}
            for key, model_id, old_verdict in foci]


def audit(run, extraction, parent):
    issues = defaultdict(list)
    models = manifest_models(run / "inputs.json", "rerun", issues)
    parent_models = manifest_models(parent / "inputs.json", "parent", issues)
    parent_ids = {item.get("historical_id"): model for model, item in parent_models.items()
                  if isinstance(item.get("historical_id"), str)}
    foci = []
    for historical_id, prop, side, verdict in PRIOR_CHECKS:
        model = parent_ids.get(historical_id)
        if model is None or prop not in parent_models[model]["bad_ids"]:
            add(issues, "missing_prior_check_identity", historical_id=historical_id, property_id=prop, side=side)
        else:
            foci.append(((model, prop, "ic3ia", side), historical_id, verdict))
    tracked = {key for key, _, _ in foci}
    rerun_protocol = check_protocol(run, "rerun", models, issues)
    parent_protocol = check_protocol(parent, "parent", parent_models, issues)
    check_extraction_binding(extraction, rerun_protocol, issues)
    current, rerun_evidence = audit_trials(run, "rerun", models, tracked, rerun_protocol, issues)
    earlier, parent_evidence = audit_trials(parent, "parent", parent_models, tracked, parent_protocol, issues)
    extraction_audit, statuses, eligible = audit_extraction(extraction, models, rerun_protocol, issues)
    for source, counts, protocol in (("rerun", Counter(statuses.values()), rerun_protocol),
                                     ("parent", Counter(item.get("extraction_status") for item in parent_models.values()
                                                        if isinstance(item.get("extraction_status"), str)),
                                      parent_protocol)):
        check(issues, "protocol_extraction_status", dict(counts), protocol.get("extraction_status"), source=source)
    constraints = audit_constraints(models, rerun_evidence, statuses, eligible, issues)
    versions = compare_versions(parent_models, models, parent_evidence, rerun_evidence, issues)
    anomalous = (issues or current["definite_conflicts"] or earlier["definite_conflicts"]
                 or versions["definite_flips"] or current["tool_error_invocations"] or constraints["unsupported_constraints"])
    status = "anomalies" if anomalous else "clean"
    return {"schema_version": 1, "status": status,
            "sources": {"rerun": str(run), "extraction": str(extraction), "parent": str(parent)},
            "rerun": current, "parent": earlier, "extraction": extraction_audit, "constraints": constraints,
            "cross_version": versions, "prior_ic3ia_checks": prior_check_receipts(foci, parent_evidence, rerun_evidence),
            "evidence_issue_counts": {kind: len(items) for kind, items in sorted(issues.items())},
            "evidence_issues": dict(sorted(issues.items()))}


def markdown(result):
    def cell(text):
        return str(text).replace("|", r"\|").replace("\n", " ")

    def sequence(entries):
        return ", ".join("/".join(row["verdict"] for row in item["observations"]) or "missing"
                         for item in entries)

    lines = ["# Full-suite correctness audit", "",
             f"**Audit status:** {result['status']}. [Case-level evidence and raw-trial line numbers](audit.json).",
             "", "## Coverage and solver identity", "",
             "| Run | Timeout per invocation | Models | Properties | Observed / expected pairs | Pono SHA-256 |",
             "|---|---:|---:|---:|---:|---|"]
    for label in ("rerun", "parent"):
        entry = result[label]
        coverage = entry["coverage"]
        identity = object_fields(entry["pono"])
        lines.append(f"| {label} | {entry['timeout_seconds']} s | {coverage['models']} | {coverage['properties']} | "
                     f"{coverage['rows']} / {coverage['expected_rows']} | `{cell(identity.get('sha256'))}` |")
    lines.extend(["", "## Verdict agreement", "",
                  "Both inconclusive means neither side returned SAT or UNSAT and includes solver tool errors. "
                  "The tool-error column counts pairs with at least one such error.",
                  "", "| Run | Engine | Both definite | Agree / both definite | Disagree | Baseline only definite | "
                  "Constrained only definite | Both inconclusive | Pairs with tool errors |",
                  "|---|---|---:|---:|---:|---:|---:|---:|---:|"])
    for label in ("rerun", "parent"):
        for engine, counts in result[label]["agreement"].items():
            ratio = (f"{counts['agree']} / {counts['both_definite']}" if counts["both_definite"]
                     else "0 / 0 (unavailable)")
            lines.append(f"| {label} | {engine} | {counts['both_definite']} | {ratio} | {counts['disagree']} | "
                         f"{counts['baseline_only_definite']} | {counts['constrained_only_definite']} | "
                         f"{counts['both_inconclusive']} | {counts['pairs_with_tool_error']} |")
    lines.extend(["", "| Run | Engine | Side | SAT | UNSAT | Timeout | Unknown | "
                  "Execution error | Preparation error | Invocation error | Invalid |",
                  "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"])
    for label in ("rerun", "parent"):
        for engine, sides in result[label]["outcomes"].items():
            for side, outcomes in sides.items():
                columns = " | ".join(str(outcomes[key]) for key in OUTCOMES)
                lines.append(f"| {label} | {engine} | {side} | {columns} |")

    versions = result["cross_version"]
    lines.extend(["", "## Definite verdicts by property", "",
                  f"- Rerun SAT/UNSAT contradictions across all engines, sides, or repeats "
                  f"**{len(result['rerun']['definite_conflicts'])}**",
                  f"- Parent contradictions **{len(result['parent']['definite_conflicts'])}**",
                  f"- Cross-version definite flips across {versions['matched_properties']} matched properties "
                  f"**{len(versions['definite_flips'])}**",
                  "", "| Parent → rerun | SAT | UNSAT | Unresolved | Conflict |",
                  "|---|---:|---:|---:|---:|"])
    for old, counts in versions["transitions"].items():
        columns = " | ".join(str(value) for value in counts.values())
        lines.append(f"| {old} | {columns} |")
    lines.extend(["", "The runs used different invocation limits. The table compares recorded verdicts. "
                  "A change can reflect the Pono version, invocation budget, or fresh extraction.",
                  "", "## Earlier IC3IA checks at 10 seconds", "",
                  "Within each four-value sequence, positions are repetitions 1–4.",
                  "", "| Model | Property | Side | Parent at 10 s | Earlier SV-COMP 2027 at 10 s | Rerun at 60 s |",
                  "|---|---:|---|---|---|---|"])
    for row in result["prior_ic3ia_checks"]:
        lines.append(f"| {cell(row['model'])} | {row['property_id']} | {row['side']} | "
                     f"{sequence(row['parent_at_10s'])} | {row['prior_svcomp27_at_10s']} | "
                     f"{sequence(row['rerun_at_60s'])} |")

    extraction = result["extraction"]
    constraint_counts = result["constraints"]
    lines.extend(["", "## Fresh extraction and fallback", "",
                  "| Extraction status | Models |", "|---|---:|"])
    for status, total in sorted(extraction["model_statuses"].items()):
        lines.append(f"| {status} | {total} |")
    lines.extend(["", "| Model evidence | Count |", "|---|---:|"])
    for key, total in extraction["counts"].items():
        lines.append(f"| {key.replace('_', ' ').capitalize()} | {total} |")
    lines.extend(["", "| Constraint application | Properties |", "|---|---:|"])
    for status, total in constraint_counts["properties"].items():
        lines.append(f"| {status.replace('_', ' ')} | {total} |")
    lines.extend(["",
                  f"Across properties, {constraint_counts['zero_injected_properties']} had zero injected constraints. "
                  f"There were {constraint_counts['injected_constraints']} injected and "
                  f"{constraint_counts['unsupported_constraints']} unsupported constraints, "
                  "counted once per property with an unambiguous recorded configuration.",
                  "", "## Evidence checks", ""])
    if result["evidence_issue_counts"]:
        lines.extend(f"- {name.replace('_', ' ').capitalize()} **{total}**"
                     for name, total in result["evidence_issue_counts"].items())
    else:
        lines.append("The manifest, trial metadata and recorded summaries agreed with the audited evidence.")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("run", "extraction", "parent"):
        parser.add_argument(f"--{arg}", type=Path, required=True)
    args = parser.parse_args(argv)
    print("Audit: checking rerun, parent, and fresh extraction evidence", flush=True)
    try:
        result = audit(args.run.resolve(), args.extraction.resolve(), args.parent.resolve())
        for name, content in (("audit.json", json.dumps(result, indent=2) + "\n"), ("audit.md", markdown(result))):
            destination = args.run / name
            temporary = destination.with_suffix(f"{destination.suffix}.tmp")
            temporary.write_text(content, encoding="utf-8")
            temporary.replace(destination)
    except OSError as error:
        print(f"Audit could not write the receipts: {error}", flush=True)
        return 2
    print(f"Audit {result['status']}; receipts saved to {args.run / 'audit.json'} and {args.run / 'audit.md'}",
          flush=True)
    return 0 if result["status"] == "clean" else 1


if __name__ == "__main__":
    raise SystemExit(main())
