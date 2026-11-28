"""Exercise the end-to-end report with supervisor trial rows."""

from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.end_to_end_summary import write_summary  # noqa: E402


MODEL = "suite/model.btor2"
ENGINES = ("ic3ia", "ind")
ORDER = (True, False)
TIMEOUT = 10
BOUND = 1000


def evidence(prop, digest, *, accepted=1, eligible=None, injected=None):
    eligible = accepted if eligible is None else eligible
    injected = eligible if injected is None else injected
    outcomes = {"sat": 1}
    if accepted:
        outcomes["unsat"] = accepted
    return {
        "schema_version": 1, "property_id": prop, "input_sha256": digest,
        "obligations_sha256": "d" * 64, "obligations_count": accepted + 1,
        "hypothesis_sha256": "e" * 64, "staged_sha256": "f" * 64,
        "accepted": accepted, "eligible": eligible, "injected": injected,
        "unsupported": eligible - injected, "error": None,
        "replay": {backend: dict(status="passed", checked=accepted + 1, mismatched=0,
                                 outcomes=outcomes.copy(), returncode=0, timeout_ms=0)
                   for backend in ("z3", "cvc5")},
    }


def result(verdict="sat", seconds=2, *, phase="solving", stage="execution", detail=None):
    return dict(verdict=verdict, seconds=seconds, phase=phase, stage=stage, detail=detail,
                returncode={"sat": 0, "unsat": 1, "unknown": 255, "error": 2}.get(verdict))


def trial(rep=1, *, prop=3, engine="ic3ia", baseline=None, constrained=None, accepted=1,
          eligible=None, injected=None):
    digest = f"{prop:064x}"
    baseline = result() if baseline is None else baseline.copy()
    constrained = result() if constrained is None else constrained.copy()
    if constrained["verdict"] in ("sat", "unsat", "unknown"):
        constrained["evidence"] = evidence(prop, digest, accepted=accepted, eligible=eligible, injected=injected)
    return dict(model=MODEL, property_id=prop, engine=engine, repetition=rep, input_sha256=digest,
                baseline_first=ORDER[rep - 1], bound=BOUND, timeout_seconds=TIMEOUT,
                baseline=baseline, constrained=constrained)


def summarize(rows, output, *, props=(3,), engines=("ic3ia",), order=ORDER):
    return write_summary(rows, output, manifest={MODEL: list(props)}, engines=engines,
                         order=order, timeout_seconds=TIMEOUT, bound=BOUND)


def test_report_allows_fresh_constraint_counts_and_separate_property_hashes(tmp_path):
    rows = [
        trial(1, accepted=4, eligible=3, injected=2),
        trial(2, accepted=0, constrained=result("unknown", 6)),
        trial(1, prop=4, accepted=1, constrained=result(seconds=3)),
        trial(2, prop=4, accepted=2, constrained=result(seconds=5)),
    ]
    summary = summarize(iter(reversed(rows)), tmp_path, props=(3, 4))
    assert summary["errors"] == 0
    assert summary["coverage"] == {"models": 1, "properties": 2, "expected_rows": 4,
                                   "observed_rows": 4, "raw_rows": 4}
    assert summary["overall"]["constrained"]["outcomes"]["unknown"] == 1
    assert summary["overall"]["baseline"]["solver_timing"] == {"samples": 4, "median_seconds": 2}
    assert summary["overall"]["constrained"]["tool_timing"] == {"samples": 4, "median_seconds": 4}
    assert summary["overall"]["constrained"]["solver_timing"] == {"samples": 0, "median_seconds": None}
    assert [item["constrained_solved"] for item in summary["properties"]] == [1, 2]
    assert json.loads((tmp_path / "end_to_end_summary.json").read_text()) == summary
    report = (tmp_path / "end_to_end_report.md").read_text()
    assert "whole side" in report
    assert "solver-only timing is unavailable" in report
    assert "[Summary data](end_to_end_summary.json)" in report


def test_conflicts_across_engines_repetitions_and_sides(tmp_path):
    rows = []
    for engine in ENGINES:
        for rep in (1, 2):
            engine_result = result("unsat") if engine == "ind" else result()
            rep_result = result("unsat") if rep == 2 else result()
            rows.extend([
                trial(rep, engine=engine, baseline=engine_result, constrained=engine_result),
                trial(rep, engine=engine, prop=4, baseline=rep_result, constrained=rep_result),
                trial(rep, engine=engine, prop=5, constrained=result("unsat") if rep == 1 else result()),
            ])
    summary = summarize(rows, tmp_path, props=(3, 4, 5), engines=ENGINES)
    assert summary["errors"] == summary["definite_verdict_conflicts"] == 3
    assert summary["overall"]["both_definite"] == 12
    assert summary["overall"]["definite_mismatch"] == 2
    conflicts = summary["issues"]
    assert [issue["property_id"] for issue in conflicts] == [3, 4, 5]
    assert {item["engine"] for item in conflicts[0]["observations"]["unsat"]} == {"ind"}
    assert {item["repetition"] for item in conflicts[1]["observations"]["unsat"]} == {2}
    assert {item["side"] for item in conflicts[2]["observations"]["unsat"]} == {"constrained"}


def test_late_solve_is_a_deadline_violation_with_timeout_penalty(tmp_path):
    rows = [trial(1, constrained=result("unsat", 10.01)),
            trial(2, baseline=result(seconds=10))]
    summary = summarize(rows, tmp_path)
    assert summary["errors"] == 1
    assert summary["issues"][0]["code"] == "late_verdict"
    assert summary["issues"][0]["verdict"] == "unsat"
    assert summary["definite_verdict_conflicts"] == 0
    overall = summary["overall"]
    assert overall["both_definite"] == overall["baseline_only_solved"] == 1
    assert overall["constrained"]["outcomes"]["timeout"] == 1
    assert overall["constrained"]["late_verdicts"] == 1
    assert overall["constrained"]["par2_seconds"] == 11
    assert overall["baseline"]["outcomes"]["sat"] == 2


def test_timeouts_oom_unknown_and_errors_keep_the_scheduled_denominator(tmp_path):
    rows = [
        trial(1, baseline=result("timeout", 10.1), constrained=result("timeout", 10, phase="replay")),
        trial(2, baseline=result("unknown", 3), constrained=result("oom", 3, phase="extraction")),
        trial(1, prop=4, baseline=result("error", 1, detail="exec failed"),
              constrained=result("timeout", 10, phase="staging")),
        trial(2, prop=4, baseline=result(seconds=4), constrained=result(seconds=2)),
    ]
    rows[0]["constrained"]["evidence"] = {"replay": {"z3": {"status": "running"}}}
    summary = summarize(rows, tmp_path, props=(3, 4))
    assert summary["errors"] == 1
    assert summary["issues"][0]["detail"] == "exec failed"
    baseline, constrained = (summary["overall"][side] for side in ("baseline", "constrained"))
    assert baseline["solved"] == constrained["solved"] == 1
    assert baseline["par2_seconds"] == (3 * 20 + 4) / 4
    assert constrained["par2_seconds"] == (3 * 20 + 2) / 4
    assert baseline["limits_and_failures"][0] == {"outcome": "error", "stage": "execution", "phase": "solving",
                                                  "trials": 1}
    assert summary["integrity_errors"] == 0
    assert constrained["limits_and_failures"] == [
        {"outcome": "oom", "stage": "execution", "phase": "extraction", "trials": 1},
        {"outcome": "timeout", "stage": "execution", "phase": "replay", "trials": 1},
        {"outcome": "timeout", "stage": "execution", "phase": "staging", "trials": 1},
    ]


def test_startup_timeout_needs_no_evidence_and_keeps_full_penalty(tmp_path):
    row = trial(constrained=result("timeout", 9.99, phase="startup"))
    summary = summarize([row], tmp_path, order=(True,))
    assert summary["errors"] == 0
    assert summary["overall"]["constrained"]["limits_and_failures"] == [
        {"outcome": "timeout", "stage": "execution", "phase": "startup", "trials": 1},
    ]
    assert summary["overall"]["constrained"]["par2_seconds"] == 20


def test_missing_duplicate_and_unexpected_rows_are_audited(tmp_path):
    row = trial()
    summary = summarize([row, deepcopy(row), trial(prop=4)], tmp_path)
    assert summary["coverage"]["observed_rows"] == 1
    assert summary["coverage"]["expected_rows"] == 2
    assert summary["errors"] == 3
    assert {issue["code"] for issue in summary["issues"]} == {
        "missing_trial", "duplicate_trial", "unexpected_trial",
    }
    baseline = summary["overall"]["baseline"]
    assert baseline["outcomes"]["invalid"] == baseline["outcomes"]["missing"] == 1
    assert baseline["par2_seconds"] == 20


@pytest.mark.parametrize(("field", "value"), [
    ("baseline_first", False), ("baseline_first", 1), ("bound", 1000.0), ("timeout_seconds", 11),
    ("input_sha256", "not a digest"),
])
def test_invalid_trial_settings_are_audited(tmp_path, field, value):
    row = trial()
    row[field] = value
    summary = summarize([row], tmp_path, order=(True,))
    assert summary["errors"] == 1
    assert summary["issues"][0]["fields"] == [field]
    assert summary["overall"]["baseline"]["par2_seconds"] == 20


def test_same_property_input_hash_conflict_is_audited(tmp_path):
    first, second = trial(), trial(2)
    second["input_sha256"] = second["constrained"]["evidence"]["input_sha256"] = "b" * 64
    summary = summarize([first, second], tmp_path)
    assert summary["errors"] == 1
    assert summary["issues"][0]["code"] == "input_digest_conflict"
    assert summary["overall"]["baseline"]["outcomes"]["invalid"] == 2
    assert summary["overall"]["baseline"]["par2_seconds"] == 20


@pytest.mark.parametrize(("path", "value"), [
    (("property_id",), 8),
    (("input_sha256",), "0" * 64),
    (("obligations_sha256",), None),
    (("staged_sha256",), ""),
    (("obligations_count",), 0),
    (("unsupported",), 1),
    (("error",), "extraction failed"),
    (("replay", "z3", "status"), "running"),
    (("replay", "cvc5", "returncode"), 1),
    (("replay", "cvc5", "checked"), 0),
    (("replay", "cvc5", "mismatched"), 1),
    (("replay", "z3", "outcomes"), {"sat": 1, "unknown": 1}),
])
def test_evidence_must_cover_the_input_and_pass_both_replays(tmp_path, path, value):
    row = trial()
    receipt = row["constrained"]["evidence"]
    for field in path[:-1]:
        receipt = receipt[field]
    receipt[path[-1]] = value
    summary = summarize([row], tmp_path, order=(True,))
    assert summary["errors"] == 1
    assert summary["issues"][0]["code"] == "invalid_evidence"
    assert summary["overall"]["constrained"]["solved"] == 0
    assert summary["overall"]["constrained"]["par2_seconds"] == 20


@pytest.mark.parametrize(("field", "value"), [
    ("seconds", float("nan")), ("seconds", -1), ("phase", "replay"), ("returncode", 2),
])
def test_invalid_successful_result_is_penalized(tmp_path, field, value):
    row = trial()
    row["constrained"][field] = value
    summary = summarize([row], tmp_path, order=(True,))
    assert summary["errors"] == 1
    assert summary["issues"][0]["code"] == "invalid_result"
    assert summary["overall"]["constrained"]["par2_seconds"] == 20


ABBA = (True, False, False, True)


def timeout_result(seconds=TIMEOUT):
    return dict(verdict="timeout", seconds=seconds, phase="solving", stage="execution",
                detail="Exceeded the deadline", returncode=None)


def skipped_trial(rep, *, prop=3, engine="ic3ia", baseline="timeout", constrained="timeout"):
    side = dict(seconds=None, returncode=None, detail="Not run", stage="skipped", phase=None)
    return dict(model=MODEL, property_id=prop, engine=engine, repetition=rep, input_sha256=f"{prop:064x}",
                baseline_first=ABBA[rep - 1], bound=BOUND, timeout_seconds=TIMEOUT,
                skipped={"reason": "paired_unsolved", "source_repetition": 1},
                baseline=dict(side, verdict=baseline), constrained=dict(side, verdict=constrained, evidence=None))


def abba_trial(rep, **kwargs):
    return dict(trial(1, **kwargs), repetition=rep, baseline_first=ABBA[rep - 1])


def test_skipped_repetitions_after_paired_timeout_count_as_timeouts(tmp_path):
    rows = [abba_trial(1, baseline=timeout_result(), constrained=timeout_result()),
            *(skipped_trial(rep) for rep in (2, 3, 4))]
    summary = write_summary(
        rows, tmp_path, manifest={MODEL: [3]}, engines=("ic3ia",), order=ABBA,
        timeout_seconds=TIMEOUT, bound=BOUND, skip_source=1)
    assert summary["errors"] == 0
    assert summary["skip_after_paired_unsolved_in_repetition"] == 1
    for side in ("baseline", "constrained"):
        metrics = summary["overall"][side]
        assert metrics["outcomes"]["timeout"] == 4
        assert metrics["inferred_unsolved"] == 3
        assert metrics["par2_seconds"] == 2 * TIMEOUT
        assert metrics["tool_timing"]["samples"] == 1
        assert {"outcome": "timeout", "stage": "skipped", "phase": "unrecorded", "trials": 3} in \
            metrics["limits_and_failures"]
    assert "are not run" in (tmp_path / "end_to_end_report.md").read_text()


@pytest.mark.parametrize("source", [
    dict(baseline=timeout_result()),                      # constrained solved in repetition 1
    dict(constrained=timeout_result()),                   # baseline solved in repetition 1
])
def test_skip_requires_both_sides_to_time_out_in_source(tmp_path, source):
    rows = [abba_trial(1, **source), *(skipped_trial(rep) for rep in (2, 3, 4))]
    summary = write_summary(rows, tmp_path, manifest={MODEL: [3]}, engines=("ic3ia",), order=ABBA,
                            timeout_seconds=TIMEOUT, bound=BOUND, skip_source=1)
    assert [issue["code"] for issue in summary["issues"]] == ["invalid_skip"] * 3
    assert summary["overall"]["baseline"]["outcomes"]["invalid"] == 3


def test_skipped_records_are_rejected_without_a_skip_policy(tmp_path):
    rows = [abba_trial(1, baseline=timeout_result(), constrained=timeout_result()),
            *(skipped_trial(rep) for rep in (2, 3, 4))]
    summary = write_summary(rows, tmp_path, manifest={MODEL: [3]}, engines=("ic3ia",), order=ABBA,
                            timeout_seconds=TIMEOUT, bound=BOUND)
    assert [issue["code"] for issue in summary["issues"]] == ["invalid_skip"] * 3


def test_skipped_record_with_timing_is_invalid(tmp_path):
    bad = skipped_trial(2)
    bad["baseline"]["seconds"] = 1.0
    rows = [abba_trial(1, baseline=timeout_result(), constrained=timeout_result()), bad,
            skipped_trial(3), skipped_trial(4)]
    summary = write_summary(rows, tmp_path, manifest={MODEL: [3]}, engines=("ic3ia",), order=ABBA,
                            timeout_seconds=TIMEOUT, bound=BOUND, skip_source=1)
    assert [issue["code"] for issue in summary["issues"]] == ["invalid_skip"]


def fallback_result(verdict="unsat", seconds=6, *, reason="preparation_timeout", phase="extraction",
                    prepared=5, evidence=None):
    raw = dict(result(verdict, seconds), stage="fallback",
               fallback=dict(reason=reason, phase=phase, seconds=prepared, returncode=None, detail="why"))
    raw["evidence"] = evidence
    return raw


def fallback_summary(rows, output):
    return write_summary(rows, output, manifest={MODEL: [3]}, engines=("ic3ia",), order=(True,),
                         timeout_seconds=TIMEOUT, bound=BOUND, prepare_seconds=5)


def test_fallback_solves_count_without_constraint_evidence(tmp_path):
    row = trial(1, baseline=result("unsat", 2))
    row["constrained"] = fallback_result()
    summary = fallback_summary([row], tmp_path)
    assert summary["errors"] == summary["integrity_errors"] == 0
    constrained = summary["overall"]["constrained"]
    assert constrained["solved"] == 1 and constrained["par2_seconds"] == 6
    assert constrained["fallbacks"] == {"preparation_timeout": 1, "preparation_oom": 0, "preparation_error": 0}
    assert "falls back to direct Pono" in (tmp_path / "end_to_end_report.md").read_text()


def test_preparation_error_fallback_is_reported_but_not_fatal(tmp_path):
    row = trial(1, baseline=result("unsat"))
    row["constrained"] = fallback_result(reason="preparation_error", phase="replay", prepared=1)
    summary = fallback_summary([row], tmp_path)
    assert [issue["code"] for issue in summary["issues"]] == ["preparation_error"]
    assert summary["integrity_errors"] == 0


def test_replay_mismatch_during_fallback_is_an_integrity_error(tmp_path):
    row = trial(1, baseline=result("unsat"))
    mismatch = {"replay": {"z3": {"status": "failed", "mismatched": 1}, "cvc5": {"status": "not_run"}}}
    row["constrained"] = fallback_result(reason="preparation_error", phase="replay", prepared=1,
                                         evidence=mismatch)
    summary = fallback_summary([row], tmp_path)
    assert {issue["code"] for issue in summary["issues"]} == {"replay_mismatch", "preparation_error"}
    assert summary["integrity_errors"] == 1


@pytest.mark.parametrize("change", [
    dict(reason="unknown"), dict(phase="solving"), dict(seconds=7), dict(seconds=4),
])
def test_invalid_fallback_records_are_rejected(tmp_path, change):
    row = trial(1)
    row["constrained"] = fallback_result()
    row["constrained"]["fallback"].update(change)
    summary = fallback_summary([row], tmp_path)
    assert summary["issues"][0]["code"] == "invalid_result" and summary["integrity_errors"] == 1


def test_baseline_cannot_fall_back(tmp_path):
    row = trial(1)
    row["baseline"] = fallback_result()
    summary = fallback_summary([row], tmp_path)
    assert summary["issues"][0]["detail"] == "Unexpected stage 'fallback'"


def test_oom_is_a_measured_outcome_on_either_side(tmp_path):
    row = trial(1, baseline=result("oom", 4), constrained=result("oom", 3))
    summary = fallback_summary([row], tmp_path)
    assert summary["errors"] == 0
    assert summary["overall"]["baseline"]["outcomes"]["oom"] == 1


def test_fallback_timeout_can_start_a_repetition_skip(tmp_path):
    rows = [abba_trial(1, baseline=timeout_result()), *(skipped_trial(rep) for rep in (2, 3, 4))]
    rows[0]["constrained"] = dict(fallback_result("timeout", TIMEOUT), returncode=None)
    summary = write_summary(rows, tmp_path, manifest={MODEL: [3]}, engines=("ic3ia",), order=ABBA,
                            timeout_seconds=TIMEOUT, bound=BOUND, skip_source=1, prepare_seconds=5)
    assert summary["errors"] == 0
    assert summary["overall"]["constrained"]["inferred_unsolved"] == 3


def oom_result(seconds=4):
    return dict(verdict="oom", seconds=seconds, phase="solving", stage="execution",
                detail="Exceeded the memory limit", returncode=None)


def test_paired_oom_and_timeout_skip_repeats_each_sides_outcome(tmp_path):
    rows = [abba_trial(1, baseline=oom_result(), constrained=timeout_result()),
            *(skipped_trial(rep, baseline="oom") for rep in (2, 3, 4))]
    summary = write_summary(rows, tmp_path, manifest={MODEL: [3]}, engines=("ic3ia",), order=ABBA,
                            timeout_seconds=TIMEOUT, bound=BOUND, skip_source=1,
                            memory_limit_mib=3072, host_memory_mib=13666)
    assert summary["errors"] == 0
    assert summary["overall"]["baseline"]["outcomes"]["oom"] == 4
    assert summary["overall"]["constrained"]["outcomes"]["timeout"] == 4
    assert summary["memory"] == {"limit_mib_per_invocation": 3072, "host_mib": 13666}
    report = (tmp_path / "end_to_end_report.md").read_text()
    assert "3,072 MiB" in report and "13,666 MiB" in report and "not that the tool failed" in report


def test_skipped_outcome_must_match_its_source(tmp_path):
    rows = [abba_trial(1, baseline=timeout_result(), constrained=timeout_result()),
            skipped_trial(2, baseline="oom"), skipped_trial(3), skipped_trial(4)]
    summary = write_summary(rows, tmp_path, manifest={MODEL: [3]}, engines=("ic3ia",), order=ABBA,
                            timeout_seconds=TIMEOUT, bound=BOUND, skip_source=1)
    assert [issue["code"] for issue in summary["issues"]] == ["invalid_skip"]
