"""Presentation contracts for the offline constraint report."""

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from html.parser import HTMLParser
import json

import pytest

from btor2sieve.implied import GenerationOptions
from btor2sieve.pipeline import analyze
from btor2sieve.reporting import render_html


@dataclass
class Element:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    @property
    def text(self):
        return "".join(child.text if isinstance(child, Element) else child
                       for child in self.children)

    def find(self, tag=None, **attrs):
        result = []
        for child in self.children:
            if not isinstance(child, Element):
                continue
            if ((tag is None or child.tag == tag)
                    and all(child.attrs.get(key) == value for key, value in attrs.items())):
                result.append(child)
            result.extend(child.find(tag, **attrs))
        return result


class Document(HTMLParser):
    """Small DOM reader so assertions concern semantics rather than formatting."""

    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = Element("document")
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        element = Element(tag, dict(attrs))
        self.stack[-1].children.append(element)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input",
                       "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append(element)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def document(report):
    return Document(render_html(report)).root


def records(tree):
    return [element for element in tree.find("details")
            if "record" in element.attrs.get("class", "").split()]


def metrics(tree):
    result = {}
    for element in tree.find("div"):
        if "metric" in element.attrs.get("class", "").split():
            result[element.find("dt")[0].text.strip()] = element.find("dd")[0].text.strip()
    return result


@pytest.fixture
def implied_report(tmp_path):
    model = tmp_path / "counter.btor2"
    model.write_text("1 sort bitvec 1\n2 sort bitvec 4\n3 state 2 counter\n"
                     "4 constd 2 10\n5 ult 1 3 4\n6 bad 5\n")
    return analyze([model], tmp_path / "run",
                   GenerationOptions(max_candidates=8, matched_budgets=True))


def test_report_is_semantic_and_readable_before_javascript(implied_report):
    tree = document(implied_report)
    assert len(tree.find("main")) == 1
    assert len(tree.find("h1")) == 1
    assert "Property-implied constraints" in tree.text
    for table in tree.find("table"):
        assert table.find("caption")
        assert all(th.attrs.get("scope") in {"row", "col"} for th in table.find("th"))
    for wrapper in tree.find("div", role="region"):
        if wrapper.find("table"):
            assert wrapper.attrs.get("tabindex") == "0"
            assert wrapper.attrs.get("aria-labelledby") or wrapper.attrs.get("aria-label")
    filters = tree.find("form", id="filters")[0]
    assert "hidden" in filters.attrs
    for control_id in ("search", "status", "model", "scope", "family"):
        assert filters.find(id=control_id)
        assert filters.find("label", **{"for": control_id})
    assert tree.find(id="visible")[0].attrs.get("role") == "status"
    assert "hidden" in tree.find(id="no-matches")[0].attrs
    assert len(records(tree)) == len(implied_report["records"])
    assert all("hidden" not in record.attrs for record in records(tree))
    assert all(record.find("summary") for record in records(tree))
    assert all("src" not in script.attrs for script in tree.find("script"))
    assert not tree.find("link")


def test_metrics_exclude_reuse_but_evidence_remains_inspectable(implied_report):
    base_counts = Counter(record["status"] for record in implied_report["records"])
    reused = deepcopy(implied_report["records"][0])
    reused.update(id="reused-constraint", status="accepted", reuse_from="property:99",
                  obligation="obligations/reused-constraint.smt2")
    implied_report["records"].append(reused)

    tree = document(implied_report)

    counts = metrics(tree)
    for status in ("accepted", "rejected", "unknown", "vacuous"):
        assert int(counts[status.title()].replace(",", "")) == base_counts[status]
    assert len(records(tree)) == len(implied_report["records"])
    evidence = next(record for record in records(tree)
                    if record.find("a", href=reused["obligation"]))
    assert "property:99" in evidence.text
    assert evidence.find("a", href=reused["obligation"])
    assert "Cross-property revalidation" in tree.text


def test_report_escapes_evidence_and_filter_attributes(implied_report):
    record = implied_report["records"][0]
    attack = '<script>alert("report")</script><img src=x onerror="alert(1)">'
    record.update(expression=attack, reason=attack, origin=attack,
                  model='models/" onmouseover="alert(1)/same<&>.btor2',
                  scope='property:" onfocus="alert(1)', family='family<&>"',
                  obligation='obligations/" onclick="alert(1).smt2',
                  counterexample={attack: attack})
    tree = document(implied_report)

    assert not tree.find("img")
    assert all(not key.startswith("on") for element in tree.find() for key in element.attrs)
    assert all("alert(" not in element.text for element in tree.find("script"))
    evidence = next(item for item in records(tree) if attack in item.text)
    assert record["model"] in evidence.text
    assert record["scope"] in evidence.text
    assert record["family"] in evidence.text
    assert evidence.find("a", href=record["obligation"])
    assert any(attack == pre.text for pre in evidence.find("pre"))
    assert any(json.loads(pre.text) == record["counterexample"]
               for pre in evidence.find("pre") if pre.text.lstrip().startswith("{"))


def test_identical_basenames_have_distinct_visible_paths_and_filter_options(implied_report):
    first = implied_report["records"][0]
    first["model"] = "/suite/first/same.btor2"
    second = deepcopy(first)
    second.update(id="second-model", model="/suite/second/same.btor2")
    implied_report["records"] = [first, second]

    tree = document(implied_report)

    for item, record in zip(records(tree), implied_report["records"], strict=True):
        assert record["model"] in item.text
    options = tree.find("select", id="model")[0].find("option")
    selected = [option for option in options if option.attrs.get("value")]
    assert len(selected) == 2
    assert len({option.attrs["value"] for option in selected}) == 2
    assert all(any(record["model"] in option.text for option in selected)
               for record in implied_report["records"])


@pytest.mark.parametrize("has_error", [False, True])
def test_empty_and_errors_only_reports_have_zero_counts_and_clear_state(implied_report, has_error):
    implied_report.update(models=[], summaries=[], records=[], errors=[])
    if has_error:
        implied_report["errors"] = [{"model": "failed<&>.btor2", "error": "parse <failure>"}]

    tree = document(implied_report)

    assert records(tree) == []
    assert all(metrics(tree)[status.title()] == "0"
               for status in ("accepted", "rejected", "unknown", "vacuous"))
    assert any("no constraints" in element.text.lower() and "hidden" not in element.attrs
               for element in tree.find("p"))
    assert tree.find("a", href="results.json")
    if has_error:
        assert "failed<&>.btor2" in tree.text
        assert "parse <failure>" in tree.text


def test_induction_shows_model_coverage_and_both_obligations(tmp_path):
    model = tmp_path / "toggle.btor2"
    model.write_text("1 sort bitvec 1\n2 sort bitvec 8\n3 zero 2\n4 one 2\n"
                     "5 state 2 x\n6 init 2 5 3\n7 sub 2 4 5\n8 next 2 5 7\n"
                     "9 constd 2 7\n10 state 2 y\n11 init 2 10 9\n12 next 2 10 10\n"
                     "13 ugt 1 5 4\n14 bad 13\n")
    report = analyze([model], tmp_path / "run", GenerationOptions(), method="induction")
    assert report["records"] and not report["errors"]

    tree = document(report)

    assert "Model-derived invariants" in tree.text
    assert "Model-derived candidate search" in tree.text
    assert "Constraint families" in tree.text
    assert "Non-vacuity" in tree.text
    assert "Property word-level search" not in tree.text
    assert "Cross-property revalidation" not in tree.text
    assert "Discovery queries" not in tree.text
    assert "finite template" in tree.text.lower()
    assert len(records(tree)) == len(report["records"])
    for item, record in zip(records(tree), report["records"], strict=True):
        for obligation in record["obligations"]:
            link = item.find("a", href=obligation["obligation"])[0]
            assert obligation["kind"] in link.text.lower()
            assert obligation["solver_result"] in item.text
        if record["failed_query"]:
            assert record["failed_query"] in item.text.lower()
            assert "counterexample" in item.text.lower()
    assert any(record["failed_query"] for record in report["records"])
    assert all(family in tree.text for family in report["summaries"][0]["families"])


@pytest.mark.parametrize("validation_complete, expected", [
    (True, "budgeted search completed"), (False, "budgeted search partial"),
])
def test_budgeted_coverage_includes_validation_and_preserves_report(
        implied_report, validation_complete, expected):
    search = implied_report["summaries"][0]["search"]
    search.update(coverage="budgeted", complete=True,
                  validation_complete=validation_complete, budget_exhausted=["max-terms"],
                  reason="bounded <search>")
    before = deepcopy(implied_report)

    tree = document(implied_report)

    assert expected in tree.text.lower()
    assert "max-terms" in tree.text
    assert "bounded <search>" in tree.text
    assert implied_report == before


def navigation_report():
    """A saved report shape: navigation tests need no extraction or solver."""
    return {
        "configuration": {"method": "implied"}, "records": [], "summaries": [],
        "models": [{"id": "m0000", "path": "benchmarks/counter.btor2", "warnings": []}],
        "errors": [], "scope_definitions": {}, "trust_boundary": "Saved evidence",
        "tool": {"version": "test", "z3": "test"}, "created_utc": "2026-11-11T00:00:00Z",
        "duration_seconds": 0,
    }


def test_navigation_context_is_optional_and_does_not_change_report_data():
    report = navigation_report()
    before = deepcopy(report)

    standalone = Document(render_html(report)).root
    assert not any(link.attrs.get("href", "").startswith("../") for link in standalone.find("a"))

    parent = "../../report.html#model-m0007"
    tree = Document(render_html(report, parent_report=parent, run_name="full-2026-11-11")).root
    breadcrumbs = tree.find("nav", **{"aria-label": "Breadcrumbs"})[0]
    assert breadcrumbs.find("ol")
    assert breadcrumbs.find("a", href=parent)
    assert breadcrumbs.find("a", **{"aria-current": "page"})
    assert "full-2026-11-11" in breadcrumbs.text
    assert report == before


def test_navigation_context_escapes_run_name_and_parent_attribute():
    name = '<img src=x onerror="alert(1)">'
    parent = '../../report.html?run="<&>#model-m0007'
    tree = Document(render_html(navigation_report(), parent_report=parent, run_name=name)).root

    breadcrumbs = tree.find("nav", **{"aria-label": "Breadcrumbs"})[0]
    assert name in breadcrumbs.text
    assert breadcrumbs.find("a", href=parent)
    assert not tree.find("img")
    assert all(not key.startswith("on") for element in tree.find() for key in element.attrs)
