"""Run one fresh constrained Pono trial under the caller's resource supervisor."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile

import z3

from btor2sieve import pipeline, verify
from btor2sieve.implied import BUDGET_NAMES, GenerationOptions
from btor2sieve.pono import ENGINES, scan, sha256_file
from btor2sieve.replay import replay
from scripts.end_to_end_summary import REPLAY_TIMEOUT_MS
from scripts.full_suite_trial import _constraints


BACKENDS = ("z3", "cvc5")
_TRIAL_ERRORS = (OSError, ValueError, KeyError, TypeError, RuntimeError, MemoryError, z3.Z3Exception)


def _json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _publish(path: Path, text: str) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _extract(source: Path, output: Path, pono: str, property_id: int, input_hash: str) -> tuple[list[dict], dict]:
    options = GenerationOptions(timeout_ms=0, **dict.fromkeys(BUDGET_NAMES))
    (output / "obligations").mkdir(parents=True)
    report = {"models": [], "summaries": [], "records": [], "errors": []}
    # Use the native single-model pipeline without the CLI's rendering and the
    # batch wrapper's separate, timed Pono version probe.
    pipeline._analyze_model(source, "m0000", output, options, False, property_id, 100, report, pono, 0)
    (model,) = report["models"]
    (scope,) = model["scopes"]
    (summary,) = report["summaries"]
    scope_name = f"property:{property_id}"
    hypothesis = scope["hypothesis_result"]
    if (model["sha256"] != input_hash or scope["property_id"] != property_id or scope["name"] != scope_name
            or not summary["search"]["complete"] or hypothesis not in {"sat", "unsat"}):
        raise ValueError("Incomplete or invalid fresh property extraction evidence")

    accepted = [record for record in report["records"] if record["status"] == "accepted"]
    model_id = model["id"]
    obligations = {f"{model_id}:{scope_name}:hypothesis": ("hypothesis", hypothesis, scope["sha256"])}
    for record in accepted:
        if (hypothesis != "sat" or record["solver_result"] != "unsat" or record["model_id"] != model_id
                or record["property_id"] != property_id or record["scope"] != scope_name
                or record["id"] in obligations or "obligations" in record):
            raise ValueError(f"Invalid accepted implication evidence for {record['id']}")
        obligations[record["id"]] = ("implication", "unsat", record["sha256"])
    manifest = {"models": [{"id": model_id, "scopes": [scope]}], "records": accepted, "errors": []}
    (output / "results.json").write_text(_json(manifest), encoding="utf-8")
    return accepted, obligations


def _replay_backend(output: Path, backend: str, obligations: dict, receipt: dict) -> str | None:
    result, code = replay(output, backend=backend, timeout_ms=REPLAY_TIMEOUT_MS, accepted_only=True)
    checks = result["checks"]
    # The replay API compares against the report's verdicts. Also require the
    # complete, unique check roster and the verdicts implied by acceptance.
    seen = set()
    bad_check = None
    for check in checks:
        check_id = check["id"]
        kind, expected, _ = obligations.get(check_id, (None, None, None))
        if (check_id in seen or expected is None or check.get("kind") != kind
                or check.get("expected") != expected or check["status"] != expected
                or check["matches"] is not True):
            if bad_check is None:
                bad_check = f"{check_id}: {check.get('reason') or check['status']}"[:200]
        seen.add(check_id)
    valid = (code == 0 and result["backend"] == backend and result["incomplete_run_errors"] == 0
             and len(checks) == result["checked"] == len(obligations) and result["mismatched"] == 0
             and seen == obligations.keys() and bad_check is None)
    receipt.update(status="passed" if valid else "failed", returncode=code, checked=result["checked"],
                   mismatched=result["mismatched"], outcomes=dict(Counter(check["status"] for check in checks)))
    if not valid:
        return f"{backend} replay failed" + (f" ({bad_check})" if bad_check else "")
    return None


def _stage(source: Path, target: Path, pono: str, property_id: int, eligible: list[dict]) -> tuple[int, int]:
    text = source.read_bytes().decode("utf-8")
    removed = {line.number for line in scan(text) if line.op in verify.VERIFY_DROPPED
               and not (line.op == "bad" and line.id == property_id)}
    original = "".join(line for number, line in enumerate(text.splitlines(keepends=True), 1)
                       if number not in removed)
    added, injected, unsupported = [], 0, 0
    if eligible:
        model = verify._Model(source, pono, 0)
        added, injected, unsupported = _constraints(model, property_id, eligible)
    if added:
        if not original.endswith("\n"):
            original += "\n"
        original += "\n".join(added) + "\n"
    target.write_text(original, encoding="utf-8")
    return injected, unsupported


def _run(input_path: Path, engine: str, bound: int, work: Path, pono: str) -> int:
    evidence = dict(schema_version=1, property_id=None, input_sha256=None, obligations_sha256=None,
                    obligations_count=None, hypothesis_sha256=None, staged_sha256=None, accepted=None,
                    eligible=None, injected=None, unsupported=None, error=None,
                    replay={backend: dict(status="not_run", checked=None, mismatched=None, outcomes=None,
                                          returncode=None, timeout_ms=REPLAY_TIMEOUT_MS) for backend in BACKENDS})

    def save() -> None:
        _publish(work / "evidence.json", _json(evidence) + "\n")

    _publish(work / "phase", "extraction")
    save()
    output = work / "extraction"
    snapshot = work / "source.btor2"
    staged = work / "constrained.btor2"
    # The frontend creates its own temporary copies. Keep them in the trial
    # directory even if the supervisor has to kill the worker and its children.
    old_tempdir = tempfile.tempdir
    tempfile.tempdir = str(work)
    try:
        source = input_path.read_bytes()
        evidence["input_sha256"] = sha256(source).hexdigest()
        save()
        bads = [line.id for line in scan(source.decode("utf-8")) if line.op == "bad"]
        if len(bads) != 1:
            raise ValueError(f"Expected exactly one bad directive in {input_path}, found {len(bads)}")
        (property_id,) = bads
        evidence["property_id"] = property_id
        snapshot.write_bytes(source)
        del source
        accepted, obligations = _extract(snapshot, output, pono, property_id, evidence["input_sha256"])
        eligible = [row for row in accepted if not row["syntactically_same_as_hypothesis"]]
        evidence.update(accepted=len(accepted), eligible=len(eligible), obligations_count=len(obligations),
                        obligations_sha256=sha256(_json(obligations).encode()).hexdigest(),
                        hypothesis_sha256=next(digest for kind, _, digest in obligations.values()
                                               if kind == "hypothesis"))
        save()

        _publish(work / "phase", "replay")
        failures = []
        for backend, receipt in evidence["replay"].items():
            receipt["status"] = "running"
            save()
            try:
                failure = _replay_backend(output, backend, obligations, receipt)
            except _TRIAL_ERRORS as exc:
                receipt["status"] = "failed"
                failure = f"{backend} replay failed ({str(exc)[:200] or type(exc).__name__})"
            if failure:
                failures.append(failure)
            save()
        if failures:
            raise ValueError(", ".join(failures))

        _publish(work / "phase", "staging")
        if sha256_file(snapshot) != evidence["input_sha256"]:
            raise ValueError("Input snapshot changed before staging")
        injected, unsupported = _stage(snapshot, staged, pono, property_id, eligible)
        evidence.update(injected=injected, unsupported=unsupported, staged_sha256=sha256_file(staged))
        save()

        _publish(work / "phase", "solving")
        os.execvp(pono, [pono, "-e", engine, "-k", str(bound), str(staged)])
    except _TRIAL_ERRORS as exc:
        evidence["error"] = (str(exc) or type(exc).__name__)[:500]
        save()
        print(f"constrained trial: {evidence['error']}", file=sys.stderr)
        return 1
    finally:
        tempfile.tempdir = old_tempdir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--engine", choices=ENGINES, required=True)
    parser.add_argument("--bound", type=int, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--pono", required=True)
    args = parser.parse_args(argv)
    if args.bound <= 0:
        parser.error("--bound must be positive")
    return _run(args.input, args.engine, args.bound, args.work.resolve(), args.pono)


if __name__ == "__main__":
    raise SystemExit(main())
