"""Model-derived candidates: Pono's transition system, the induction check, and its evidence.

A candidate C is accepted only when initiation (I and A and not C) and
consecution (C and A and T and A' and not C') are both UNSAT, and I and A,
and A and T and A', are each SAT. Tests that read real models need Pono on
PATH (inside nix-shell).
"""

import json
from pathlib import Path
import sys

import pytest
import z3

from btor2sieve.cli import main
from btor2sieve.implied import GenerationOptions, discover_model_candidates
import btor2sieve.pipeline as pipeline
from btor2sieve.pono import read_transition_system, prime
from btor2sieve.replay import replay
from btor2sieve.reporting import write_report
import btor2sieve.validation as validation
from btor2sieve.validation import InductionValidator, replay_smt2
from btor2sieve.vocabulary import build_model_vocabulary
import btor2sieve.verify as verify


# An 8-bit counter from 0, plus an input bounded by an environment constraint.
COUNTER = """1 sort bitvec 1
2 sort bitvec 8
3 zero 2
4 constd 2 10
5 state 2 counter
6 init 2 5 3
7 one 2
8 add 2 5 7
9 next 2 5 8
10 ugte 1 5 4
11 bad 10 bound
12 input 2 noise
13 ult 1 12 4
14 constraint 13 environment
"""
# x toggles between 0 and 1; y stays 7; z is reset to 0 whenever x is 1.
TOGGLE = """1 sort bitvec 1
2 sort bitvec 8
3 zero 2
4 one 2
5 state 2 x
6 init 2 5 3
7 sub 2 4 5
8 next 2 5 7
9 constd 2 7
10 state 2 y
11 init 2 10 9
12 next 2 10 10
13 ugt 1 5 4
14 bad 13
"""
# The constraint excludes the only initial state, so I and A is UNSAT.
EMPTY_INIT = """1 sort bitvec 3
2 sort bitvec 1
3 zero 1
4 state 1 word
5 one 1
6 add 1 4 5
7 next 1 4 6
11 init 1 4 3
14 ugte 2 4 5
15 constraint 14
"""

COUNTER_S, NOISE = z3.BitVec("s_5", 8), z3.BitVec("i_12", 8)
X, Y = z3.BitVec("s_5", 8), z3.BitVec("s_10", 8)


def _next(term: z3.ExprRef) -> z3.ExprRef:
    return z3.Const(f"{term}__next", term.sort())


def _equivalent(left: z3.BoolRef, right: z3.BoolRef) -> bool:
    solver = z3.Solver()
    solver.add(left != right)
    return solver.check() == z3.unsat


def _write(tmp_path: Path, text: str, name: str = "model.btor2") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def _fake_pono(tmp_path: Path, script: str) -> str:
    path = tmp_path / "fake-pono"
    path.write_text(f"#!{sys.executable}\n" + """
import sys
if '--printing-smt-solver' not in sys.argv:
    print(f'Property index 1 is greater than the number of properties in file {sys.argv[-1]} (1)', file=sys.stderr)
    sys.exit(2)
""" + script)
    path.chmod(0o755)
    return str(path)


# --- Pono supplies I and A, and A and T and A' ---------------------------------

def test_pono_reads_init_constraints_and_transition_at_both_steps(tmp_path):
    system = read_transition_system("pono", _write(tmp_path, COUNTER))
    assert _equivalent(system.init, z3.And(COUNTER_S == 0, z3.ULT(NOISE, 10)))
    assert _equivalent(system.step, z3.And(_next(COUNTER_S) == COUNTER_S + 1,
                                           z3.ULT(NOISE, 10), z3.ULT(_next(NOISE), 10)))
    assert system.bad_ids == [11]  # The property is recorded, never assumed.


def test_model_without_states_or_properties_gives_true(tmp_path):
    system = read_transition_system("pono", _write(tmp_path, "1 sort bitvec 1\n2 input 1 a\n"))
    assert z3.is_true(z3.simplify(system.init)) and z3.is_true(z3.simplify(system.step))


DUMP = """
sys.stderr.write('(declare-fun state5@0 () (_ BitVec 8))\\n(declare-fun state5@1 () (_ BitVec 8))\\n')
sys.stderr.write('(assert (= state5@0 #b00000000))\\n(push 1)\\n(assert false)\\n(check-sat)\\n(pop 1)\\n')
sys.stderr.write('(assert (= state5@1 (bvadd state5@0 #b00000001)))\\n(push 1)\\n')
"""


def test_unexpected_dump_contents_are_errors(tmp_path):
    path = _write(tmp_path, COUNTER)
    system = read_transition_system(_fake_pono(tmp_path, DUMP), path)
    assert _equivalent(system.step, _next(COUNTER_S) == COUNTER_S + 1)
    with pytest.raises(ValueError, match="not a state or input"):
        read_transition_system(_fake_pono(tmp_path, DUMP.replace("state5@1", "other")), path)
    with pytest.raises(ValueError, match="could not read the transition system"):
        read_transition_system(_fake_pono(tmp_path, DUMP.split("(pop")[0] + "')\n"), path)
    with pytest.raises(ValueError, match=r"did not print the transition system within .*s"):
        read_transition_system(_fake_pono(tmp_path, "import time; time.sleep(30)\n"), path, timeout=0.3)


def test_prime_renames_states_and_inputs_only():
    assert z3.eq(prime(COUNTER_S + NOISE), _next(COUNTER_S) + _next(NOISE))
    with pytest.raises(ValueError, match="not a current-step"):
        prime(_next(COUNTER_S) == 0)


# --- The induction check ----------------------------------------------------

def _toggle() -> InductionValidator:
    init = z3.And(X == 0, Y == 7)
    step = z3.And(_next(X) == 1 - X, _next(Y) == Y)
    return InductionValidator(init, step)


def test_inductive_candidates_are_accepted_and_replay():
    validator = _toggle()
    for candidate in (z3.ULE(X, 1), Y == 7):
        result = validator.check(candidate)
        assert result.status == "accepted", candidate
        assert [q.kind for q in result.queries] == ["initiation", "consecution"]
        assert all(replay_smt2(q.smt2).status == "unsat" for q in result.queries)


def test_failed_initiation_and_consecution_have_counterexamples():
    validator = _toggle()
    initiation = validator.check(Y != 7)
    assert (initiation.status, initiation.failed) == ("rejected", "initiation")
    assert initiation.counterexample["s_10"] == "7"
    consecution = validator.check(X == 0)
    assert (consecution.status, consecution.failed) == ("rejected", "consecution")
    assert consecution.counterexample["s_5__next"] == "1"


def test_wrapping_counter_bound_is_not_inductive():
    validator = InductionValidator(COUNTER_S == 0, _next(COUNTER_S) == COUNTER_S + 1)
    assert validator.check(z3.ULE(COUNTER_S, 9)).status == "rejected"


def test_true_invariant_that_is_not_inductive_alone_is_rejected():
    # x counts 0, 2, 4, ...: x != 1 holds in every reachable state, but the
    # unreachable x == 255 steps to 1. Its strengthening "x is even" is inductive.
    x = z3.BitVec("s_1", 8)
    validator = InductionValidator(x == 0, _next(x) == x + 2)
    result = validator.check(x != 1)
    assert (result.status, result.failed) == ("rejected", "consecution")
    assert result.counterexample["s_1"] == "255"
    assert validator.check(x & 1 == 0).status == "accepted"


def test_unsatisfiable_initial_states_make_results_vacuous():
    # EMPTY_INIT: the constraint x >= 1 excludes the initial state x == 0.
    x = z3.BitVec("s_4", 3)
    validator = InductionValidator(z3.And(x == 0, z3.UGE(x, 1)),
                                   z3.And(_next(x) == x + 1, z3.UGE(x, 1), z3.UGE(_next(x), 1)))
    assert validator.hypothesis_result == "unsat"
    result = validator.check(x != 0)  # Consecution holds; initiation holds only vacuously.
    assert result.solver_result == "unsat"
    assert result.status == "vacuous" and "init" in result.reason


def test_unknown_query_is_never_accepted(monkeypatch):
    validator = _toggle()

    class Unknown(z3.Solver):
        def check(self, *args):
            return z3.unknown

        def reason_unknown(self):
            return "test timeout"

    monkeypatch.setattr(validation, "_solver", lambda *args, **kwargs: Unknown())
    result = validator.check(z3.ULE(X, 1))
    assert result.status == "unknown" and "test timeout" in result.reason


# --- Candidates from the model ----------------------------------------------

def test_model_vocabulary_keeps_current_state_terms_only():
    noise = z3.BitVec("i_3", 8)
    init = z3.And(X == 0, Y == 7)
    step = z3.And(_next(X) == X + noise, _next(Y) == Y + 1, z3.ULT(noise, 4))
    vocabulary = build_model_vocabulary(init, step)
    names = {str(term) for term in vocabulary.subterms}
    assert {"s_5", "s_10", "s_10 + 1"} <= names
    assert not any("__next" in name or "i_3" in name for name in names)
    discovery = discover_model_candidates(init, step)
    assert discovery.candidates and all(c.origin == "model:syntax" for c in discovery.candidates)
    assert discovery.statistics["kind"] == "model-induction"


# --- Pipeline, report and replay --------------------------------------------

def test_induction_run_records_both_obligations_and_replays(tmp_path):
    out = tmp_path / "run"
    report = pipeline.analyze([_write(tmp_path, TOGGLE)], out, GenerationOptions(), method="induction")
    assert report["errors"] == [] and report["configuration"]["method"] == "induction"
    accepted = {r["expression"] for r in report["records"] if r["status"] == "accepted"}
    assert "(bvule s_5 #x01)" in accepted and "(= s_10 #x07)" in accepted
    assert all(r["scope"] == "model" and r["property_id"] is None for r in report["records"])
    assert all([o["kind"] for o in r["obligations"]] == ["initiation", "consecution"]
               for r in report["records"])
    assert [s["name"] for s in report["models"][0]["scopes"]] == ["model:init", "model:step"]
    summary = report["summaries"][0]
    assert summary["scope"] == "model" and summary["search"]["validation_complete"]
    write_report(report, out)
    result, code = replay(out)
    assert code == 0 and result["mismatched"] == 0
    assert result["checked"] == 2 * len(report["records"]) + 2

    rejected = next(r for r in report["records"] if r["failed_query"] == "initiation")
    (out / rejected["obligations"][0]["obligation"]).write_text("(assert false)\n(check-sat)\n")
    result, code = replay(out)
    assert code == 1 and result["mismatched"] == 1


def test_unsatisfiable_initial_states_count_nothing_as_accepted(tmp_path):
    report = pipeline.analyze([_write(tmp_path, EMPTY_INIT)], tmp_path / "run", GenerationOptions(),
                              method="induction")
    assert report["records"] and {r["status"] for r in report["records"]} <= {"vacuous", "rejected"}
    assert report["summaries"][0]["accepted"] == 0


def test_induction_rejects_property_options_before_output(tmp_path):
    model = _write(tmp_path, TOGGLE)
    for kwargs in ({"reuse": True}, {"property_id": 14}):
        with pytest.raises(ValueError, match="checks the model"):
            pipeline.analyze([model], tmp_path / "run", GenerationOptions(), method="induction", **kwargs)
    assert not (tmp_path / "run").exists()


def test_cli_extracts_with_induction_and_verify_refuses_it(tmp_path, capsys):
    model, out = _write(tmp_path, TOGGLE), tmp_path / "cli"
    assert main(["extract", str(model), "--method", "induction", "--out", str(out)]) == 0
    assert "Induction search" in capsys.readouterr().out
    assert json.loads((out / "results.json").read_text())["configuration"]["scopes"] == ["model"]
    assert main(["extract", str(model), "--method", "induction", "--scopes", "property",
                 "--out", str(tmp_path / "other")]) == 2
    with pytest.raises(ValueError, match="induction reports"):
        verify.run(out, tmp_path / "verify")
