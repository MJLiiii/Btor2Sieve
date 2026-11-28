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
PREPARATION = ("startup", "extraction", "replay", "staging")
FALLBACK_REASONS = ("preparation_timeout", "preparation_oom", "preparation_error")


def _read_phase(path):
    try:
        marker = path.read_text().strip()
    except FileNotFoundError:
        return None
    return marker if marker in _PHASES else None


def _capture(process, stdout, stderr, deadline, phase_file, phase, memory_limit, prepare_deadline=None):
    """Observe both output streams and the exit while retaining the leader's PID.

    Returns ``(limit, time, phase)``. ``limit`` is ``timeout``, ``oom``,
    ``preparation_timeout`` (the worker had not reached ``solving`` by
    ``prepare_deadline``), or None when the process finished.
    """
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
                if now >= next_sample or finished:
                    next_sample = now + POLL_SECONDS
                    if phase_file is not None:
                        phase = _read_phase(phase_file) or phase
                    if memory_limit is not None and not finished:
                        _, memory = _sample(process.pid, _GROUPS)
                        over_memory = memory > memory_limit
                        if over_memory and phase_file is not None:
                            # The worker may have changed phase while /proc was sampled.
                            phase = _read_phase(phase_file) or phase

                now = monotonic()
                if now >= deadline:
                    return "timeout", now, phase
                if over_memory:
                    return "oom", now, phase
                if finished:
                    return None, now, phase
                if prepare_deadline is not None and now >= prepare_deadline and phase in PREPARATION:
                    phase = _read_phase(phase_file) or phase
                    if phase in PREPARATION:
                        return "preparation_timeout", now, phase

                wake_at = min(deadline, next_sample)
                if prepare_deadline is not None and phase in PREPARATION:
                    wake_at = min(wake_at, prepare_deadline)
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


def _execute(command, started, deadline, phase_file, phase, memory_limit, prepare_deadline=None):
    """Launch one process group and return its limit, end time, phase and output."""
    try:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        return "launch", monotonic(), phase, str(exc), "", None
    with process:
        try:
            stdout, stderr = bytearray(), bytearray()
            limit, finished, phase = _capture(process, stdout, stderr, deadline, phase_file, phase,
                                              memory_limit, prepare_deadline)
        finally:
            _stop_and_reap(process)
    if phase_file is not None and limit is not None:
        phase = _read_phase(phase_file) or phase
    return (limit, finished, phase, stdout.decode(errors="replace"), stderr.decode(errors="replace"),
            process.returncode)


def _interpret(limit, seconds, stdout, stderr, returncode, timeout_seconds, memory_limit_mib):
    if limit == "timeout":
        return PonoResult("timeout", seconds, detail=f"Exceeded the {timeout_seconds:g}s wall deadline")
    if limit == "oom":
        return PonoResult("oom", seconds, detail=f"Exceeded the {memory_limit_mib} MiB memory limit")
    if limit == "launch":
        return PonoResult("error", seconds, detail=stdout)
    return parse_pono_result(stdout, stderr, returncode, seconds)


def run_tool(command, *, timeout_seconds, phase_file=None, memory_limit_mib=4096,
             prepare_seconds=None, fallback_command=None) -> dict:
    """Launch directly, supervise one deadline, and interpret Pono's captured output.

    A constrained worker publishes its phase to `phase_file` and execs Pono in
    the same process group. The sampled Linux group memory limit applies to
    every phase of every invocation. Startup before the first marker and all
    subsequent phases share the same wall deadline.

    With `fallback_command`, a worker that has not reached ``solving`` within
    `prepare_seconds`, exceeds the memory limit before solving, or exits before
    solving is stopped, and `fallback_command` runs for the time left under the
    same deadline and memory limit. The result then has stage ``fallback`` and
    a ``fallback`` record of why and when preparation was abandoned.
    """
    started = monotonic()
    deadline = started + timeout_seconds
    phase = "solving" if phase_file is None else "startup"
    phase_file = None if phase_file is None else Path(phase_file)
    memory_limit = memory_limit_mib << 20
    fallback = fallback_command is not None and phase_file is not None
    if fallback and (prepare_seconds is None or not 0 < prepare_seconds < timeout_seconds):
        raise ValueError("fallback requires a preparation budget shorter than the deadline")
    prepare_deadline = started + prepare_seconds if fallback else None

    if started >= deadline:
        return {**vars(PonoResult("timeout", 0.0, detail=f"Exceeded the {timeout_seconds:g}s wall deadline")),
                "stage": "execution", "phase": phase}
    limit, finished, phase, stdout, stderr, returncode = _execute(
        command, started, deadline, phase_file, phase, memory_limit, prepare_deadline)

    reason = None
    if fallback and phase in PREPARATION:
        if limit == "preparation_timeout":
            reason = "preparation_timeout"
        elif limit == "oom":
            reason = "preparation_oom"
        elif limit in (None, "launch"):
            reason = "preparation_error"
    if reason is None:
        if limit == "preparation_timeout":  # Unreachable without a fallback; kept for safety.
            limit = "timeout"
        result = _interpret(limit, finished - started, stdout, stderr, returncode,
                            timeout_seconds, memory_limit_mib)
        return {**vars(result), "stage": "execution", "phase": phase}

    record = dict(reason=reason, phase=phase, seconds=finished - started, returncode=returncode,
                  detail=(stderr.strip() or stdout.strip())[-500:] or None)
    if monotonic() >= deadline:
        result = PonoResult("timeout", monotonic() - started,
                            detail=f"Exceeded the {timeout_seconds:g}s wall deadline")
    else:
        limit, finished, _, stdout, stderr, returncode = _execute(
            fallback_command, started, deadline, None, "solving", memory_limit)
        result = _interpret(limit, finished - started, stdout, stderr, returncode,
                            timeout_seconds, memory_limit_mib)
    return {**vars(result), "stage": "fallback", "phase": "solving", "fallback": record}
