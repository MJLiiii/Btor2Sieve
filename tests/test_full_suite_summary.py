"""Check coverage and timing summaries without running a solver."""

from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.full_suite_summary import ENGINES, summarize_full_suite, write_full_suite_summary  # noqa: E402


MODEL = "hwmcc/2025/bv/example.btor2"


def outcome(verdict="sat", seconds=1.0, stage="execution"):
    return {"verdict": verdict, "seconds": seconds, "stage": stage}


def trial(repetition, *, model=MODEL, prop=3, engine="ic3ia", baseline=None, constrained=None,
          constraints=1, extraction_status="completed"):
    return {"model": model, "property_id": prop, "engine": engine, "repetition": repetition,
            "baseline": outcome() if baseline is None else baseline,
            "constrained": outcome() if constrained is None else constrained,
            "constraints": constraints, "extraction_status": extraction_status}


def test_median_geomean_and_all_trial_par2():
    trials = [trial(rep, baseline=outcome(seconds=b), constrained=outcome(seconds=c))
              for rep, (b, c) in enumerate(zip([2, 8, 4, 20], [1, 1, 5, 9]), 1)]
    trials += [trial(rep, prop=4, baseline=outcome(seconds=2), constrained=outcome(seconds=0.5))
               for rep in range(1, 5)]
    fallback = [
        (outcome("timeout", 20.01), outcome()),
        (outcome("error", None, "prep_error"), outcome("unknown")),
        (outcome(seconds=2), outcome("error", 0.03)),
        (outcome("error", None, "invocation_error"), outcome("timeout", 20)),
    ]
    trials += [trial(rep, prop=5, baseline=b, constrained=c, constraints=0, extraction_status="cpu-limit")
               for rep, (b, c) in enumerate(fallback, 1)]
    summary = summarize_full_suite(iter(reversed(trials)), timeout_seconds=20, manifest={MODEL: [3, 4, 5]},
                                   engines=("ic3ia",))
    engine = summary["engines"]["ic3ia"]
    all_trials = engine["all"]
    assert summary["coverage"]["rows"] == summary["coverage"]["expected_rows"] == 12
    assert all_trials["comparable_pairs"] == all_trials["pairs_in_geomean"] == 2
    assert all_trials["geomean_speedup"] == pytest.approx(8 ** 0.5)
    assert summary["pairs"][0]["baseline_median_seconds"] == 6
    assert summary["pairs"][0]["constrained_median_seconds"] == 3
    assert all_trials["baseline_solved_trials"] == all_trials["constrained_solved_trials"] == 9
    assert all_trials["baseline_solved_all_trials"] == all_trials["constrained_solved_all_trials"] == 2
    assert all_trials["baseline_par2_seconds"] == pytest.approx(164 / 12)
    assert all_trials["constrained_par2_seconds"] == pytest.approx(139 / 12)
    assert all_trials["par2_speedup"] == pytest.approx(164 / 139)
    assert all_trials["baseline_only_solved_trials"] == all_trials["constrained_only_solved_trials"] == 1
    assert all_trials["baseline_untimed_trials"] == 2
    assert all_trials["baseline_outcomes"]["prep_error"] == all_trials["baseline_outcomes"]["invocation_error"] == 1
    assert all_trials["baseline_outcomes"]["error"] == 0
    assert all_trials["constrained_outcomes"]["error"] == all_trials["constrained_outcomes"]["unknown"] == 1
    assert all_trials["baseline_outcomes"]["timeout"] == all_trials["constrained_outcomes"]["timeout"] == 1
    assert engine["injected"]["pairs"] == 2
    assert engine["no_constraints"] == engine["extraction_limit_fallback"]
    assert engine["no_constraints"]["pairs"] == 1
    assert engine["no_constraints"]["geomean_speedup"] is None


def test_definite_conflicts_across_engines_repetitions_and_variants():
    trials = []
    for rep in (1, 2):
        for engine in ENGINES:
            opposed = outcome("unsat") if engine == "ind" else outcome()
            changed = outcome("unsat") if rep == 2 and engine == "ic3ia" else outcome()
            discordant = outcome("unsat") if engine == "ic3ia" else outcome()
            trials += [trial(rep, prop=3, engine=engine, baseline=opposed, constrained=opposed),
                       trial(rep, prop=4, engine=engine, baseline=changed, constrained=changed),
                       trial(rep, prop=5, engine=engine, constrained=discordant)]
    summary = summarize_full_suite(trials, timeout_seconds=10, repetitions=2, manifest={MODEL: [3, 4, 5]})
    assert summary["definite_verdict_conflicts"] == 3
    assert summary["conflicting_properties"] == [{"model": MODEL, "property_id": prop} for prop in (3, 4, 5)]
    ic3ia = summary["engines"]["ic3ia"]["all"]
    assert ic3ia["discordant_trials"] == 2
    assert ic3ia["cross_trial_verdict_conflicts"] == 2
    assert ic3ia["comparable_pairs"] == 1
    assert summary["engines"]["ind"]["all"]["comparable_pairs"] == 3


@pytest.mark.parametrize("field,value", [("model", "other.btor2"), ("property_id", 4), ("engine", "bmc"),
                                         ("repetition", 5)])
def test_rejects_unexpected_trial_key(field, value):
    rows = [trial(rep, engine=engine) for engine in ENGINES for rep in range(1, 5)]
    rows[0][field] = value
    with pytest.raises(ValueError, match="Unexpected trial keys.*Missing trial keys"):
        summarize_full_suite(rows, timeout_seconds=10, manifest={MODEL: [3]})


def test_rejects_missing_and_duplicate_rows_before_writing(tmp_path):
    rows = [trial(rep, engine=engine) for engine in ENGINES for rep in range(1, 5)]
    output = tmp_path / "out"
    with pytest.raises(ValueError, match="Missing trial keys"):
        write_full_suite_summary(rows, output, timeout_seconds=10, manifest={MODEL: [3], "missing.btor2": [3]})
    assert not output.exists()
    with pytest.raises(ValueError, match="Duplicate trial key"):
        summarize_full_suite(rows + [deepcopy(rows[0])], timeout_seconds=10, manifest={MODEL: [3]})


def test_rejects_trial_timeout_that_differs_from_report_timeout():
    rows = [trial(1, engine=engine) | {"timeout_seconds": 60} for engine in ENGINES]
    rows[0]["timeout_seconds"] = 10
    with pytest.raises(ValueError, match="Unexpected timeout 10.*Expected 60"):
        summarize_full_suite(rows, timeout_seconds=60, repetitions=1, manifest={MODEL: [3]})


def test_cav_split_sensitivity_uses_only_counterparts(tmp_path):
    multi = "cav18/2018/multi/arrays/pico-rv.btor2"
    split = "cav18/2018/single/arrays/pico-rv/pico-rv-b00.btor2"
    unmatched = "cav18/2018/single/arrays/pico-rv/pico-rv-b01.btor2"
    standalone = "cav18/2018/single/arrays/ponylink-slaveTXlen-sat.btor2"
    manifest = {multi: [3, 4], split: [3], unmatched: [5], standalone: [3]}
    rows = [trial(rep, model=model, prop=prop, engine=engine,
                  baseline=outcome(seconds=16 if model == split else 1))
            for model, props in manifest.items() for prop in props for engine in ENGINES for rep in range(1, 5)]
    inferred = summarize_full_suite(rows, timeout_seconds=20, manifest=manifest)
    assert inferred["cav_split_sensitivity"]["excluded_models"] == [split]

    summary = write_full_suite_summary(rows, tmp_path, timeout_seconds=60, manifest=manifest, split_models={split})
    reduced = summary["cav_split_sensitivity"]
    assert reduced["source"] == "manifest split metadata"
    assert reduced["removed_models"] == reduced["removed_properties"] == 1
    assert reduced["removed_rows"] == 8
    assert summary["engines"]["ic3ia"]["all"]["geomean_speedup"] == pytest.approx(16 ** (1 / 5))
    assert reduced["engines"]["ic3ia"]["all"]["geomean_speedup"] == 1
    assert reduced["engines"]["ind"]["all"]["pairs"] == 4
    assert json.loads((tmp_path / "full_suite_summary.json").read_text()) == summary
    report = (tmp_path / "full_suite_report.md").read_text()
    assert "60 s timeout per Pono call" in report
    assert "120 s (twice the timeout)" in report
    assert "removes 1 split counterparts covering 1 model-property cases and 8 paired trials" in report
    assert "[Summary data](full_suite_summary.json)" in report
