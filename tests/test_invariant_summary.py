"""Check the three-arm summary's integrity rules and paired comparisons."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.invariant_summary import write_summary  # noqa: E402

MODEL = "m.btor2"
PREPARED = [{"model": MODEL, "induction": {"status": "ok", "accepted": 1, "replayed": 1, "vacuous": False},
             "properties": [{"model": MODEL, "property_id": 3, "implied": {"status": "ok", "accepted": 0, "eligible": 0},
                             "counts": {"invariants_injected": 1, "invariants_unsupported": 0,
                                        "implied_injected": 0, "implied_unsupported": 0}}]}]


def side(verdict="unsat", seconds=2.0, stage="execution"):
    return dict(verdict=verdict, seconds=seconds, stage=stage, phase="solving", returncode=None, detail=None)


def row(rep, engine="ind", **arms):
    filled = {arm: arms.get(arm, side()) for arm in ("baseline", "induction", "both")}
    return dict(model=MODEL, property_id=3, engine=engine, repetition=rep, timeout_seconds=10, arms=filled)


def summarize(rows, tmp_path, repetitions=2):
    return write_summary(rows, PREPARED, tmp_path, manifest={MODEL: [3]}, engines=("ind",),
                         repetitions=repetitions, timeout_seconds=10, skip_source=1,
                         memory_limit_mib=3072, host_memory_mib=13666)


def test_faster_induction_is_measured_against_the_baseline(tmp_path):
    rows = [row(1, induction=side(seconds=1.0)), row(2, induction=side(seconds=0.5), baseline=side(seconds=4.0))]
    summary = summarize(rows, tmp_path)
    assert summary["integrity_errors"] == 0
    paired = summary["scopes"]["with_invariants"]["vs_baseline"]["induction"]
    assert paired["both_solved"] == 2 and paired["faster_by_20_percent"] == 2
    assert abs(paired["geomean_time_ratio"] - (0.5 * 0.125) ** 0.5) < 1e-9
    assert summary["scopes"]["with_invariants"]["trials"] == 2


def test_only_induction_solved_counts_as_a_treatment_win(tmp_path):
    rows = [row(1, baseline=side("timeout", 10.0)), row(2, baseline=side("timeout", 10.0))]
    paired = summarize(rows, tmp_path)["scopes"]["all"]["vs_baseline"]["induction"]
    assert paired["only_treatment_solved"] == 2 and paired["only_baseline_solved"] == 0


def test_opposite_definite_verdicts_are_an_integrity_error(tmp_path):
    rows = [row(1, induction=side("sat")), row(2)]
    summary = summarize(rows, tmp_path)
    assert summary["definite_verdict_conflicts"] == 1 and summary["integrity_errors"] == 1


def test_skipped_repetitions_must_repeat_an_all_unsolved_source(tmp_path):
    unsolved = {arm: side("timeout", 10.0) for arm in ("baseline", "induction", "both")}
    skipped = {arm: side("timeout", None, stage="skipped") for arm in unsolved}
    good = summarize([row(1, **unsolved), dict(row(2, **skipped), skipped={"reason": "all_arms_unsolved",
                                                                          "source_repetition": 1})], tmp_path)
    assert good["integrity_errors"] == 0
    assert good["scopes"]["all"]["arms"]["baseline"]["outcomes"]["timeout"] == 2
    partial = dict(unsolved, both=side())
    bad = summarize([row(1, **partial), dict(row(2, **skipped), skipped={"reason": "all_arms_unsolved",
                                                                        "source_repetition": 1})], tmp_path)
    assert [issue["code"] for issue in bad["issues"]] == ["invalid_skip"]


def test_missing_rows_and_tool_errors_are_reported(tmp_path):
    summary = summarize([row(1, baseline=side("error", 1.0))], tmp_path)
    codes = sorted(issue["code"] for issue in summary["issues"])
    assert codes == ["missing_trial", "tool_error"] and summary["integrity_errors"] == 1
    assert "3,072 MiB" in (tmp_path / "invariant_report.md").read_text()
