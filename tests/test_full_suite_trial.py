"""Paired trial protocol, BTOR2 isolation, and error accounting."""

from hashlib import sha256
from shutil import which

import pytest
import z3

from btor2sieve.pono import PonoModel, PonoResult, Property, scan
from scripts import full_suite_trial as trial


MODEL = """; comment stays in both variants
1 sort bitvec 1
2 sort bitvec 2
3 zero 2
4 state 2 counter
5 init 2 4 3
6 one 2
7 add 2 4 6
8 next 2 4 7
9 eq 1 4 3
10 bad -9 first
11 neq 1 4 6
12 bad 11 second
13 constraint 9 environment
14 fair 9 fairness
15 justice 1 9

"""


def _input(tmp_path, records=()):
    source = tmp_path / "counter.btor2"
    source.write_text(MODEL)
    report = {"configuration": {"method": "implied", "budget_policy": "unlimited"},
              "models": [{"id": "m", "path": str(source), "sha256": sha256(source.read_bytes()).hexdigest(),
                          "scopes": [{"property_id": prop} for prop in (10, 12)]}],
              "records": list(records), "errors": []}
    output = tmp_path / "trials"
    output.mkdir()
    return source, report, output


def _record(expression, **fields):
    return {"model_id": "m", "property_id": 10, "status": "accepted", "expression": expression, **fields}


@pytest.mark.parametrize("timeout_kwargs, solver_timeout", [({}, 10), ({"timeout_seconds": 60}, 60)])
def test_pairs_preserve_original_isolation_reuse_and_abba(tmp_path, monkeypatch, timeout_kwargs, solver_timeout):
    source, report, output = _input(tmp_path, [
        _record("(bvule s_4 #b01)", reuse_from="property:12"),
        _record("(= s_4 #b00)", syntactically_same_as_hypothesis=True),
        _record("(<= (bv2int s_4) 3)"),
        _record("false", status="rejected"),
        _record("false", model_id="other"),
    ])
    frontend_calls, stages, engine_calls = [], [], []
    original_stage = trial._stage

    def fake_frontend(pono, path, *, timeout):
        assert pono == "pono" and timeout == solver_timeout
        assert path.read_bytes() == source.read_bytes()
        frontend_calls.append(path)
        value = z3.BitVec("s_4", 2)
        return PonoModel(path, scan(MODEL), [Property(10, 0, value == 0), Property(12, 1, value == 1)], 0.25)

    def stage(path, text):
        stages.append((path.stem, text))
        return original_stage(path, text)

    def fake_engine(pono, path, engine, bound, timeout):
        assert pono == "pono" and bound == 1000 and timeout == solver_timeout
        (bad,) = [line for line in scan(path.read_text()) if line.op == "bad"]
        engine_calls.append((bad.id, engine, path.stem))
        return PonoResult("unsat", 0.01, 0)

    monkeypatch.setattr(trial.verify, "read_model", fake_frontend)
    monkeypatch.setattr(trial, "_stage", stage)
    monkeypatch.setattr(trial.verify, "run_pono", fake_engine)
    rows = list(trial.run_model(source, report, output, **timeout_kwargs))

    orders = (("baseline", "constrained"), ("constrained", "baseline"),
              ("constrained", "baseline"), ("baseline", "constrained"))
    assert engine_calls == [(prop, engine, variant) for prop in (10, 12) for engine in ("ic3ia", "ind")
                            for order in orders for variant in order]
    assert len(frontend_calls) == 1
    assert [kind for kind, _ in stages] == ["baseline", "constrained"] * 2
    first_baseline = MODEL.replace("12 bad 11 second\n", "").replace("14 fair 9 fairness\n", "").replace(
        "15 justice 1 9\n", "")
    assert stages[0][1] == first_baseline
    assert stages[1][1].startswith(first_baseline)
    added = scan(stages[1][1][len(first_baseline):])
    assert added[-1].op == "constraint"
    assert added[-2].op == "or" and added[-2].words[1] == "-9"
    assert stages[2][1] == stages[3][1]
    assert "12 bad 11 second\n" in stages[2][1]
    assert [r["repetition"] for r in rows] == [1, 2, 3, 4] * 4
    assert [r["baseline_first"] for r in rows] == [True, False, False, True] * 4
    assert [(r["constraints"], r["constraints_unsupported"]) for r in rows] == [(1, 1)] * 8 + [(0, 0)] * 8
    assert all(r["consistent"] is True and r["timeout_seconds"] == solver_timeout for r in rows)
    assert all(r["baseline"]["seconds"] == r["constrained"]["seconds"] == 0.01 for r in rows)
    assert not list(output.iterdir())


def test_empty_evidence_times_both_variants_without_frontend(tmp_path, monkeypatch):
    source, report, output = _input(tmp_path)

    def fake_engine(pono, path, engine, bound, timeout):
        if path.stem == "baseline":
            return PonoResult("timeout", 10.01)
        assert (path.parent / "baseline.btor2").read_bytes() == path.read_bytes()
        return PonoResult("unknown", 0.01)

    monkeypatch.setattr(trial.verify, "_Model", lambda *args: pytest.fail("No formula declarations needed"))
    monkeypatch.setattr(trial.verify, "run_pono", fake_engine)
    rows = list(trial.run_model(source, report, output))
    assert len(rows) == 16
    assert all(r["constraints"] == 0 and r["consistent"] is None for r in rows)
    assert all(r["baseline"]["verdict"] == "timeout" and r["baseline"]["seconds"] == 10.01 for r in rows)
    assert all(r["constrained"]["verdict"] == "unknown" and r["constrained"]["seconds"] == 0.01 for r in rows)


def test_evidence_preparation_failure_keeps_baselines_and_empty_pairs(tmp_path, monkeypatch):
    source, report, output = _input(tmp_path, [_record("(bvule s_4 #b01)")])

    def failed_frontend(*args):
        raise ValueError("Pono did not parse the proof formulas' source")

    monkeypatch.setattr(trial.verify, "_Model", failed_frontend)
    monkeypatch.setattr(trial.verify, "run_pono", lambda *args: PonoResult("unsat", 0.02))
    rows = list(trial.run_model(source, report, output))
    assert len(rows) == 16
    assert all(r["baseline"]["seconds"] == 0.02 for r in rows)
    for row in rows:
        constrained = row["constrained"]
        if row["property_id"] == 10:
            assert row["consistent"] is None
            assert (constrained["verdict"], constrained["stage"], constrained["seconds"]) == (
                "error", "prep_error", None)
            assert "Pono did not parse" in constrained["detail"]
        else:
            assert row["consistent"] is True
            assert (constrained["verdict"], constrained["stage"], constrained["seconds"]) == (
                "unsat", "execution", 0.02)


def test_worker_rechecks_model_hash_even_for_empty_evidence(tmp_path, monkeypatch):
    source, report, output = _input(tmp_path)
    source.write_text(MODEL.replace("10 bad -9 first", "10 bad 9 changed"))
    monkeypatch.setattr(trial.verify, "run_pono", lambda *args: pytest.fail("Source hash mismatch"))
    rows = list(trial.run_model(source, report, output, timeout_seconds=60))
    assert len(rows) == 16 and {r["property_id"] for r in rows} == {10, 12}
    for row in rows:
        assert row["timeout_seconds"] == 60 and row["consistent"] is None
        for kind in ("baseline", "constrained"):
            outcome = row[kind]
            assert (outcome["verdict"], outcome["stage"], outcome["seconds"]) == ("error", "prep_error", None)
            assert "SHA-256" in outcome["detail"]


def test_only_definite_disagreement_is_inconsistent(tmp_path, monkeypatch):
    source, report, output = _input(tmp_path)

    def fake_engine(pono, path, engine, bound, timeout):
        return PonoResult("sat" if path.stem == "baseline" else "unsat", 0.01)

    monkeypatch.setattr(trial.verify, "run_pono", fake_engine)
    rows = list(trial.run_model(source, report, output))
    assert all(row["consistent"] is False for row in rows)


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan"), None])
def test_rejects_invalid_timeout(tmp_path, timeout):
    source, report, output = _input(tmp_path)
    with pytest.raises(ValueError, match="Timeout must be positive and finite"):
        list(trial.run_model(source, report, output, timeout_seconds=timeout))


@pytest.mark.skipif(which("pono") is None, reason="Requires Pono from the project environment")
@pytest.mark.parametrize("engine", trial.ENGINES)
def test_pono_honors_false_constraint_appended_after_bad(tmp_path, engine):
    baseline, constrained = tmp_path / "baseline.btor2", tmp_path / "constrained.btor2"
    text = "1 sort bitvec 1\n2 one 1\n3 zero 1\n4 bad 2 always_bad\n"
    baseline.write_text(text)
    constrained.write_text(text + "5 constraint 3 never\n")
    assert trial._check(baseline, engine)["verdict"] == "sat"
    assert trial._check(constrained, engine)["verdict"] == "unsat"
