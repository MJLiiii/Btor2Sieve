"""Verify the frozen full-suite corpus and prepare compact Pono timing inputs."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterator
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path, PurePosixPath

from btor2sieve.pono import scan, sha256_file


DEFAULT_MANIFEST = Path(__file__).resolve().parents[1] / "research/full-suite-inputs.json"
_RECORD_FIELDS = (
    "id", "model_id", "property_id", "status", "expression", "reuse_from",
    "syntactically_same_as_hypothesis",
)
_EXTRACTION_DIRECTORY = "implied-constraints"
_LIMIT_STATUSES = {"cpu-limit", "memory-limit", "wall-limit"}


def _checked_bytes(path: Path, expected: str) -> bytes:
    contents = path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != expected:
        raise ValueError(f"SHA-256 mismatch for {path}")
    return contents


def _local_path(root: Path, key: str) -> Path:
    relative = Path(key)
    path = (root / relative).resolve()
    if relative.is_absolute() or ".." in relative.parts or not path.is_relative_to(root):
        raise ValueError(f"Input path {key!r} escapes {root}")
    return path


def _check_inventory(label: str, expected: set[str], found: set[str]) -> None:
    missing, extra = sorted(expected - found), sorted(found - expected)
    if missing or extra:
        raise ValueError(f"{label} differs from manifest ({len(missing)} missing {missing[:3]}, "
                         f"{len(extra)} extra {extra[:3]})")


def _historical_records(manifest: dict, history_root: Path) -> tuple[dict, dict]:
    provenance = manifest["historical_extraction"]
    path = _local_path(history_root, provenance["report"])
    report = json.loads(_checked_bytes(path, provenance["sha256"]))
    configuration = report["configuration"]
    if (configuration["method"], configuration["budget_policy"], configuration["scopes"]) != (
        "implied", "unlimited", ["property"]
    ):
        raise ValueError("Historical report must contain unlimited property-implied extraction")

    source_root = PurePosixPath(provenance["benchmark_root_at_extraction"])
    completed = {PurePosixPath(model["path"]).relative_to(source_root).as_posix(): model
                 for model in report["models"]}
    limited = {PurePosixPath(error["model"]).relative_to(source_root).as_posix(): error["resource_limit"]
               for error in report["errors"]}
    models = manifest["models"]
    _check_inventory("Historical model inventory", set(models), completed.keys() | limited.keys())
    if completed.keys() & limited.keys():
        raise ValueError("Historical report lists a completed model among extraction failures")

    property_ids = {}
    for key, item in models.items():
        if item["extraction_status"] != limited.get(key, "completed"):
            raise ValueError(f"Historical extraction status mismatch for {key}")
        if key in completed:
            model = completed[key]
            if (model["id"], model["sha256"]) != (item["historical_id"], item["sha256"]):
                raise ValueError(f"Historical model ID or SHA-256 mismatch for {key}")
            if [scope["property_id"] for scope in model["scopes"]] != item["bad_ids"]:
                raise ValueError(f"Historical property scopes differ from manifest for {key}")
            property_ids[model["id"]] = set(item["bad_ids"])

    records = defaultdict(list)
    for record in report["records"]:
        if record["status"] == "accepted":
            model_id = record["model_id"]
            if record["property_id"] not in property_ids.get(model_id, ()):
                raise ValueError(f"Accepted record {record['id']} has no historical property scope")
            records[model_id].append({field: record[field] for field in _RECORD_FIELDS})
    return configuration, records


def checked_corpus(manifest: dict, benchmark_root: Path) -> dict[str, Path]:
    """Check the exact BTOR2 inventory, source hashes and ordered bad directives."""
    if manifest["schema_version"] != 1:
        raise ValueError("Unsupported full-suite manifest schema")
    models = manifest["models"]
    benchmark_root = benchmark_root.resolve()
    _check_inventory("On-disk corpus", set(models),
                     {path.relative_to(benchmark_root).as_posix()
                      for path in benchmark_root.rglob("*.btor2") if path.is_file()})

    paths = {}
    for key, item in models.items():
        path = _local_path(benchmark_root, key)
        contents = _checked_bytes(path, item["sha256"])
        bad_ids = [line.id for line in scan(contents.decode("utf-8")) if line.op == "bad"]
        if bad_ids != item["bad_ids"]:
            raise ValueError(f"BTOR2 bad directives differ from manifest for {key}")
        paths[key] = path
    return paths


def _timing_report(model_id: str, path: Path, item: dict, configuration: dict, records: list[dict]) -> dict:
    entry = {"id": model_id, "path": str(path), "sha256": item["sha256"],
             "scopes": [{"property_id": prop} for prop in item["bad_ids"]]}
    return {"schema_version": 1, "configuration": configuration, "models": [entry],
            "records": records, "errors": []}


def iter_models(manifest_path: Path = DEFAULT_MANIFEST, *, benchmark_root: Path,
                history_root: Path) -> Iterator[tuple[str, Path, dict, str]]:
    """Preflight all inputs, then yield (relative model key, absolute path, report, extraction status).

    The roots may be relocated. Historical absolute paths only identify records
    in the original report. Resource-limited models receive one verification
    scope per original bad directive and an empty list of validated constraints.
    """
    manifest = json.loads(manifest_path.read_bytes())
    paths = checked_corpus(manifest, benchmark_root)

    configuration, records = _historical_records(manifest, history_root.resolve())
    for key, item in manifest["models"].items():
        model_id = item["historical_id"]
        report = _timing_report(model_id, paths[key], item, configuration, records.get(model_id, []))
        yield key, paths[key], report, item["extraction_status"]


def _fresh_receipts(
    root: Path, benchmark_root: Path, paths: dict[str, Path],
) -> tuple[dict, dict, tuple[datetime, datetime]]:
    """Reconcile the evaluation's full input inventory with final worker receipts."""
    evaluation = json.loads(_local_path(root, "evaluation.json").read_bytes())
    execution = evaluation["runs"]["implied"]
    method = _local_path(root, _EXTRACTION_DIRECTORY)
    status = json.loads(_local_path(method, "run-status.json").read_bytes())
    config = evaluation["configuration"]
    backends = ["z3"] if config["skip_cvc5"] else ["z3", "cvc5"]
    settings = execution["effective_settings"]
    keys = sorted(paths, key=Path)
    sources = [str(benchmark_root / key) for key in keys]
    if (config["benchmarks"] != str(benchmark_root) or evaluation["benchmarks"] != len(keys)
            or evaluation["input_files"] != sources):
        raise ValueError("Fresh evaluation input inventory differs from manifest")
    if (execution["method"] != "implied" or execution["output_directory"] != _EXTRACTION_DIRECTORY
            or status["status"] not in {"completed", "failed"} or execution["status"] != status["status"]
            or settings["replay_backends"] != backends or set(execution["replay"]) != set(backends)):
        raise ValueError("Fresh evaluation and method status do not describe the same finished extraction")

    rows = status["models"]
    expected = [(f"m{index:04d}", source) for index, source in enumerate(sources)]
    if (status["total"] != len(keys) or status["completed"] != len(keys)
            or [(row["id"], row["path"]) for row in rows] != expected):
        raise ValueError("Fresh extraction receipt inventory differs from manifest")
    outcomes = Counter(row["status"] for row in rows)
    if outcomes.keys() - {"completed", "failed", *_LIMIT_STATUSES} or execution["outcomes"] != outcomes:
        raise ValueError("Fresh extraction receipt outcomes differ from the finished evaluation")
    for receipt in rows:
        source = receipt["path"]
        outcome = receipt["status"]
        if outcome in _LIMIT_STATUSES and receipt["resources"]["exceeded"] != outcome:
            raise ValueError(f"Fresh resource-limit receipt differs for {source}")
        if outcome == "completed":
            directory = method / "models" / receipt["id"]
            if (receipt["command"][3:7] != ["batch", source, "--out", str(directory)]
                    or receipt["returncode"] != 0 or receipt["resources"]["exceeded"] is not None
                    or set(receipt["replay"]) != set(backends)
                    or any(result["returncode"] != 0 for result in receipt["replay"].values())):
                raise ValueError(f"Invalid completed fresh extraction receipt for {source}")
    start = datetime.fromisoformat(status["started_utc"])
    end = start + timedelta(seconds=status["elapsed_seconds"])
    return dict(zip(keys, rows)), settings, (start, end)


def _check_replays(directory: Path, backends: list[str], checks: dict[str, tuple[str, str]]) -> None:
    for backend in backends:
        path = _local_path(directory, f"replay-{backend}.json")
        replay = json.loads(path.read_bytes())
        if (replay["backend"] != backend or replay["mismatched"] != 0 or replay["incomplete_run_errors"] != 0
                or replay["checked"] != len(checks) or len(replay["checks"]) != len(checks)):
            raise ValueError(f"Fresh replay totals or verdicts differ from expected checks in {path}")
        actual = {}
        for check in replay["checks"]:
            if check["matches"] is not True or check["status"] != check["expected"]:
                raise ValueError(f"Fresh replay failed for {check['id']} in {path}")
            actual[check["id"]] = (check["kind"], check["status"])
        if actual != checks:
            raise ValueError(f"Fresh replay checks differ from accepted obligations in {path}")


def _fresh_records(directory: Path, receipt: dict, item: dict, settings: dict,
                   run_window: tuple[datetime, datetime]) -> tuple[dict, list[dict]]:
    source = receipt["path"]
    report = json.loads(_local_path(directory, "results.json").read_bytes())
    start, end = run_window
    if not start <= datetime.fromisoformat(report["created_utc"]) <= end:
        raise ValueError(f"Fresh extraction report was produced outside the run for {source}")
    configuration = report["configuration"]
    if (report["schema_version"] != 1 or report["errors"] or configuration["method"] != "implied"
            or configuration["scopes"] != ["property"] or configuration["property_id"] is not None
            or any(key in configuration and configuration[key] != value for key, value in settings.items())):
        raise ValueError(f"Invalid fresh property-implied report configuration for {source}")
    (model,) = report["models"]
    # Each worker runs a one-model batch. Its internal ID differs from the
    # receipt's suite-wide ID, and the worker's source path identifies the model.
    model_id = "m0000"
    if (model["id"], model["path"], model["sha256"]) != (model_id, source, item["sha256"]):
        raise ValueError(f"Fresh report model ID, source path or SHA-256 differs for {source}")
    scopes = model["scopes"]
    if [scope["property_id"] for scope in scopes] != item["bad_ids"]:
        raise ValueError(f"Fresh report property scopes differ from manifest for {source}")

    checks = {}
    hypotheses = {}
    for scope in scopes:
        name = f"property:{scope['property_id']}"
        result = scope["hypothesis_result"]
        if scope["name"] != name or result not in {"sat", "unsat"}:
            raise ValueError(f"Invalid fresh report hypothesis for {name} in {source}")
        hypotheses[name] = result
        checks[f"{model_id}:{name}:hypothesis"] = ("hypothesis", result)
    accepted = []
    for index, record in enumerate(report["records"], 1):
        if record["status"] != "accepted":
            continue
        name = f"property:{record['property_id']}"
        origin = record["reuse_from"]
        if (record["id"] != f"{model_id}-{index:05d}" or record["model_id"] != model_id
                or record["model"] != source or record["scope"] != name
                or hypotheses.get(name) != "sat" or record["hypothesis_result"] != "sat"
                or record["solver_result"] != "unsat" or "obligations" in record
                or (origin is not None and (origin == name or origin not in hypotheses))):
            raise ValueError(f"Invalid fresh accepted record {record['id']} for {source}")
        checks[record["id"]] = ("implication", "unsat")
        accepted.append(record)

    for row in [*scopes, *accepted]:
        obligation = _local_path(directory, row["obligation"])
        if sha256_file(obligation) != row["sha256"]:
            raise ValueError(f"Fresh obligation SHA-256 mismatch for {obligation}")
    _check_replays(directory, settings["replay_backends"], checks)
    records = [{field: row[field] for field in _RECORD_FIELDS} for row in accepted]
    for record in records:
        record["model_id"] = receipt["id"]
        record["id"] = receipt["id"] + record["id"][len(model_id):]
    return configuration, records


def iter_fresh_models(manifest_path: Path = DEFAULT_MANIFEST, *, benchmark_root: Path,
                      extraction_root: Path,
                      evidence_errors: dict[str, str] | None = None) -> Iterator[tuple[str, Path, dict, str]]:
    """Read one worker report at a time from a finished evaluation of the pinned corpus.

    The roots must match the source and output paths recorded by the worker.
    Completed receipts require matching source identity, intact obligations and
    matching checks from every configured replay backend. Failed and limited
    workers keep every original property with zero constraints, even if a
    partial worker report exists. By default, invalid evidence for a completed
    worker raises. Passing an evidence_errors dictionary records the diagnostic
    by manifest key and yields that model as failed with the same fallback.
    Corpus and receipt provenance checks always raise on failure.
    """
    manifest = json.loads(manifest_path.read_bytes())
    benchmark_root = benchmark_root.resolve()
    extraction_root = extraction_root.resolve()
    paths = checked_corpus(manifest, benchmark_root)
    receipts, settings, run_window = _fresh_receipts(extraction_root, benchmark_root, paths)
    method = _local_path(extraction_root, _EXTRACTION_DIRECTORY)
    for key, item in manifest["models"].items():
        receipt = receipts[key]
        status = receipt["status"]
        configuration, records = {**settings, "method": "implied", "scopes": ["property"]}, []
        if status == "completed":
            try:
                directory = _local_path(method, f"models/{receipt['id']}")
                if directory != method / "models" / receipt["id"]:
                    raise ValueError(f"Fresh model output is redirected for {key}")
                configuration, records = _fresh_records(directory, receipt, item, settings, run_window)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                if evidence_errors is None:
                    raise
                evidence_errors[key] = f"{type(exc).__name__}: {exc}"
                status = "failed"
        yield key, paths[key], _timing_report(receipt["id"], paths[key], item, configuration, records), status
