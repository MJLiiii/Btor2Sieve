"""Stage the three arms and select only evidence that replays in both solvers."""

from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.invariant_staging import replayed_implied, replayed_invariants, stage  # noqa: E402

MODEL = Path(__file__).parent / "data/mod3_counter.btor2"


def receipts(statuses):
    """``statuses`` maps check id -> (status, matches) for both backends."""
    checks = [{"id": key, "status": status, "matches": matches} for key, (status, matches) in statuses.items()]
    return {"z3": {"checks": checks}, "cvc5": {"checks": checks}}


def induction_report(*records):
    return {"models": [{"id": "m0", "scopes": [{"name": "model:init"}, {"name": "model:step"}]}],
            "records": [{"id": rid, "status": status, "expression": expr,
                         "obligations": [{"kind": "initiation"}, {"kind": "consecution"}]}
                        for rid, status, expr in records]}


def test_only_invariants_with_both_obligations_and_hypotheses_replayed_are_kept():
    report = induction_report(("m0-1", "accepted", "a"), ("m0-2", "accepted", "b"), ("m0-3", "rejected", "c"))
    ok = {"m0:model:init:hypothesis": ("sat", True), "m0:model:step:hypothesis": ("sat", True),
          "m0-1:initiation": ("unsat", True), "m0-1:consecution": ("unsat", True),
          "m0-2:initiation": ("unsat", True), "m0-2:consecution": ("unknown", False)}
    kept, stats = replayed_invariants(report, receipts(ok))
    assert [r["id"] for r in kept] == ["m0-1"] and stats == {"accepted": 2, "replayed": 1, "vacuous": False}
    vacuous = dict(ok, **{"m0:model:step:hypothesis": ("unsat", True)})
    kept, stats = replayed_invariants(report, receipts(vacuous))
    assert kept == [] and stats["vacuous"] is True


def test_one_backend_failing_drops_the_invariant():
    report = induction_report(("m0-1", "accepted", "a"))
    ok = {"m0:model:init:hypothesis": ("sat", True), "m0:model:step:hypothesis": ("sat", True),
          "m0-1:initiation": ("unsat", True), "m0-1:consecution": ("unsat", True)}
    both = receipts(ok)
    both["cvc5"]["checks"] = [c for c in both["cvc5"]["checks"] if c["id"] != "m0-1:consecution"]
    assert replayed_invariants(report, both)[0] == []


def test_implied_facts_need_their_hypothesis_and_skip_restated_properties():
    report = {"models": [{"id": "m0", "scopes": [{"name": "property:14", "property_id": 14}]}],
              "records": [{"id": "f1", "status": "accepted", "property_id": 14, "expression": "x"},
                          {"id": "f2", "status": "accepted", "property_id": 14, "expression": "y",
                           "syntactically_same_as_hypothesis": True}]}
    ok = {"m0:property:14:hypothesis": ("sat", True), "f1": ("unsat", True), "f2": ("unsat", True)}
    kept, stats = replayed_implied(report, receipts(ok), 14)
    assert [r["id"] for r in kept] == ["f1"] and stats == {"accepted": 2, "replayed": 2, "eligible": 1}


def test_stage_writes_unguarded_invariants_and_guarded_facts():
    staged = stage(MODEL, 14, ["(bvule s_4 #b010)"], ["(distinct s_4 #b110)", "(= s_99 #b0)"])
    assert staged["counts"] == {"invariants_injected": 1, "invariants_unsupported": 0,
                                "implied_injected": 1, "implied_unsupported": 1}
    assert staged["texts"]["baseline"] == MODEL.read_text()
    induction, both = staged["texts"]["induction"], staged["texts"]["both"]
    assert induction.count(" constraint ") == 1 and " or " not in induction
    assert both.count(" constraint ") == 2
    assert re.search(r"^\d+ or \d+ 13 \d+$", both, re.M)  # (bad or C) uses the bad term 13.
    assert induction.splitlines()[-1].split()[1:] == ["bad", "13"]


def test_arms_without_injections_are_byte_identical():
    staged = stage(MODEL, 14, [], [])
    assert len(set(staged["sha256"].values())) == 1


@pytest.mark.skipif(shutil.which("pono") is None, reason="needs Pono")
@pytest.mark.parametrize("engine", ["ind", "ic3ia"])
def test_pono_proves_every_arm_and_the_invariant_strengthens_induction(tmp_path, engine):
    staged = stage(MODEL, 14, ["(bvule s_4 #b010)"], ["(distinct s_4 #b110)"])
    for arm, text in staged["texts"].items():
        path = tmp_path / f"{arm}.btor2"
        path.write_text(text)
        out = subprocess.run(["pono", "-e", engine, "-k", "20", str(path)], capture_output=True, text=True,
                             timeout=60).stdout.split()
        assert out[0] == "unsat", (arm, out)
    if engine == "ind":
        path = tmp_path / "induction.btor2"
        shallow = subprocess.run(["pono", "-e", "ind", "-k", "1", str(path)], capture_output=True, text=True,
                                 timeout=60).stdout.split()
        assert shallow[0] == "unsat"  # The invariant makes the property 1-inductive.
