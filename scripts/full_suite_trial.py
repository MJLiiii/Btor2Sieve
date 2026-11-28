"""Stage and time paired Pono checks for every bad property of one model."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from hashlib import sha256
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory

import z3

from btor2sieve import verify
from btor2sieve.pono import Btor2Writer, EmitError, scan


ENGINES = ("ic3ia", "ind")
BOUND = 1000
TIMEOUT_SECONDS = 10
BASELINE_FIRST = (True, False, False, True)


def _stage(path: Path, text: str) -> Path | str:
    """Return a staged input file or the reason it could not be prepared."""
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        return f"Could not stage {path.name}: {exc}"
    return path


def _constraints(model: verify._Model, property_id: int, records: list[dict]) -> tuple[list[str], int, int]:
    formulas = []
    unsupported = 0
    for record in records:
        try:
            formula = model.formula(record["expression"])
            Btor2Writer(model.first_id).bit(formula)
        except (EmitError, z3.Z3Exception):
            unsupported += 1
        else:
            formulas.append(formula)
    if not formulas:
        return [], 0, unsupported
    # The verifier appends the guarded constraints and a new bad directive.
    # The trial already keeps the original bad directive in both inputs.
    added = model.file(property_id, formulas)[len(model.base):-1]
    return added, len(formulas), unsupported


def _check(staged: Path | str, engine: str, timeout_seconds: float = TIMEOUT_SECONDS) -> dict:
    if isinstance(staged, str):
        return dict(verdict="error", seconds=None, detail=staged, returncode=None, stage="prep_error")
    try:
        result = verify.run_pono("pono", staged, engine, BOUND, timeout_seconds)
    except (OSError, ValueError) as exc:
        return dict(verdict="error", seconds=None, detail=str(exc), returncode=None, stage="invocation_error")
    return dict(verdict=result.verdict, seconds=result.seconds, detail=result.detail,
                returncode=result.returncode, stage="execution")


def _trials(property_id: int, baseline: Path | str, constrained: Path | str,
            constraints: int = 0, unsupported: int = 0, *, timeout_seconds: float) -> Iterator[dict]:
    for engine in ENGINES:
        for repetition, baseline_first in enumerate(BASELINE_FIRST, start=1):
            if baseline_first:
                base_result = _check(baseline, engine, timeout_seconds)
                constrained_result = _check(constrained, engine, timeout_seconds)
            else:
                constrained_result = _check(constrained, engine, timeout_seconds)
                base_result = _check(baseline, engine, timeout_seconds)
            base_verdict, constrained_verdict = base_result["verdict"], constrained_result["verdict"]
            consistent = (base_verdict == constrained_verdict
                          if base_verdict in verify.DEFINITE and constrained_verdict in verify.DEFINITE else None)
            yield dict(property_id=property_id, engine=engine, repetition=repetition,
                       baseline_first=baseline_first, bound=BOUND, timeout_seconds=timeout_seconds,
                       constraints=constraints, constraints_unsupported=unsupported,
                       baseline=base_result, constrained=constrained_result,
                       consistent=consistent)


def run_model(model_path: Path, model_report: dict, output_dir: Path, *,
              timeout_seconds: float = TIMEOUT_SECONDS) -> Iterator[dict]:
    """Yield trial rows for a single-model implied extraction report and its source file.

    The caller attaches the corpus model identifier and extraction status. Empty
    scopes use two identical isolated inputs and both invocations are timed.
    The wall limit applies to frontend parsing during preparation and to each
    solver invocation. Only the solver invocations contribute trial times.
    """
    if type(timeout_seconds) not in (int, float) or not isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("Timeout must be positive and finite")
    (entry,) = model_report["models"]
    expected = [scope["property_id"] for scope in entry["scopes"]]
    try:
        source = model_path.read_bytes()
        if sha256(source).hexdigest() != entry["sha256"]:
            raise ValueError(f"{model_path} does not match the input SHA-256")
        text = source.decode("utf-8")
        lines = scan(text)
    except (OSError, ValueError) as exc:
        for property_id in expected:
            yield from _trials(property_id, str(exc), str(exc), timeout_seconds=timeout_seconds)
        return

    bad_lines = {line.id: line.number for line in lines if line.op == "bad"}
    properties = dict.fromkeys([*bad_lines, *expected])
    split_lines = text.splitlines(keepends=True)
    removed = {line.number for line in lines if line.op in verify.VERIFY_DROPPED}
    accepted = defaultdict(list)
    for record in model_report["records"]:
        if (record["model_id"] == entry["id"] and record["status"] == "accepted"
                and not record.get("syntactically_same_as_hypothesis")
                and record["property_id"] in bad_lines):
            accepted[record["property_id"]].append(record)

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        staged = TemporaryDirectory(prefix="btor2-", dir=output_dir)
    except OSError as exc:
        for property_id in properties:
            yield from _trials(property_id, str(exc), str(exc), timeout_seconds=timeout_seconds)
        return

    with staged as directory:
        scratch = Path(directory)
        model = None
        model_error = None
        if accepted:
            try:
                snapshot = scratch / "source.btor2"
                snapshot.write_bytes(source)
                model = verify._Model(snapshot, "pono", timeout_seconds)
            except (OSError, ValueError, z3.Z3Exception) as exc:
                model_error = str(exc)

        for property_id in properties:
            kept = bad_lines.get(property_id)
            if kept is None:
                detail = f"Bad directive {property_id} not found in {model_path}"
                yield from _trials(property_id, detail, detail, timeout_seconds=timeout_seconds)
                continue
            original = "".join(line for number, line in enumerate(split_lines, start=1)
                               if number == kept or number not in removed)
            baseline = _stage(scratch / "baseline.btor2", original)
            records = accepted.get(property_id, [])
            constraints = unsupported = 0
            constrained: Path | str
            try:
                if records and model_error is not None:
                    constrained = model_error
                else:
                    added = []
                    if records:
                        assert model is not None
                        added, constraints, unsupported = _constraints(model, property_id, records)
                    augmented = original
                    if added:
                        if not augmented.endswith("\n"):
                            augmented += "\n"
                        augmented += "\n".join(added) + "\n"
                    constrained = _stage(scratch / "constrained.btor2", augmented)
            except (OSError, ValueError, KeyError, z3.Z3Exception) as exc:
                constrained = str(exc)
            yield from _trials(property_id, baseline, constrained, constraints, unsupported,
                               timeout_seconds=timeout_seconds)
