"""Exercise the benchmark deadline with real process groups and fake Pono runs."""

from pathlib import Path
import subprocess
import sys
from textwrap import dedent
import time

import pytest


@pytest.fixture
def supervisor(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import benchmark_deadline
    return benchmark_deadline


def command(code, *args):
    return [sys.executable, "-c", dedent(code), *map(str, args)]


def assert_stopped(pid_file):
    pids = pid_file.read_text().split()
    deadline = time.monotonic() + 2
    for pid in pids:
        stat = Path(f"/proc/{pid}/stat")
        while True:
            try:
                state = stat.read_text().rsplit(")", 1)[1].split()[0]
            except (FileNotFoundError, ProcessLookupError):
                break
            if state == "Z":
                break
            assert time.monotonic() < deadline, f"process {pid} survived cleanup"
            time.sleep(0.01)


@pytest.mark.parametrize(("stdout", "stderr", "returncode", "verdict", "detail"), [
    ("warning: example\nunsat", "", 1, "unsat", "warning: example"),
    ("unknown", "", 255, "unknown", None),
    ("sat", "diagnostic", 1, "error", "Pono exited with status 1 after printing sat: diagnostic"),
    ("", "sat", 0, "error", "sat"),
])
def test_validates_pono_stdout_and_exit(supervisor, stdout, stderr, returncode, verdict, detail):
    result = supervisor.run_tool(command("""
        import sys
        stdout, stderr, code = sys.argv[1:]
        print(stdout)
        print(stderr, file=sys.stderr)
        sys.exit(int(code))
    """, stdout, stderr, returncode), timeout_seconds=2)
    assert 0 <= result.pop("seconds") < 2
    assert result == dict(verdict=verdict, stage="execution", returncode=returncode,
                          phase="solving", detail=detail)


def test_launch_failure_is_execution_error(supervisor, tmp_path):
    result = supervisor.run_tool([tmp_path / "missing"], timeout_seconds=2)
    assert result["verdict"] == "error" and result["stage"] == "execution"
    assert result["returncode"] is None and 0 <= result["seconds"] < 2
    assert "missing" in result["detail"]


def test_late_startup_cannot_pass_a_completed_verdict(supervisor, monkeypatch):
    launch = subprocess.Popen

    def slow_launch(*args, **kwargs):
        process = launch(*args, **kwargs)
        time.sleep(0.2)
        return process

    monkeypatch.setattr(supervisor.subprocess, "Popen", slow_launch)
    result = supervisor.run_tool(command("print('sat')"), timeout_seconds=0.1)
    assert result["verdict"] == "timeout" and result["returncode"] is None
    assert result["seconds"] >= 0.2


def test_collects_both_streams_and_excludes_cleanup_time(supervisor, monkeypatch):
    stop_and_reap = supervisor._stop_and_reap

    def slow_cleanup(process):
        stop_and_reap(process)
        time.sleep(0.6)

    monkeypatch.setattr(supervisor, "_stop_and_reap", slow_cleanup)
    result = supervisor.run_tool(command("""
        import sys
        print('x' * (1 << 20), file=sys.stderr)
        print('x' * (1 << 20))
        print('sat')
    """), timeout_seconds=0.5)
    assert result["verdict"] == "sat" and result["seconds"] < 0.5


@pytest.mark.parametrize("phase_name", ["startup", "staging"])
def test_timeout_before_worker_can_launch_solver(supervisor, tmp_path, phase_name):
    phase, solver = tmp_path / "phase", tmp_path / "solver"
    result = supervisor.run_tool(command("""
        from pathlib import Path
        import os, sys, time
        if sys.argv[3] != 'startup':
            Path(sys.argv[1]).write_text(sys.argv[3])
        time.sleep(60)
        os.execv(sys.executable, [sys.executable, '-c',
                                 'from pathlib import Path; Path(%r).touch()' % sys.argv[2]])
    """, phase, solver, phase_name), timeout_seconds=0.5, phase_file=phase)
    assert result["verdict"] == "timeout" and result["phase"] == phase_name
    assert 0.5 <= result["seconds"] < 2
    assert not solver.exists()


def test_solving_uses_only_time_left_after_extraction(supervisor, tmp_path):
    phase, solver = tmp_path / "phase", tmp_path / "solver"
    result = supervisor.run_tool(command("""
        from pathlib import Path
        import os, sys, time
        phase = Path(sys.argv[1])
        phase.write_text('extraction')
        time.sleep(0.4)
        phase.write_text('solving')
        os.execv(sys.executable, [sys.executable, '-c',
                                 'from pathlib import Path; import time; '
                                 'Path(%r).touch(); time.sleep(0.5); print("sat")' % sys.argv[2]])
    """, phase, solver), timeout_seconds=0.7, phase_file=phase)
    assert solver.exists()
    assert result["verdict"] == "timeout" and result["phase"] == "solving"
    assert result["returncode"] is None and 0.7 <= result["seconds"] < 1.2


@pytest.mark.parametrize("inherits_pipes", [True, False])
def test_cleans_group_after_leader_exit(supervisor, tmp_path, inherits_pipes):
    pids = tmp_path / "pids"
    result = supervisor.run_tool(command("""
        from pathlib import Path
        import os, subprocess, sys
        stream = None if sys.argv[2] == 'True' else subprocess.DEVNULL
        child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                                 stdout=stream, stderr=stream)
        Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}')
        print('sat')
    """, pids, inherits_pipes), timeout_seconds=0.5)
    assert result["verdict"] == ("timeout" if inherits_pipes else "sat")
    assert_stopped(pids)


@pytest.mark.parametrize("phase_name", ["extraction", "replay", "staging", "solving", None])
def test_memory_cap_samples_group_only_in_extraction(supervisor, tmp_path, phase_name):
    phase, pids = tmp_path / "phase", tmp_path / "pids"
    result = supervisor.run_tool(command("""
        from pathlib import Path
        import os, subprocess, sys, time
        child = subprocess.Popen([sys.executable, '-c',
                                   'import time; memory = bytearray(32 << 20); time.sleep(0.7)'])
        memory = bytearray(32 << 20)
        Path(sys.argv[2]).write_text(f'{os.getpid()} {child.pid}')
        Path(sys.argv[1]).write_text(sys.argv[3])
        child.wait()
        print('sat')
    """, phase, pids, phase_name or "extraction"), timeout_seconds=3,
        phase_file=phase if phase_name else None, memory_limit_mib=64)
    assert result["verdict"] == ("oom" if phase_name == "extraction" else "sat")
    assert result["phase"] == (phase_name or "solving")
    assert_stopped(pids)


def test_cleans_group_when_monitoring_raises(supervisor, monkeypatch, tmp_path):
    phase, pids = tmp_path / "phase", tmp_path / "pids"

    def fail_sample(*args):
        raise RuntimeError("sampling failed")

    monkeypatch.setattr(supervisor, "_sample", fail_sample)
    with pytest.raises(RuntimeError, match="sampling failed"):
        supervisor.run_tool(command("""
            from pathlib import Path
            import os, subprocess, sys, time
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
            Path(sys.argv[2]).write_text(f'{os.getpid()} {child.pid}')
            Path(sys.argv[1]).write_text('extraction')
            time.sleep(60)
        """, phase, pids), timeout_seconds=2, phase_file=phase)
    assert_stopped(pids)
