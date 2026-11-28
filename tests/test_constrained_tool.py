"""The constrained trial's phase, evidence, and Pono handoff contract."""

from hashlib import sha256
import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys

import pytest

from btor2sieve.pono import scan
from scripts import constrained_tool as worker


MODEL = """1 sort bitvec 1
2 sort bitvec 4
3 state 2 x
4 constd 2 2
5 mul 2 3 4
6 constd 2 10
7 eq 1 5 6
8 bad -7 selected
9 one 1
10 constraint 9 environment
11 fair 7 fairness
12 justice 1 7
"""


@pytest.fixture
def pono():
    pytest.importorskip("cvc5")
    executable = which("pono")
    if executable is None:
        pytest.skip("Pono is required for the native trial")
    return executable


def _args(source, work, pono):
    return ["--input", str(source), "--engine", "ic3ia", "--bound", "1000",
            "--work", str(work), "--pono", str(pono)]


def _evidence(work):
    return json.loads((work / "evidence.json").read_text())


def test_cli_reextracts_and_execs_pono_in_the_supervised_process_group(tmp_path, pono):
    source = tmp_path / "input.btor2"
    source.write_text(MODEL)
    commands = tmp_path / "pono-commands.jsonl"
    wrapper = tmp_path / "observe-pono"
    wrapper.write_text(f"""#!{sys.executable}
from pathlib import Path
import json, os, sys
frontend = '--logging-smt-solver' in sys.argv
work = Path(sys.argv[-1]).parents[int(frontend)]
with open({str(commands)!r}, 'a') as log:
    log.write(json.dumps([os.getpid(), os.getpgrp(), (work / 'phase').read_text(), sys.argv[1:]]) + '\\n')
if frontend:
    os.write(1, b'captured frontend output\\n')
os.execv({pono!r}, [{pono!r}, *sys.argv[1:]])
""")
    wrapper.chmod(0o755)
    root = Path(__file__).resolve().parents[1]
    for trial in range(2):
        work = tmp_path / f"trial-{trial}"
        work.mkdir()
        with subprocess.Popen([sys.executable, "-m", "scripts.constrained_tool", *_args(source, work, wrapper)],
                              cwd=root, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              start_new_session=True) as process:
            stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr
        assert stdout.splitlines() == ["sat", "b0"]
        invocations = [json.loads(line) for line in commands.read_text().splitlines()]
        assert {group for _, group, _, _ in invocations} == {process.pid}
        frontends = invocations[:-1]
        assert [phase for _, _, phase, _ in frontends] == ["extraction", "extraction", "staging", "staging"]
        assert [args[:6] for _, _, _, args in frontends] == [
            ["-e", "bmc", "-k", "0", "-p", index] for index in ("1", "0", "1", "0")]
        assert all(pid != process.pid and Path(args[-1]).is_relative_to(work) for pid, _, _, args in frontends)
        staged = work / "constrained.btor2"
        assert invocations[-1] == [process.pid, process.pid, "solving", ["-e", "ic3ia", "-k", "1000", str(staged)]]
        commands.unlink()

        assert (work / "phase").read_text() == "solving"
        evidence = _evidence(work)
        assert evidence["error"] is None
        assert evidence["property_id"] == 8
        assert evidence["input_sha256"] == sha256(source.read_bytes()).hexdigest()
        assert evidence["staged_sha256"] == sha256(staged.read_bytes()).hexdigest()
        assert len(evidence["hypothesis_sha256"]) == len(evidence["obligations_sha256"]) == 64
        assert evidence["obligations_count"] == evidence["accepted"] + 1
        assert evidence["accepted"] > evidence["eligible"] == evidence["injected"] > 0
        assert evidence["unsupported"] == 0
        assert set(evidence["replay"]) == {"z3", "cvc5"}
        for receipt in evidence["replay"].values():
            assert receipt == dict(status="passed", checked=evidence["obligations_count"], mismatched=0,
                                   outcomes={"sat": 1, "unsat": evidence["accepted"]},
                                   returncode=0, timeout_ms=5000)

        lines = scan(staged.read_text())
        assert [line.id for line in lines if line.op == "bad"] == [8]
        assert all(line.op not in {"fair", "justice"} for line in lines)
        by_id = {line.id: line for line in lines}
        guards = [by_id[int(line.words[0])] for line in lines if line.op == "constraint" and line.id != 10]
        assert by_id[10].op == "constraint"
        assert len(guards) == evidence["injected"]
        assert all(guard.op == "or" and guard.words[1] == "-7" for guard in guards)


def test_bad_obligation_fails_closed_after_both_replays(tmp_path, monkeypatch, capsys, pono):
    source = tmp_path / "input.btor2"
    source.write_text(MODEL)
    work = tmp_path / "trial"
    work.mkdir()
    extract = worker.pipeline._analyze_model
    run_replay = worker.replay

    def tamper_then_replay(output, *, backend, timeout_ms, accepted_only):
        assert (work / "phase").read_text() == "replay"
        assert _evidence(work)["replay"][backend]["status"] == "running"
        assert timeout_ms == 5000 and accepted_only
        if backend == "z3":
            report = json.loads((output / "results.json").read_text())
            (output / report["records"][0]["obligation"]).write_text("(assert false)\n(check-sat)\n")
        return run_replay(output, backend=backend, timeout_ms=timeout_ms, accepted_only=accepted_only)

    def untimed_extract(path, model_id, output, options, reuse, property_id, max_reuse, report, binary, timeout):
        assert timeout == options.timeout_ms == 0
        assert not reuse and not options.matched_budgets
        assert all(getattr(options, name) is None for name in worker.BUDGET_NAMES)
        return extract(path, model_id, output, options, reuse, property_id, max_reuse, report, binary, timeout)

    monkeypatch.setattr(worker.pipeline, "_analyze_model", untimed_extract)
    monkeypatch.setattr(worker, "replay", tamper_then_replay)
    monkeypatch.setattr(os, "execvp", lambda *_: pytest.fail("Invalid replay reached Pono"))
    assert worker.main(_args(source, work, pono)) == 1
    assert (work / "phase").read_text() == "replay"
    evidence = _evidence(work)
    assert evidence["injected"] is evidence["unsupported"] is None
    assert "obligation SHA-256 mismatch" in evidence["error"]
    for receipt in evidence["replay"].values():
        assert receipt == dict(status="failed", checked=evidence["obligations_count"], mismatched=1,
                               outcomes={"error": 1, "sat": 1, "unsat": evidence["accepted"] - 1},
                               returncode=1, timeout_ms=5000)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert evidence["error"] in captured.err


def test_staging_counts_unsupported_formulas_and_uses_untimed_frontend(tmp_path, monkeypatch, pono):
    source = tmp_path / "input.btor2"
    source.write_text(MODEL)
    staged = tmp_path / "staged.btor2"
    build_model = worker.verify._Model

    def untimed_model(path, binary, timeout):
        assert timeout == 0
        return build_model(path, binary, timeout)

    monkeypatch.setattr(worker.verify, "_Model", untimed_model)
    injected, unsupported = worker._stage(source, staged, pono, 8, [
        {"expression": "(bvuge s_3 #x5)"},
        {"expression": "(>= (bv2int s_3) 0)"},
    ])
    assert (injected, unsupported) == (1, 1)
    assert sum(line.op == "constraint" for line in scan(staged.read_text())) == 2


def test_vacuous_property_replays_hypothesis_and_runs_an_empty_variant(tmp_path, monkeypatch, pono):
    source = tmp_path / "always-bad.btor2"
    source.write_text("1 sort bitvec 1\n2 one 1\n3 bad 2\n")
    work = tmp_path / "trial"
    work.mkdir()

    def missing_exec(_executable, command):
        assert Path(command[-1]).read_bytes() == source.read_bytes()
        assert (work / "phase").read_text() == "solving"
        raise OSError("exec probe")

    monkeypatch.setattr(worker.verify, "_Model", lambda *_: pytest.fail("No eligible formulas to parse"))
    monkeypatch.setattr(os, "execvp", missing_exec)
    assert worker.main(_args(source, work, pono)) == 1
    evidence = _evidence(work)
    assert evidence["error"] == "exec probe"
    assert evidence["accepted"] == evidence["eligible"] == evidence["injected"] == evidence["unsupported"] == 0
    assert evidence["obligations_count"] == 1
    assert all(receipt["outcomes"] == {"unsat": 1} for receipt in evidence["replay"].values())


@pytest.mark.parametrize("bads", ["", "3 bad 2\n4 bad -2\n"])
def test_requires_exactly_one_bad_before_starting_frontend(tmp_path, monkeypatch, bads):
    source = tmp_path / "input.btor2"
    source.write_text(f"1 sort bitvec 1\n2 input 1 x\n{bads}")
    work = tmp_path / "trial"
    work.mkdir()
    monkeypatch.setattr(worker.pipeline, "_analyze_model", lambda *_: pytest.fail("Invalid property count"))
    assert worker.main(_args(source, work, "unused")) == 1
    assert (work / "phase").read_text() == "extraction"
    evidence = _evidence(work)
    assert "exactly one bad directive" in evidence["error"]
    assert evidence["accepted"] is None
    assert all(receipt["status"] == "not_run" for receipt in evidence["replay"].values())
