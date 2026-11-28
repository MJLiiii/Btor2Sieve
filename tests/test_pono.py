"""Pono as the frontend, the BTOR2 writer, and the verification runner.

Tests that read real models need Pono on PATH (inside nix-shell). Runner and
dump-parsing edge cases use a fake Pono script.
"""

from pathlib import Path
import sys

import pytest
import z3

from btor2sieve import pono
from btor2sieve.cli import main
from btor2sieve.implied import GenerationOptions
from btor2sieve.pipeline import analyze
from btor2sieve.pono import (Btor2Writer, EmitError, check_readable, features, free_constants, read_model,
                             read_transition_system, run_pono, scan, symbols, without)
from btor2sieve.reporting import write_report
import btor2sieve.verify as verify


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = sorted((ROOT / "examples").glob("*.btor2"))

# P: counter < 10, plus an input and an environment constraint.
COUNTER = """; a counter
1 sort bitvec 1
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
COUNTER_P = z3.ULT(z3.BitVec("s_5", 8), 10)
# Declarations only, for writing formulas back and having Pono read them.
WIDE = """1 sort bitvec 1
2 sort bitvec 4
3 sort bitvec 8
4 sort array 2 3
5 state 3 x
6 state 3 y
7 input 2 i
8 state 4 mem
"""


def _write(tmp_path: Path, text: str, name: str = "model.btor2") -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def _equivalent(left: z3.BoolRef, right: z3.BoolRef) -> bool:
    solver = z3.Solver()
    solver.add(left != right)
    return solver.check() == z3.unsat


def _fake_pono(tmp_path: Path, script: str, *, validation_delay: float = 0) -> str:
    path = tmp_path / "fake-pono"
    path.write_text(f"#!{sys.executable}\nimport sys\nargs = sys.argv[1:]\nname = args[-1] if args else ''\n"
                    + f"""
if '--logging-smt-solver' in args and '--printing-smt-solver' not in args:
    import time
    time.sleep({validation_delay})
    index = args[args.index('-p') + 1]
    print(f'Property index {{index}} is greater than the number of properties in file {{name}} ({{index}})',
          file=sys.stderr)
    sys.exit(2)
"""
                    + script)
    path.chmod(0o755)
    return str(path)


# --- Lines of a model file ----------------------------------------------------

def test_scan_splits_lines_without_interpreting_them():
    lines = scan(COUNTER)
    assert [line.id for line in lines] == list(range(1, 15))
    bad = next(line for line in lines if line.op == "bad")
    assert (bad.number, bad.id, bad.words) == (12, 11, ("10", "bound"))
    assert symbols(lines) == {"5": "counter", "12": "noise"}
    assert features(lines)["properties"] == 1 and features(lines)["constraints"] == 1
    assert features(lines)["max_bit_width"] == 8 and features(lines)["states"] == 1
    kept = without(COUNTER, lines, frozenset({"init", "constraint"}))
    assert "6 init 2 5 3" not in kept and "14 constraint 13 environment" not in kept
    with pytest.raises(ValueError, match="line 2"):
        scan("1 sort bitvec 1\nsort bitvec 8\n")


# --- Reading P with Pono --------------------------------------------------------

def test_pono_reads_p_without_init_or_environment_constraints(tmp_path):
    model = read_model("pono", _write(tmp_path, COUNTER))
    (prop,) = model.properties
    assert (prop.id, prop.index) == (11, 0)
    assert _equivalent(prop.hypothesis, COUNTER_P)  # Not counter < 10 and noise < 10.
    assert model.bad_ids == [11]


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_pono_reads_every_example_property(path):
    model = read_model("pono", path)
    assert [p.id for p in model.properties] == model.bad_ids
    for prop in model.properties:
        assert z3.is_bool(prop.hypothesis)
        assert all(str(v)[:2] in {"s_", "i_"} for v in free_constants(prop.hypothesis))


def test_pono_parse_errors_are_reported(tmp_path):
    path = _write(tmp_path, "1 sort bitvec 8\n2 state 1 x\n3 add 1 2 9\n4 bad 3\n")
    with pytest.raises(ValueError, match="Pono could not read .*line 3"):
        read_model("pono", path)
    with pytest.raises(ValueError, match="line 3"):
        check_readable("pono", path)
    check_readable("pono", _write(tmp_path, "1 sort bitvec 8\n2 state 1 x\n", "nobad.btor2"))
    with pytest.raises(ValueError, match="bad directive 99"):
        read_model("pono", _write(tmp_path, COUNTER), property_ids=[99])


def test_malformed_original_file_end_is_reported_by_pono(tmp_path):
    path = _write(tmp_path, "1 sort bitvec 1\n2 input 1 x\n3 bad 2")
    with pytest.raises(ValueError, match="line 3:.*new-line"):
        read_model("pono", path)


@pytest.mark.parametrize("directive", [
    "15 init 2 5 3",
    "15 constraint 12",
    "15 fair 99",
    "15 justice 1 12",
    "15 bad 99",
])
def test_original_directives_are_validated_even_when_ignored(tmp_path, directive):
    path = _write(tmp_path, COUNTER + directive + "\n")
    with pytest.raises(ValueError, match="line 16"):
        read_model("pono", path, property_ids=[11])
    with pytest.raises(ValueError, match="line 16"):
        read_model("pono", path, property_ids=[])
    with pytest.raises(ValueError, match="line 16"):
        check_readable("pono", path)
    with pytest.raises(ValueError, match="line 16"):
        read_transition_system("pono", path)


def test_invalid_source_reaches_inspect_and_extract_errors(tmp_path, capsys):
    path = _write(tmp_path, COUNTER + "15 justice 1 99\n")
    assert main(["inspect", str(path)]) == 2
    assert "line 16" in capsys.readouterr().err
    for method in ("implied", "induction"):
        report = analyze([path], tmp_path / method, GenerationOptions(), method=method)
        assert not report["models"] and not report["records"]
        (error,) = report["errors"]
        assert "line 16" in error["error"]


def test_valid_liveness_does_not_change_properties_or_transition_system(tmp_path):
    text = COUNTER + "15 bad -10 opposite\n16 fair 13\n17 justice 1 -13\n"
    path = _write(tmp_path, text)
    model = read_model("pono", path, property_ids=[15, 11])
    assert model.path == path and model.lines == scan(text)
    assert model.bad_ids == [11, 15]
    opposite, bound = model.properties
    assert (opposite.id, opposite.index, bound.id, bound.index) == (15, 1, 11, 0)
    assert _equivalent(opposite.hypothesis, z3.Not(COUNTER_P))
    assert _equivalent(bound.hypothesis, COUNTER_P)
    system = read_transition_system("pono", path)
    baseline = read_transition_system("pono", _write(tmp_path, COUNTER, "baseline.btor2"))
    assert system.path == path and system.lines == model.lines and system.bad_ids == model.bad_ids
    assert _equivalent(system.init, baseline.init)
    assert _equivalent(system.step, baseline.step)


@pytest.mark.parametrize("directive", ["", "3 constraint 2\n", "3 fair 2\n", "3 justice 1 2\n"])
def test_valid_source_without_bad_directives(tmp_path, directive):
    path = _write(tmp_path, "1 sort bitvec 1\n2 input 1 x\n" + directive)
    assert read_model("pono", path).properties == []
    check_readable("pono", path)
    system = read_transition_system("pono", path)
    assert system.bad_ids == []
    current = z3.BitVec("i_2", 1) == 1
    following = z3.BitVec("i_2__next", 1) == 1
    assert _equivalent(system.init, current if "constraint" in directive else z3.BoolVal(True))
    assert _equivalent(system.step, z3.And(current, following) if "constraint" in directive else z3.BoolVal(True))


DUMP = """
sys.stderr.write('(declare-fun state5@0 () (_ BitVec 8))\\n(assert true)\\n(push 1)\\n')
sys.stderr.write('(assert (or false (not (not (bvuge state5@0 #b00001010)))))\\n')
print('sat')
"""


def test_unexpected_dump_contents_are_errors(tmp_path):
    path = _write(tmp_path, COUNTER)
    (prop,) = read_model(_fake_pono(tmp_path, DUMP), path).properties
    assert _equivalent(prop.hypothesis, COUNTER_P)
    with pytest.raises(ValueError, match="not a state or input"):
        read_model(_fake_pono(tmp_path, DUMP.replace("state5@0", "other5")), path)
    with pytest.raises(ValueError, match=r"did not print the property within .*s"):
        read_model(_fake_pono(tmp_path, "import time; time.sleep(30)\n"), path, timeout=0.3)


def test_original_validation_shares_the_first_property_timeout(tmp_path):
    path = _write(tmp_path, COUNTER)
    fake = _fake_pono(tmp_path, "import time; time.sleep(0.70)\n" + DUMP, validation_delay=0.45)
    with pytest.raises(ValueError, match="did not print the property within"):
        read_model(fake, path, timeout=1.0)


STEP_DUMP = """
print('(assert true)', '(push 1)', '(assert false)', '(check-sat)',
      '(pop 1)', '(assert true)', sep='\\n', flush=True)
"""


@pytest.mark.parametrize(("tail", "error"), [
    ("", "could not read the transition system"),
    ("print('frontend failed', file=sys.stderr); sys.exit(2)", "frontend failed"),
    ("print('(push 1)', end='')", "could not read the transition system"),
    ("import time; time.sleep(30)", "did not print the transition system within"),
])
def test_transition_dump_requires_completion_marker(tmp_path, tail, error):
    path = _write(tmp_path, COUNTER)
    with pytest.raises(ValueError, match=error):
        read_transition_system(_fake_pono(tmp_path, STEP_DUMP + tail), path, timeout=0.5)


@pytest.mark.parametrize("timeout", [0, 3.0])
def test_frontend_stops_after_complete_dump(tmp_path, timeout):
    path = _write(tmp_path, COUNTER)
    hang = "import time; time.sleep(30)\n"
    model = read_model(_fake_pono(tmp_path, DUMP + "sys.stderr.flush()\n" + hang), path, timeout=timeout)
    (prop,) = model.properties
    assert model.seconds < 3.0
    assert _equivalent(prop.hypothesis, COUNTER_P)
    system = read_transition_system(
        _fake_pono(tmp_path, STEP_DUMP + "print('(push 1)', flush=True)\n" + hang), path, timeout=timeout)
    assert system.seconds < 3.0
    assert z3.is_true(system.init) and z3.is_true(system.step)


def test_extract_records_pono_and_needs_it(tmp_path, capsys):
    path = _write(tmp_path, COUNTER)
    report = analyze([path], tmp_path / "run", GenerationOptions())
    assert report["frontend"]["name"] == "pono" and report["frontend"]["pono"]["sha256"]
    (scope,) = report["models"][0]["scopes"]
    assert "bvuge s_5 #x0a" in scope["hypothesis"]
    assert report["models"][0]["symbols"] == {"5": "counter", "12": "noise"}
    assert any(r["status"] == "accepted" for r in report["records"])
    assert main(["extract", str(path), "--out", str(tmp_path / "out"),
                 "--pono", str(tmp_path / "missing")]) == 2
    assert "Pono executable not found" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


# --- Writing Z3 formulas back into BTOR2 -----------------------------------------

def test_writer_references_states_and_numbers_after_the_model():
    writer = Btor2Writer(9)
    node = writer.bit(z3.ULE(z3.BitVec("s_5", 8), 9))
    assert writer.lines[0].split()[0] == "9"
    ulte = next(line for line in writer.lines if " ulte " in line)
    assert ulte.split()[3] == "5"
    assert node == int(writer.lines[-1].split()[0])


X, Y = z3.BitVec("s_5", 8), z3.BitVec("s_6", 8)
I = z3.BitVec("i_7", 4)
MEM = z3.Array("s_8", z3.BitVecSort(4), z3.BitVecSort(8))


@pytest.mark.parametrize("formula", [
    z3.ULE(X, 9),
    z3.And(X != 3, Y != 4, X > -2),
    z3.Or(z3.Xor(X == 0, Y == 0), z3.Implies(X == 1, z3.BoolVal(False))),
    (X & 0xF0) == 0x30,
    z3.Concat(I, z3.Extract(3, 0, X)) == Y,
    z3.ZeroExt(4, I) == z3.SignExt(4, z3.Extract(3, 0, Y)),
    z3.Distinct(X, Y, z3.Select(MEM, I)),
    z3.RotateLeft(X, 3) == z3.RotateRight(Y, 2),
    z3.RotateLeft(X, z3.ZeroExt(4, I)) == z3.RotateRight(Y, X),
    z3.RepeatBitVec(2, I) == X,
    z3.If(X == 0, Y, X + Y * 3) == 7,
    z3.UDiv(X, Y) == z3.URem(X, 3),
    X / Y == z3.SRem(X, Y) + X % Y,
    (X << 1) == (z3.LShR(Y, 2) ^ (X >> 1)),
    -X == ~Y,
    z3.Select(z3.Store(MEM, I, X), I) == X,
    MEM == z3.Store(MEM, I, z3.Select(MEM, I)),
], ids=["ule", "and-ne-sgt", "xor-implies", "mask", "concat-extract", "ext", "distinct3",
        "rotate", "rotate-variable", "repeat", "ite-arith", "udiv-urem", "sdiv-srem-smod", "shifts", "neg-not",
        "select-store", "array-eq"])
def test_pono_reads_written_formulas_back_unchanged(tmp_path, formula):
    writer = Btor2Writer(9)
    node = writer.bit(formula)
    # `bad not C` makes Pono's P equal C.
    text = WIDE + "\n".join(writer.lines) + f"\n{writer.next_id} bad -{node}\n"
    (prop,) = read_model("pono", _write(tmp_path, text)).properties
    assert _equivalent(prop.hypothesis, formula)


@pytest.mark.parametrize("bits", ["1" * 16000, "00" + "1010" * 4000], ids=["all-ones", "leading-zeros"])
def test_very_wide_constants_roundtrip_without_decimal_conversion(tmp_path, bits):
    width = len(bits)
    (formula,) = z3.parse_smt2_string(
        f"(declare-const s_3 (_ BitVec {width}))\n(assert (= s_3 #b{bits}))")
    writer = Btor2Writer(4)
    node = writer.bit(formula)
    literal = next(line for line in scan("\n".join(writer.lines)) if line.op == "const")
    assert literal.words[1] == bits
    declarations = f"1 sort bitvec 1\n2 sort bitvec {width}\n3 state 2 x\n"
    emitted = "\n".join(writer.lines) + f"\n{writer.next_id} bad -{node}\n"
    (prop,) = read_model("pono", _write(tmp_path, declarations + emitted)).properties
    assert _equivalent(prop.hypothesis, formula)
    writer.const(int(bits, 2), width)
    assert writer.lines[-1].split()[-1] == bits


@pytest.mark.parametrize("op, rotate", [("rol", z3.RotateLeft), ("ror", z3.RotateRight)])
def test_pono_reads_constant_and_variable_rotates(tmp_path, op, rotate):
    path = _write(tmp_path, f"""1 sort bitvec 1
2 sort bitvec 6
3 input 2 x
4 input 2 amount
5 constd 2 9
6 input 2 result
7 {op} 2 3 4
8 {op} 2 3 5
9 eq 1 7 6
10 eq 1 8 6
11 bad -9
12 bad -10
13 state 2 saved
14 next 2 13 7
""")
    x, amount, result = z3.BitVecs("i_3 i_4 i_6", 6)
    variable, constant = read_model("pono", path).properties
    assert _equivalent(variable.hypothesis, result == rotate(x, amount))
    assert _equivalent(constant.hypothesis, result == rotate(x, 9))
    system = read_transition_system("pono", path)
    assert _equivalent(system.step, z3.BitVec("s_13__next", 6) == rotate(x, amount))


def test_pono_reads_usubo_as_unsigned_borrow(tmp_path):
    path = _write(tmp_path, "1 sort bitvec 1\n2 sort bitvec 6\n3 input 2 x\n4 input 2 y\n"
                            "5 usubo 1 3 4\n6 bad -5\n")
    (prop,) = read_model("pono", path).properties
    x, y = z3.BitVecs("i_3 i_4", 6)
    assert _equivalent(prop.hypothesis, z3.ULT(x, y))


def test_zero_frontend_timeout_disables_source_dump_and_probe_timeouts(tmp_path, monkeypatch):
    path = _write(tmp_path, "1 sort bitvec 1\n2 sort bitvec 4\n3 input 2 x\n4 input 2 y\n"
                            "5 usubo 1 3 4\n6 bad -5\n7 bad 5\n")
    run = pono.subprocess.run
    set_options = z3.Solver.set
    source_timeouts, query_timeouts = [], []

    def record_source_timeout(*args, **kwargs):
        source_timeouts.append(kwargs["timeout"])
        return run(*args, **kwargs)

    def record_query_timeout(solver, *args, **kwargs):
        query_timeouts.append(kwargs["timeout"])
        return set_options(solver, *args, **kwargs)

    def unexpected_timer(*args, **kwargs):
        pytest.fail("an untimed Pono dump started a timer")

    monkeypatch.setattr(pono.subprocess, "run", record_source_timeout)
    monkeypatch.setattr(pono.threading, "Timer", unexpected_timer)
    monkeypatch.setattr(z3.Solver, "set", record_query_timeout)
    borrow, no_borrow = read_model("pono", path, timeout=0).properties
    assert read_transition_system("pono", path, timeout=0).bad_ids == [6, 7]
    assert source_timeouts == [None, None]
    assert query_timeouts == [0, 0]
    expected = z3.ULT(*z3.BitVecs("i_3 i_4", 4))
    assert _equivalent(borrow.hypothesis, expected)
    assert _equivalent(no_borrow.hypothesis, z3.Not(expected))


def test_pono_checks_only_the_operators_in_the_model(tmp_path):
    path = _write(tmp_path, "1 sort bitvec 1\n2 sort bitvec 4\n3 input 2 x\n4 input 2 y\n"
                            "5 usubo 1 3 4\n6 bad -5\n")
    fake = _fake_pono(tmp_path, """
from pathlib import Path
if ' usubo ' in Path(name).read_text():
    print('(declare-fun input3@0 () (_ BitVec 4))')
    print('(declare-fun input4@0 () (_ BitVec 4))')
    print('(push 1)')
    print('(assert (not (bvult input3@0 input4@0)))')
""")
    (prop,) = read_model(fake, path).properties
    assert _equivalent(prop.hypothesis, z3.ULT(*z3.BitVecs("i_3 i_4", 4)))


@pytest.mark.parametrize("op, sort", [("rol", 2), ("ror", 2), ("usubo", 1)])
@pytest.mark.parametrize("output, error", [
    (DUMP, "Pono misreads BTOR2"),
    ("print('sat')\n", "could not verify Pono's BTOR2"),
])
def test_pono_refuses_operators_without_confirmed_semantics(tmp_path, op, sort, output, error):
    path = _write(tmp_path, "1 sort bitvec 1\n2 sort bitvec 6\n3 input 2 x\n4 input 2 y\n"
                            f"5 {op} {sort} 3 4\n")
    fake = _fake_pono(tmp_path, output)
    for read in (read_model, read_transition_system):
        with pytest.raises(ValueError, match=f"{error} {op}"):
            read(fake, path)


def test_unknown_symbols_and_operators_are_reported():
    writer = Btor2Writer(9)
    with pytest.raises(EmitError, match="not a state or input"):
        writer.bit(z3.BitVec("stranger", 8) == 0)
    with pytest.raises(EmitError, match="no BTOR2 counterpart"):
        writer.bit(z3.BVMulNoOverflow(X, Y, False))
    with pytest.raises(EmitError, match="unsupported sort"):
        writer.bit(z3.BV2Int(X) == 3)


# --- Running Pono and the verification experiment -----------------------------------

def test_run_pono_reads_the_verdict_after_solver_warnings(tmp_path):
    fake = _fake_pono(tmp_path, "print('[bzla] warning: constant arrays'); print('unsat'); print('b0')\n")
    result = run_pono(fake, tmp_path / "m.btor2", "ic3ia", 10, 10)
    assert result.verdict == "unsat"
    assert "constant arrays" in result.detail


@pytest.mark.parametrize(("verdict", "status"), [("sat", 0), ("unsat", 1), ("unknown", 255)])
def test_run_pono_accepts_pinned_verdict_exit_codes(tmp_path, verdict, status):
    fake = _fake_pono(tmp_path, f"print({verdict!r}); sys.exit({status})\n")
    result = run_pono(fake, tmp_path / "m.btor2", "bmc", 0, 10)
    assert (result.verdict, result.returncode) == (verdict, status)


def test_run_pono_reports_errors_and_timeouts(tmp_path):
    broken = _fake_pono(tmp_path, "sys.stderr.write('parse failure'); sys.exit(1)\n")
    assert (result := run_pono(broken, tmp_path / "m", "bmc", 0, 10)).verdict == "error"
    assert result.detail == "parse failure"
    crash = _fake_pono(tmp_path, "import os, signal\nprint('sat', flush=True)\nos.kill(os.getpid(), signal.SIGSEGV)\n")
    result = run_pono(crash, tmp_path / "m", "ic3ia", 10, 10)
    assert result.verdict == "error" and "Pono crashed with signal 11" in result.detail
    failed = _fake_pono(tmp_path, "print('sat'); print('fatal failure', file=sys.stderr); sys.exit(2)\n")
    result = run_pono(failed, tmp_path / "m", "ic3ia", 10, 10)
    assert result.verdict == "error" and "fatal failure" in result.detail
    slow = _fake_pono(tmp_path, "import time; time.sleep(5)\n")
    assert run_pono(slow, tmp_path / "m", "bmc", 0, 0.2).verdict == "timeout"


def test_verification_file_adds_p_implies_c_and_keeps_the_model(tmp_path):
    model = verify._Model(_write(tmp_path, COUNTER), "pono", 30)
    formula = model.formula("(bvule s_5 #x09)")
    text = "\n".join(model.file(11, [formula])) + "\n"
    lines = scan(text)
    assert [l.op for l in lines].count("init") == 1 and [l.op for l in lines].count("constraint") == 2
    assert [l.words for l in lines if l.op == "bad"] == [("10",)]
    # Have Pono read the added constraint's term: as `bad -term`, its P is the term itself.
    added = [line for line in lines if line.op == "constraint"][-1]
    probe = without(text, lines, frozenset({"bad"})) + [f"{lines[-1].id + 1} bad -{added.words[0]}"]
    (prop,) = read_model("pono", _write(tmp_path, "\n".join(probe) + "\n", "probe.btor2")).properties
    assert _equivalent(prop.hypothesis, z3.Or(z3.UGE(z3.BitVec("s_5", 8), 10), formula))


VERIFY_PONO = """
if '--printing-smt-solver' in args:
""" + "\n".join("    " + line for line in DUMP.strip().splitlines()) + """
else:
    print(VERDICT)
"""


def _report(tmp_path: Path) -> Path:
    path = _write(tmp_path, COUNTER, "counter.btor2")
    write_report(analyze([path], tmp_path / "run", GenerationOptions()), tmp_path / "run")
    return tmp_path / "run"


def test_verify_summarizes_matching_verdicts(tmp_path):
    report = _report(tmp_path)
    fake = _fake_pono(tmp_path, "VERDICT = 'unsat'\n" + VERIFY_PONO)
    result, code = verify.run(report, tmp_path / "verify", pono=fake, engines=["ic3ia", "ind"])
    assert code == 0, result
    assert result["summary"]["runs"] == 2 and result["summary"]["inconsistent"] == 0
    assert all(row["constraints"] > 0 and row["constraints_unsupported"] == 0 for row in result["runs"])
    assert (tmp_path / "verify" / "verify.json").is_file() and (tmp_path / "verify" / "verify.csv").is_file()
    assert not list((tmp_path / "verify" / "btor2").iterdir())  # Nothing kept without a reason.
    with pytest.raises(FileExistsError):
        verify.run(report, tmp_path / "verify", pono=fake)


def test_verify_flags_verdicts_changed_by_the_constraints(tmp_path):
    report = _report(tmp_path)
    fake = _fake_pono(tmp_path, "VERDICT = 'unsat' if 'constrained' in name else 'sat'\n" + VERIFY_PONO)
    result, code = verify.run(report, tmp_path / "verify", pono=fake)
    assert code == 1
    (row,) = result["runs"]
    assert not row["consistent"]
    assert (tmp_path / "verify" / row["baseline_file"]).is_file()
    assert (tmp_path / "verify" / row["constrained_file"]).is_file()


def test_verify_rejects_a_changed_model(tmp_path):
    report = _report(tmp_path)
    (tmp_path / "counter.btor2").write_text(COUNTER.replace("constd 2 10", "constd 2 11"))
    result, code = verify.run(report, tmp_path / "verify", pono=_fake_pono(tmp_path, "VERDICT = 'unsat'\n" + VERIFY_PONO))
    assert code == 1
    assert "SHA-256 mismatch" in result["errors"][0]["error"]


def test_real_pono_gives_matching_verdicts_on_the_examples(tmp_path):
    write_report(analyze(EXAMPLES, tmp_path / "run", GenerationOptions()), tmp_path / "run")
    engines = ["ic3ia", "ind"]
    result, code = verify.run(tmp_path / "run", tmp_path / "verify", engines=engines, timeout=30)
    assert code == 0, result["summary"]
    assert result["summary"]["constrained_solved"] == result["summary"]["baseline_solved"] > 0
    array_verdicts = {
        (row["property_id"], row["engine"]): (row["baseline"], row["constrained"])
        for row in result["runs"]
        if Path(row["model"]).name == "array.btor2" and row["property_id"] in {17, 20}
    }
    assert array_verdicts == {(prop, engine): ("sat", "sat") for prop in (17, 20) for engine in engines}
