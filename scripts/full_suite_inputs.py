"""Verify the frozen full-suite corpus and prepare compact Pono timing inputs."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
import hashlib
import json
from pathlib import Path, PurePosixPath

from btor2sieve.pono import scan


DEFAULT_MANIFEST = Path(__file__).resolve().parents[1] / "research/full-suite-inputs.json"
_RECORD_FIELDS = (
    "id", "model_id", "property_id", "status", "expression", "reuse_from",
    "syntactically_same_as_hypothesis",
)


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


def iter_models(manifest_path: Path = DEFAULT_MANIFEST, *, benchmark_root: Path,
                history_root: Path) -> Iterator[tuple[str, Path, dict, str]]:
    """Preflight all inputs, then yield (relative model key, absolute path, report, extraction status).

    The roots may be relocated. Historical absolute paths only identify records
    in the original report. Resource-limited models receive one verification
    scope per original bad directive and an empty list of validated constraints.
    """
    manifest = json.loads(manifest_path.read_bytes())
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

    configuration, records = _historical_records(manifest, history_root.resolve())
    for key, item in models.items():
        model_id = item["historical_id"]
        entry = {"id": model_id, "path": str(paths[key]), "sha256": item["sha256"],
                 "scopes": [{"property_id": prop} for prop in item["bad_ids"]]}
        report = {"schema_version": 1, "configuration": configuration, "models": [entry],
                  "records": records.get(model_id, []), "errors": []}
        yield key, paths[key], report, item["extraction_status"]
