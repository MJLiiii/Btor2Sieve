"""Write results as JSON, CSV, and one self-contained, escaped HTML page.

No server or external frontend dependencies are needed to view a report.
"""

from collections.abc import Iterable, Iterator
import csv
import json
from pathlib import Path

from .web.report import render_report


STATUSES = ("accepted", "rejected", "unknown", "vacuous")
SUMMARY_FIELDS = [
    "model", "scope", "property_id", "nodes", "array_sorts", "candidates", "accepted",
    "rejected", "unknown", "vacuous", "extraction_seconds", "validation_seconds",
    "hypothesis_result", "hypothesis_seconds",
]
CONSTRAINT_FIELDS = [
    "id", "model", "scope", "family", "origin", "status", "expression",
    "validation_seconds", "reuse_from", "obligation",
]
FAMILY_FIELDS = [
    "model", "scope", "family", "candidates", "accepted", "rejected", "unknown", "vacuous",
]


def _write_csv(path: Path, fields: list[str], rows: Iterable[dict]) -> None:
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def family_rows(summaries: list[dict]) -> Iterator[dict]:
    """One CSV row per (model, scope, family) with counts by status."""
    for summary in summaries:
        for family, counts in summary["families"].items():
            yield {
                "model": summary["model"], "scope": summary["scope"], "family": family,
                "candidates": sum(counts.values()),
                **{status: counts.get(status, 0) for status in STATUSES},
            }


def write_report(report: dict, output: Path) -> None:
    """Write the evidence and a self-contained HTML view to an existing run directory."""
    (output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    _write_csv(output / "summary.csv", SUMMARY_FIELDS, report["summaries"])
    _write_csv(output / "constraints.csv", CONSTRAINT_FIELDS, report["records"])
    _write_csv(output / "families.csv", FAMILY_FIELDS, family_rows(report["summaries"]))
    (output / "report.html").write_text(render_html(report))


def render_html(report: dict, *, parent_report: str | None = None,
                run_name: str | None = None) -> str:
    """Render evidence with optional navigation context, without changing its data."""
    return render_report(report, STATUSES, list(family_rows(report["summaries"])),
                         parent_report=parent_report, run_name=run_name)
