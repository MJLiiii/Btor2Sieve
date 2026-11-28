"""Render constraint evidence without depending on the analysis/solver modules."""

from collections import Counter
import json
from pathlib import Path

from .common import badge, cards, escape, filter_controls, model_label, page, row, table


def _record(record: dict, *, show_model: bool = True) -> str:
    attributes = "".join(f' data-{key}="{escape(record[key])}"'
                         for key in ("status", "model", "scope", "family"))
    reuse = (f'<p class="muted">Revalidated from {escape(record["reuse_from"])}</p>'
             if record["reuse_from"] else "")
    if "obligations" in record:
        links = []
        for obligation in record["obligations"]:
            failed = obligation["kind"] == record.get("failed_query")
            label = obligation["kind"].capitalize()
            links.append(f'<span><a href="{escape(obligation["obligation"])}" '
                         f'aria-label="{escape(label)} for {escape(record["id"])}">'
                         f'{escape(label)}</a> '
                         f'({escape(obligation["solver_result"])}'
                         f'{", counterexample" if failed else ""})</span>')
        evidence = "".join(links)
    else:
        evidence = (f'<a href="{escape(record["obligation"])}" '
                    f'aria-label="SMT obligation for {escape(record["id"])}">SMT obligation</a>')
    reason = f'<p><strong>Reason:</strong> {escape(record["reason"])}</p>' if record["reason"] else ""
    witness = (f'<p><strong>Counterexample</strong></p>'
               f'<pre>{escape(json.dumps(record["counterexample"], indent=2))}</pre>'
               if record["counterexample"] else "")
    reused = ' · reuse check' if record['reuse_from'] else ''
    model = (f'<span class="record-model">{escape(Path(record["model"]).name)}</span>'
             if show_model else "")
    return f'''<details class="record"{attributes}>
<summary>{badge(record['status'])}<span class="record-title">{escape(record['id'])}</span>
<span class="record-meta">{escape(record['scope'])} · {escape(record['family'])}{reused}</span>{model}</summary>
<div class="record-body"><p class="model-path">{escape(record['model'])}</p>
<pre>{escape(record['expression'])}</pre>
<p class="metadata">Origin: {escape(record['origin'])} · BTOR2 nodes: {escape(record['source_nodes'])}
 · {record['validation_seconds']:.5f}s</p><p class="evidence-links">{evidence}</p>
{reuse}{reason}{witness}</div></details>'''


def _summaries(summaries: list[dict], statuses: tuple[str, ...], induction: bool) -> str:
    if not summaries:
        return '<p class="empty">No model results were produced. Check the run warnings and errors.</p>'
    rows = []
    for summary in summaries:
        cells = [model_label(summary["model"]), escape(summary["scope"]),
                 "BV + arrays" if summary["array_sorts"] else "BV",
                 escape(summary["candidates"]), *(escape(summary[status]) for status in statuses),
                 f'{summary["extraction_seconds"]:.4f}', f'{summary["validation_seconds"]:.4f}',
                 escape(summary["hypothesis_result"])]
        rows.append(row(cells))
    return table("model-results", "Results by model and scope",
                 ["Model", "Scope", "Theory", "Candidates", *(s.title() for s in statuses),
                  "Extract (s)", "Validate (s)", "Non-vacuity" if induction else "Hypothesis"], rows)


def _search(summaries: list[dict], induction: bool) -> str:
    kind = "model-induction" if induction else "property-word-level"
    native = [summary for summary in summaries if summary.get("search", {}).get("kind") == kind]
    if not native:
        return '<p class="empty">No search coverage was recorded.</p>'
    rows = []
    for summary in native:
        search = summary["search"]
        complete = search["complete"] and search["validation_complete"]
        if search.get("coverage") == "budgeted":
            coverage = f"budgeted search {'completed' if complete else 'partial'}"
        else:
            coverage = f"{'complete' if complete else 'partial'} finite template coverage"
        cells = [model_label(summary["model"]), escape(summary["scope"]),
                 *(escape(search[key]) for key in ("term_count", "predicate_count", "total_candidates"))]
        if not induction:
            cells.extend(escape(search[key]) for key in ("discovery_queries", "discovery_unknown"))
        cells.extend([escape(coverage), "yes" if search["validation_complete"] else "no",
                      escape(search.get("reason") or "—"),
                      escape(", ".join(search.get("budget_exhausted", [])) or "—")])
        rows.append(row(cells))
    description = (
        "Candidates come from current-state terms in the initial and transition formulas. "
        "Each is independently checked for initiation and consecution under the model's environment constraints."
        if induction else
        "Candidates are checked under P = not bad, without environment or reachability assumptions. "
        "The search uses native terms in the selected property's dependency cone.")
    headers = ["Model", "Scope", "Native terms", "Predicates", "Proposals"]
    if not induction:
        headers.extend(["Discovery queries", "Discovery unknown"])
    headers.extend(["Coverage", "Validation complete", "Reason", "Budget exhaustion"])
    title = "Model-derived candidate search" if induction else "Property word-level search"
    return (f'<h3>{title}</h3><p>{escape(description)}</p>'
            '<p class="muted">Coverage describes the implemented finite template procedure, '
            'not all possible consequences or invariants. Rejected proposals are resolved checks; '
            'unknown results leave coverage partial. “Budgeted search completed” means execution '
            'finished within the configured limits, not full term coverage. Budget exhaustion '
            'is separate from UNKNOWN.</p>' + table("search-coverage", title, headers, rows))


def _families(families: list[dict], statuses: tuple[str, ...]) -> str:
    if not families:
        return '<p class="empty">No constraint family counts were recorded.</p>'
    rows = [row([model_label(item["model"]), escape(item["scope"]), escape(item["family"]),
                 escape(item["candidates"]), *(escape(item[status]) for status in statuses)])
            for item in families]
    return table("constraint-families", "Independently validated proposals by family",
                 ["Model", "Scope", "Family", "Candidates", *(s.title() for s in statuses)], rows)


def render_report(report: dict, statuses: tuple[str, ...], families: list[dict], *,
                  parent_report: str | None = None, run_name: str | None = None) -> str:
    induction = report["configuration"].get("method", "implied") == "induction"
    method = "Model-derived invariants" if induction else "Property-implied constraints"
    title = (Path(report["models"][0]["path"]).name if len(report["models"]) == 1
             else "Constraint results")
    records = report["records"]
    counts = Counter(record["status"] for record in records if not record["reuse_from"])
    warnings = [f'{model["path"]}: {warning}' for model in report["models"] for warning in model["warnings"]]
    error_html = "".join(f'<p class="warning">{escape(error["model"])}: {escape(error["error"])}</p>'
                         for error in report["errors"])
    warning_html = ("<details class=\"context-note\"><summary>Analysis notes "
                    f'({len(warnings)})</summary>'
                    + "".join(f'<p>{escape(warning)}</p>' for warning in warnings)
                    + "</details>") if warnings else ""
    meaning = (
        "Accepted means both induction checks passed with non-vacuity established. The constraint "
        "holds in reachable states under the model's environment constraints. This does not itself "
        "prove the hardware property safe."
        if induction else
        "Accepted means a non-vacuous implication, not proof that the hardware property is safe. "
        "Counts exclude cross-property reuse checks. Syntactic facts and direct property atoms "
        "may be included; these counts do not measure novelty.")
    workflow = report["configuration"].get("implied_workflow")
    workflow_html = f'<p class="muted">Workflow: {escape(workflow)}</p>' if workflow else ""
    overview = ('<section id="overview"><h2>Constraint verdicts</h2>'
                + cards((status.title(), f'{counts[status]:,}') for status in statuses)
                + '<p class="section-note">Original candidates only; reuse checks are listed separately. '
                'An accepted constraint does not prove the hardware property safe.</p>'
                + error_html + '</section>')
    summary_html = ('<section id="results"><h2>Scope results</h2>'
                    + _summaries(report["summaries"], statuses, induction) + '</section>')
    coverage = ('<section id="coverage"><h2>Search coverage and families</h2>'
                '<details class="context-note"><summary>Inspect coverage and family counts</summary>'
                + _search(report["summaries"], induction)
                + '<h3>Constraint families</h3>' + _families(families, statuses) + '</details></section>')
    filters = [("status", "Status", list(statuses))]
    filters.extend((key, key.title(), sorted({record[key] for record in records}))
                   for key in ("model", "scope", "family"))
    inspection = ('<section id="constraints"><h2>Inspect the constraints</h2>'
                  + filter_controls(filters, "constraints", "Model, expression, family, or evidence…",
                                    len(records), ".record"))
    if records:
        show_model = len({record["model"] for record in records}) > 1
        inspection += '<div class="record-list">' + "".join(
            _record(record, show_model=show_model) for record in records) + '</div>'
    else:
        inspection += '<p class="empty">No constraints were produced in this run.</p>'
    inspection += "</section>"
    scope_key = "model" if induction else "property"
    scope_text = report["scope_definitions"].get(scope_key, "")
    interpretation = ('<section id="interpretation"><h2>What each result establishes</h2>'
                      '<details class="context-note"><summary>Validation method and limitations</summary>'
                      f'<p>{escape(scope_text)}</p><p>{escape(meaning)}</p>'
                      '<p>Vacuous results have an inconsistent hypothesis and are excluded from accepted '
                      'counts. Unknown results establish no accepted constraint.</p>')
    if not induction:
        reused = Counter(record["status"] for record in records if record["reuse_from"])
        reuse_text = ", ".join(f'{reused[status]:,} {status}' for status in statuses) if reused else (
            "not requested / no eligible source constraints")
        interpretation += (f'<p>Cross-property revalidation: {escape(reuse_text)}. '
                           "Each target uses its own safety predicate. This tool does not add "
                           "property-derived constraints to a model's assumptions.</p>")
    interpretation += (f'{workflow_html}<p class="muted">{escape(report["trust_boundary"])}. '
                       f'Artifact hashes detect changed obligations.</p></details>{warning_html}</section>')
    metadata = (f'Generated {report["created_utc"]} · Btor2Sieve {report["tool"]["version"]} '
                f'· Z3 {report["tool"]["z3"]} · {report["duration_seconds"]:.2f}s')
    return page(title, f'{method} · {len(report["summaries"]):,} scope(s) · {len(records):,} checks', metadata,
                [("overview", "Overview"), ("results", "Scopes"), ("constraints", "Constraints"),
                 ("coverage", "Coverage"), ("interpretation", "Method")],
                overview + summary_html + inspection + coverage + interpretation,
                parent_report=parent_report, run_name=run_name)
