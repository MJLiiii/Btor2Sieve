"""Enforce a per-invocation wall deadline for the benchmark's Pono processes."""

from __future__ import annotations

import os
from pathlib import Path
import selectors
import subprocess
from time import monotonic

from btor2sieve.pono import PonoResult, parse_pono_result

if __package__:
    from .parallel_evaluate import POLL_SECONDS, _ProcessGroups, _sample, _stop_and_reap
else:
    from parallel_evaluate import POLL_SECONDS, _ProcessGroups, _sample, _stop_and_reap


_GROUPS = _ProcessGroups()
_PHASES = {"extraction", "replay", "staging", "solving"}


def _read_phase(path):
    try:
        marker = path.read_text().strip()
    except FileNotFoundError:
        return None
    return marker if marker in _PHASES else None


def _capture(process, stdout, stderr, deadline, phase_file, phase, memory_limit):
    """Observe both output streams and the exit while retaining the leader's PID."""
    try:
        pidfd = os.pidfd_open(process.pid)
    except (AttributeError, OSError):
        pidfd = None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, stdout)
            selector.register(process.stderr, selectors.EVENT_READ, stderr)
            if pidfd is not None:
                selector.register(pidfd, selectors.EVENT_READ)
            open_streams, exited, next_sample = 2, False, 0.0
            while True:
                now = monotonic()
                if now >= deadline:
                    return "timeout", now, phase

                if not exited:
                    exited = bool(os.waitid(os.P_PID, process.pid,
                                            os.WEXITED | os.WNOHANG | os.WNOWAIT))
                finished = exited and not open_streams
                over_memory = False
                if phase_file is not None and (now >= next_sample or finished):
                    marker = _read_phase(phase_file)
                    phase = marker or phase
                    next_sample = now + POLL_SECONDS
                    if marker == "extraction":
                        _, memory = _sample(process.pid, _GROUPS)
                        if memory > memory_limit:
                            # Extraction may finish while /proc is being sampled.
                            marker = _read_phase(phase_file)
                            phase = marker or phase
                            over_memory = marker == "extraction"

                now = monotonic()
                if now >= deadline:
                    return "timeout", now, phase
                if over_memory:
                    return "oom", now, phase
                if finished:
                    return None, now, phase

                wake_at = deadline
                if phase_file is not None:
                    wake_at = min(wake_at, next_sample)
                if pidfd is None:
                    wake_at = min(wake_at, now + POLL_SECONDS)
                for key, _ in selector.select(max(0, wake_at - now)):
                    if key.fd == pidfd:
                        selector.unregister(key.fileobj)
                        continue
                    chunk = os.read(key.fd, 65536)
                    if chunk:
                        key.data.extend(chunk)
                    else:
                        selector.unregister(key.fileobj)
                        open_streams -= 1
    finally:
        if pidfd is not None:
            os.close(pidfd)


def run_tool(command, *, timeout_seconds, phase_file=None, memory_limit_mib=4096) -> dict:
    """Launch directly, supervise one deadline, and interpret Pono's captured output.

    A constrained worker publishes its phase to `phase_file` and execs Pono in
    the same process group. Enable the sampled Linux group memory limit while
    that file reads ``extraction``. Startup before the first marker and all
    subsequent phases share the same wall deadline.
    """
    started = monotonic()
    deadline = started + timeout_seconds
    phase = "solving" if phase_file is None else "startup"
    phase_file = None if phase_file is None else Path(phase_file)
    timeout_detail = f"Exceeded the {timeout_seconds:g}s wall deadline"

    if started >= deadline:
        result = PonoResult("timeout", 0.0, detail=timeout_detail)
    else:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True)
        except OSError as exc:
            result = PonoResult("error", monotonic() - started, detail=str(exc))
        else:
            with process:
                try:
                    stdout, stderr = bytearray(), bytearray()
                    limit, finished, phase = _capture(process, stdout, stderr, deadline,
                                                      phase_file, phase, memory_limit_mib << 20)
                finally:
                    _stop_and_reap(process)
            seconds = finished - started
            if limit == "timeout":
                if phase_file is not None:
                    phase = _read_phase(phase_file) or phase
                result = PonoResult("timeout", seconds, detail=timeout_detail)
            elif limit == "oom":
                detail = f"Exceeded the {memory_limit_mib} MiB extraction memory limit"
                result = PonoResult("oom", seconds, detail=detail)
            else:
                result = parse_pono_result(stdout.decode(errors="replace"), stderr.decode(errors="replace"),
                                           process.returncode, seconds)

    return {**vars(result), "stage": "execution", "phase": phase}
