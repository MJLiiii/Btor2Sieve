"""Small HTML composition helpers shared by the two offline report views.

Data is escaped at the leaf helpers. ``row``, ``table`` and ``page`` compose
already-rendered HTML; they must never receive unescaped report text as HTML.
"""

from collections.abc import Iterable
from functools import lru_cache
import base64
import html
from importlib.resources import files
from pathlib import Path


def escape(value: object) -> str:
    return html.escape(str(value), quote=True)


def badge(status: str) -> str:
    return f'<span class="badge {escape(status)}">{escape(status)}</span>'


def model_label(path: str, href: str | None = None) -> str:
    name = escape(Path(path).name)
    if href is not None:
        # Include the path in the accessible link name to disambiguate basenames.
        name = f'<a href="{escape(href)}" aria-label="{escape(path)}">{name}</a>'
    return (f'<span class="model-name">{name}</span>'
            f'<span class="model-path">{escape(path)}</span>')


def row(cells: Iterable[str], attrs: dict[str, str] | None = None) -> str:
    """Compose trusted cell HTML; the first cell is the row header."""
    attributes = "".join(f' {key}="{escape(value)}"' for key, value in (attrs or {}).items())
    rendered = [f'<th scope="row">{cell}</th>' if index == 0 else f'<td>{cell}</td>'
                for index, cell in enumerate(cells)]
    return f'<tr{attributes}>' + "".join(rendered) + "</tr>"


def table(table_id: str, caption: str, headers: Iterable[str], rows: Iterable[str]) -> str:
    columns = "".join(f'<th scope="col">{escape(label)}</th>' for label in headers)
    return (f'<div class="tablewrap" tabindex="0" role="region" '
            f'aria-labelledby="{escape(table_id)}-caption">'
            f'<table id="{escape(table_id)}"><caption id="{escape(table_id)}-caption">'
            f'{escape(caption)}</caption><thead><tr>{columns}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div>')


def cards(items: Iterable[tuple[str, object]]) -> str:
    return '<dl class="metrics">' + "".join(
        f'<div class="metric"><dt>{escape(label)}</dt>'
        f'<dd>{escape(format(value, ",") if isinstance(value, int) else value)}</dd></div>'
        for label, value in items) + "</dl>"


def filter_controls(filters: list[tuple[str, str, list[str]]], noun: str,
                    placeholder: str, total: int, items: str) -> str:
    selects = []
    for key, label, values in filters:
        options = "".join(f'<option value="{escape(value)}">{escape(value)}</option>'
                          for value in values)
        selects.append(f'<div class="field"><label for="{escape(key)}">{escape(label)}</label>'
                       f'<select id="{escape(key)}" data-filter="{escape(key)}">'
                       f'<option value="">All</option>{options}</select></div>')
    return (f'<form id="filters" class="filters" hidden data-items="{escape(items)}" '
            f'data-noun="{escape(noun)}" aria-label="Filter {escape(noun)}">'
            '<div class="field search-field"><label for="search">Search</label>'
            f'<input id="search" type="search" placeholder="{escape(placeholder)}"></div>'
            + "".join(selects) + '<button type="reset">Reset filters</button></form>'
            f'<p id="visible" class="muted" role="status" aria-live="polite" aria-atomic="true">'
            f'{total:,} of {total:,} {escape(noun)} shown</p>'
            f'<p id="no-matches" class="empty" hidden>No {escape(noun)} match these filters. '
            'Change the search or reset the filters to see all results.</p>'
            '<noscript><p class="muted">All results are shown. Enable JavaScript to filter them.</p></noscript>')


@lru_cache(maxsize=2)
def _asset(name: str) -> str:
    return files(__package__).joinpath(name).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _font_style() -> str:
    """Embed licensed font subsets so a copied HTML file needs no requests."""
    root = files(__package__).joinpath("fonts")
    styles = ["/* " + root.joinpath(name).read_text(encoding="utf-8") + " */"
              for name in ("LICENSE-Familjen.txt", "LICENSE-IBM-Plex-Mono.txt")]
    for family, weight, name in (
        ("Familjen Grotesk", "400 700", "familjen-grotesk-latin.woff2"),
        ("IBM Plex Mono", "400", "ibm-plex-mono-400-latin.woff2"),
        ("IBM Plex Mono", "500", "ibm-plex-mono-500-latin.woff2"),
    ):
        encoded = base64.b64encode(root.joinpath(name).read_bytes()).decode("ascii")
        styles.append(f'@font-face{{font-family:"{family}";font-style:normal;'
                      f'font-weight:{weight};font-display:swap;'
                      f'src:url(data:font/woff2;base64,{encoded}) format("woff2");}}')
    return "\n".join(styles)


def page(title: str, subtitle: str, metadata: str, navigation: list[tuple[str, str]],
         content: str, *, execution_status: bool = False,
         parent_report: str | None = None, run_name: str | None = None) -> str:
    links = "".join(f'<a href="#{escape(target)}">{escape(label)}</a>'
                    for target, label in navigation)
    downloads = [("results.json", "Full JSON evidence"), ("summary.csv", "Summary CSV"),
                 ("families.csv", "Family CSV"), ("constraints.csv", "Constraint CSV")]
    if execution_status:
        downloads.append(("run-status.json", "Execution status"))
    exports = "".join(f'<a href="{path}">{label}</a>' for path, label in downloads)
    parent_label = "Benchmark results" + (f" · {run_name}" if run_name else "")
    ancestors = (f'<li><a href="{escape(parent_report)}">{escape(parent_label)}</a></li>'
                 if parent_report else "")
    current = title if parent_report else run_name or "Saved analysis"
    breadcrumbs = ('<nav class="breadcrumb" aria-label="Breadcrumbs"><ol>' + ancestors
                   + f'<li><a href="#page-title" aria-current="page">{escape(current)}</a></li>'
                   + '</ol></nav>')
    action = ("models", "Inspect models") if execution_status else ("constraints", "Inspect constraints")
    home = parent_report or "#page-title"
    return f'''<!doctype html>
<html lang="en" data-type="software" data-radius="sharp"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="page-type" content="software"><meta name="site-kind" content="software">
<meta name="description" content="{escape(subtitle)}">
<title>{escape(title)} · Btor2Sieve</title>
<style>{_font_style()}\n{_asset('report.css')}</style></head><body>
<!-- Software results application. Deal: forest-pale-lime / familjen / sharp.
Compact evidence tables follow the user's application brief; no marketing hero or decorative scenes. -->
<a class="skip-link" href="#main-content">Skip to results</a>
<header class="app-header"><div class="app-header-inner">
<a class="brand" href="{escape(home)}">Btor2Sieve</a>
<span class="app-context">{escape(run_name or 'Analysis results')}</span>
<a class="button quiet" href="#downloads">Export results</a></div></header>
<main id="main-content" tabindex="-1"><header class="page-heading">{breadcrumbs}
<div class="heading-row"><h1 id="page-title">{escape(title)}</h1>
<div class="page-actions"><a class="button" href="#{action[0]}">{action[1]}</a></div></div>
<p class="page-subtitle">{escape(subtitle)}</p><p class="run-meta">{escape(metadata)}</p></header>
<nav class="section-nav" aria-label="Report sections">{links}<a href="#downloads">Downloads</a></nav>
{content}</main>
<footer id="downloads"><h2>Download evidence</h2><div class="downloads">{exports}</div>
<p>Saved analysis · All evidence links work offline.</p>
<p class="font-credit">Familjen Grotesk and IBM Plex Mono · SIL Open Font License, included in this file.</p></footer>
<script>{_asset('report.js')}</script></body></html>'''
