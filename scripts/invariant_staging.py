"""Select replayed invariants and implied facts, and stage the three verification arms.

Arms for one single-property input:

* ``baseline``: the input bytes as they are;
* ``induction``: plus ``constraint C`` for every replayed model invariant C. Each C
  passed initiation (I and A and not C) and consecution (C and A and T and A' and
  not C'), so it holds in every reachable state and removes none of them;
* ``both``: the induction arm plus ``constraint (bad or C)`` for every replayed
  property-implied fact C, i.e. "P implies C", as in the earlier studies.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import z3

from btor2sieve.pono import Btor2Writer, EmitError, scan, without


ARMS = ("baseline", "induction", "both")
BACKENDS = ("z3", "cvc5")
DROPPED = frozenset({"bad", "fair", "justice"})


def _matched(replays: dict, check_id: str, expected: str | None = None) -> bool:
    """True when every backend replayed `check_id` with a matching definite verdict."""
    for backend in BACKENDS:
        check = replays.get(backend, {}).get(check_id)
        if check is None or check.get("matches") is not True:
            return False
        if expected is not None and check.get("status") != expected:
            return False
    return True


def index_replays(receipts: dict) -> dict:
    """Map backend -> check id -> check from replay receipts ``{backend: result}``."""
    return {backend: {check["id"]: check for check in result.get("checks", [])}
            for backend, result in receipts.items()}


def replayed_invariants(report: dict, receipts: dict) -> tuple[list[dict], dict]:
    """Accepted invariants whose obligations and non-vacuity checks replay in both solvers."""
    replays = index_replays(receipts)
    stats = dict(accepted=0, replayed=0, vacuous=False)
    models = report.get("models") or []
    if len(models) != 1:
        stats["vacuous"] = True
        return [], stats
    (model,) = models
    hypotheses = [f"{model['id']}:{scope['name']}:hypothesis" for scope in model["scopes"]]
    nonvacuous = bool(hypotheses) and all(_matched(replays, check, "sat") for check in hypotheses)
    stats["vacuous"] = not nonvacuous
    kept = []
    for record in report["records"]:
        if record["status"] != "accepted":
            continue
        stats["accepted"] += 1
        kinds = [obligation["kind"] for obligation in record.get("obligations", [])]
        if (nonvacuous and sorted(kinds) == ["consecution", "initiation"]
                and all(_matched(replays, f"{record['id']}:{kind}", "unsat") for kind in kinds)):
            kept.append(record)
    stats["replayed"] = len(kept)
    return kept, stats


def replayed_implied(report: dict, receipts: dict, property_id: int) -> tuple[list[dict], dict]:
    """Accepted facts of `property_id` whose implication and hypothesis replay in both solvers."""
    replays = index_replays(receipts)
    stats = dict(accepted=0, replayed=0, eligible=0)
    hypotheses = [f"{model['id']}:{scope['name']}:hypothesis" for model in report.get("models", [])
                  for scope in model["scopes"] if scope.get("property_id") == property_id]
    satisfiable = len(hypotheses) == 1 and _matched(replays, hypotheses[0], "sat")
    kept = []
    for record in report["records"]:
        if record["status"] != "accepted" or record.get("property_id") != property_id:
            continue
        stats["accepted"] += 1
        if satisfiable and _matched(replays, record["id"], "unsat"):
            stats["replayed"] += 1
            if not record.get("syntactically_same_as_hypothesis"):
                kept.append(record)
    stats["eligible"] = len(kept)
    return kept, stats


def declarations(lines) -> dict[str, z3.ExprRef]:
    """Z3 constants ``s_<ID>`` and ``i_<ID>`` for the states and inputs of a model."""
    sorts = {}
    for line in lines:
        if line.op != "sort":
            continue
        if line.words[0] == "bitvec":
            sorts[line.id] = z3.BitVecSort(int(line.words[1]))
        elif line.words[0] == "array":
            sorts[line.id] = z3.ArraySort(sorts[int(line.words[1])], sorts[int(line.words[2])])
    names = {"state": "s", "input": "i"}
    return {f"{names[line.op]}_{line.id}": z3.Const(f"{names[line.op]}_{line.id}", sorts[int(line.words[0])])
            for line in lines if line.op in names}


def stage(source: Path, property_id: int, invariants: list[str], implied: list[str]) -> dict:
    """Return each arm's text and the number of formulas written to or left out of it."""
    raw = source.read_bytes()
    text = raw.decode("utf-8")
    lines = scan(text)
    bad = next((line for line in lines if line.op == "bad" and line.id == property_id), None)
    if bad is None or not bad.words:
        raise ValueError(f"bad directive {property_id} not found in {source}")
    decls = declarations(lines)
    base = without(text, lines, DROPPED)
    writer = Btor2Writer(max((line.id for line in lines), default=0) + 1)
    one_bit = None
    counts = dict(invariants_injected=0, invariants_unsupported=0, implied_injected=0, implied_unsupported=0)

    def emit(kind: str, expression: str, guarded: bool) -> None:
        nonlocal one_bit
        try:
            (formula,) = z3.parse_smt2_string(f"(assert {expression})", decls=decls)
            bit = writer.bit(formula)
            if guarded:
                one_bit = writer.sort(("bv", 1)) if one_bit is None else one_bit
                bit = writer.line("or", one_bit, bad.words[0], bit)
            writer.line("constraint", bit)
        except (EmitError, z3.Z3Exception, ValueError):
            counts[f"{kind}_unsupported"] += 1
        else:
            counts[f"{kind}_injected"] += 1

    for expression in invariants:
        emit("invariants", expression, guarded=False)
    induction_lines = list(writer.lines)
    for expression in implied:
        emit("implied", expression, guarded=True)
    bad_line = f"{writer.next_id} bad {bad.words[0]}"
    # An arm with nothing injected keeps the input bytes, so it is an exact replicate.
    induction = ("\n".join([*base, *induction_lines, bad_line]) + "\n"
                 if counts["invariants_injected"] else text)
    both = ("\n".join([*base, *writer.lines, bad_line]) + "\n" if counts["implied_injected"] else induction)
    texts = {"baseline": text, "induction": induction, "both": both}
    return {"texts": texts, "counts": counts,
            "sha256": {arm: sha256(texts[arm].encode()).hexdigest() for arm in ARMS}}
