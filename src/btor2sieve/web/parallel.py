"""Render a small benchmark index from summaries and execution receipts.

The combined constraint records are intentionally never needed here: a run can
contain much more evidence than should be held in memory to render its index.
"""

from collections import Counter
from collections.abc import Iterable

from .common import badge, cards, escape, filter_controls, model_label, page, row, table


def _number(value: int | float | None, digits: int | None = None) -> str:
    if value is None:
        return "—"
    return f"{value:,.{digits}f}" if digits is not None else f"{value:,}"


def _totals(rows: Iterable[dict]) -> dict[str, dict[str, int]]:
    totals: dict[str, dict[str, int]] = {}
    for summary in rows:
        values = totals.setdefault(summary["model"], {})
        for name in ("candidates", "accepted"):
            if summary.get(name) is not None:
                values[name] = values.get(name, 0) + summary[name]
    return totals


def _replay(receipt: dict, backends: list[str]) -> str:
    results = receipt.get("replay", {})
    if not backends:
        return "Not run"
    labels = []
    for backend in backends:
        code = results.get(backend, {}).get("returncode")
        verdict = "Not run" if code is None else "Passed" if code == 0 else "Failed"
        labels.append(f"{escape(backend)}: {verdict}")
    return "<br>".join(labels)


def render_parallel_index(run: dict, rows: list[dict], receipts: list[dict],
                          limits: dict, report_links: dict[str, str], *,
                          run_name: str | None = None) -> str:
    """Render a run without mutating its data or opening evidence files.

    ``report_links`` contains only child reports that the caller found on disk.
    Receipts may carry presentation-only replay return codes validated by the
    aggregate reader, rather than just the worker process's exit status.
    """
    totals = _totals(rows)
    outcomes = Counter(receipt["status"] for receipt in receipts)
    backends = sorted(set(run.get("replay", {})).union(
        backend for receipt in receipts for backend in receipt.get("replay", {})))
    model_rows = []
    for receipt in receipts:
        values = totals.get(receipt["path"], {})
        resources = receipt.get("resources") or {}
        peak = resources.get("peak_memory_bytes")
        outcome = badge(receipt["status"])
        for item in receipt.get("incomplete_scopes", []):
            outcome += f'<br>{escape(item["scope"])}: {escape(item["reason"])}'
        model_rows.append(row([
            model_label(receipt["path"], report_links.get(receipt["id"])),
            outcome,
            _number(values.get("candidates")),
            _number(values.get("accepted")),
            _number(resources.get("wall_seconds"), 3),
            _number(resources.get("cpu_seconds"), 3),
            _number(None if peak is None else peak / (1 << 20), 1),
            _replay(receipt, backends),
        ], {"class": "model-result", "data-outcome": receipt["status"],
            "id": f'model-{receipt["id"]}'}))

    wall = run.get("parallel_wall_seconds", run.get("duration_seconds"))
    overview = cards([
        ("Requested models", len(receipts)),
        ("Models with results", run.get("models", 0)),
        ("Original candidates", run.get("candidates", 0)),
        ("Parallel wall time (s)", _number(wall, 2)),
    ])
    outcome_labels = " · ".join(
        f"{badge(status)} {count:,}" for status, count in sorted(outcomes.items()))
    if not outcome_labels:
        outcome_labels = "No model outcomes recorded."
    counts = run.get("counts", {})
    constraint_counts = " · ".join(
        f"{escape(status.title())}: {counts.get(status, 0):,}"
        for status in ("accepted", "rejected", "unknown", "vacuous"))
    reuse = run.get("reuse", {})
    reuse_counts = " · ".join(
        f"{escape(status.title())}: {count:,}" for status, count in sorted(reuse.items()))
    reuse_text = reuse_counts or "Not requested / no eligible source constraints"
    errors = "".join(
        f'<p class="warning">{escape(error["model"])}: {escape(error["error"])}</p>'
        for error in run.get("errors", []))
    controls = filter_controls(
        [("outcome", "Outcome", sorted(outcomes))], "models", "Search model paths or outcomes…",
        len(receipts), ".model-result")
    model_table = table("models-table", "Per-model execution and extraction results", [
        "Model", "Outcome", "Candidates", "Accepted", "Extract wall (s)",
        "Extract CPU (s)", "Peak memory (MiB)", "Replay",
    ], model_rows) if receipts else '<p class="empty">No models were recorded in this run.</p>'
    content = f'''<section id="overview">
<h2>Run summary</h2>{overview}
<div class="overview-line"><p>Execution status: {badge(run.get('status', 'unknown'))}</p>
<p><strong>Execution outcomes:</strong> {outcome_labels}</p></div>
{errors}</section>
<section id="models"><div class="section-heading"><h2>Model results</h2>
<p class="section-note">Select a model to inspect its constraints and evidence.</p></div>
{controls}{model_table}</section>
<section id="execution"><h2>Execution details</h2>
<details class="context-note"><summary>Resource limits and constraint totals</summary>
<p>{escape(run.get('jobs', '—'))} parallel worker(s). Limits per benchmark:
{escape(limits.get('memory_limit_mib', '—'))} MiB memory ·
{escape(limits.get('cpu_limit_s', '—'))} s CPU ·
{escape(limits.get('wall_limit_s', '—'))} s wall.</p>
<p><strong>Constraint verdicts:</strong> {constraint_counts}</p>
<p><strong>Cross-property revalidation:</strong> {reuse_text}</p>
<p>Constraint counts exclude cross-property reuse checks. Execution outcomes describe the benchmark
process; they are separate from accepted, rejected, unknown, and vacuous constraints.</p>
<p>Failed and resource-limited models remain listed. A dash means no measurement or result is available.</p>
<p>Accepted means a non-vacuous property implication, not proof that the hardware property is safe.
Syntactic facts and direct property atoms may be included; these counts do not measure novelty.</p>
<p>Replay checks the saved SMT evidence. A passed replay does not establish full search coverage.</p>
</details></section>'''
    return page(
        "Benchmark results", f"{len(receipts):,} models in this run · Property-implied constraints",
        f"{run.get('jobs', '—')} workers · {_number(wall, 2)}s parallel wall time",
        [("overview", "Overview"), ("models", "Models"), ("execution", "Execution")],
        content, execution_status=True, run_name=run_name,
    )
