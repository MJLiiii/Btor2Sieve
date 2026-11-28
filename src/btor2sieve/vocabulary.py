"""Choose the terms and predicates that implied extraction talks about.

The vocabulary of a property comes from P itself, the formula Pono printed
for it (see `pono.py`): its subterms are the words, arrays, constants and
comparisons the property is built from, down to the states and inputs it
reads. A tautological or variable-free P gives an empty vocabulary.

* Uncapped (default): every subterm of P is used.
* Budgeted (``max_terms`` given): a deterministic breadth-first walk from P's
  root keeps at most ``max_terms`` subterms per category, and drops any
  subterm whose bit-vector widths (including array index/element widths)
  exceed ``max_width``.

Model-derived (induction) candidates use ``build_model_vocabulary`` instead:
the same classification over the current-state subterms of the model's
initial and transition formulas.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice, zip_longest

import z3

from .pono import VARIABLE, is_variable, walk


@dataclass
class Vocabulary:
    subterms: tuple[z3.ExprRef, ...]   # selected subterms of P
    terms: list[z3.ExprRef]            # words, constants and arrays
    words: list[z3.ExprRef]            # non-constant bit-vector terms
    predicates: list[z3.BoolRef]       # comparisons and one-bit values


# Boolean subterms that are comparisons, not connectives.
_ATOMS = {z3.Z3_OP_EQ, z3.Z3_OP_DISTINCT, z3.Z3_OP_ULEQ, z3.Z3_OP_ULT, z3.Z3_OP_UGEQ,
          z3.Z3_OP_UGT, z3.Z3_OP_SLEQ, z3.Z3_OP_SLT, z3.Z3_OP_SGEQ, z3.Z3_OP_SGT}


def variable_ids(expr: z3.ExprRef) -> tuple[int, ...]:
    """BTOR2 line IDs of the states and inputs an expression reads."""
    matches = (VARIABLE.fullmatch(str(term)) for term in walk(expr) if is_variable(term))
    return tuple(sorted({int(match[2]) for match in matches if match}))


def _one_bit_value(term: z3.ExprRef) -> bool:
    """A one-bit state, input, array read, or bit slice: a value, not circuit glue."""
    return (z3.is_bv(term) and term.size() == 1 and
            (is_variable(term) or z3.is_select(term) or z3.is_app_of(term, z3.Z3_OP_EXTRACT)))


_GATES = {z3.Z3_OP_BAND, z3.Z3_OP_BOR, z3.Z3_OP_BXOR}


def _read_bit(term: z3.BitVecRef, key: int, kind: int, children: list[z3.ExprRef], child_ids: list[int],
              readings: dict[int, z3.BoolRef | None],
              boolean_atoms: dict[int, z3.BoolRef]) -> None:
    """Record how Pono's one-bit circuit reads as a Boolean, ignoring polarity.

    An absent entry means the circuit cannot be read as a Boolean. A present
    entry of None means it is readable but gives a constant or a connective.
    Connectives are split by selecting their subterms independently.
    """
    if z3.is_bv_value(term):
        readings[key] = None
    elif _one_bit_value(term):
        readings[key] = term == 1
    elif kind == z3.Z3_OP_BCOMP:
        readings[key] = children[0] == children[1]
    elif kind == z3.Z3_OP_ITE:
        _, then, otherwise = children
        if z3.is_bv_value(then) and z3.is_bv_value(otherwise) and then.as_long() != otherwise.as_long():
            readings[key] = boolean_atoms.get(child_ids[0])
    elif kind == z3.Z3_OP_BNOT and child_ids[0] in readings:
        # Both polarities are proposed later.
        readings[key] = readings[child_ids[0]]
    elif kind in _GATES and child_ids and all(child in readings for child in child_ids):
        # A unary bvxor reads as its operand, while multi-operand gates form connectives.
        readings[key] = (readings[child_ids[0]]
                         if kind == z3.Z3_OP_BXOR and len(child_ids) == 1 else None)


def _comparison(term: z3.BoolRef, kind: int, children: list[z3.ExprRef],
                readings: dict[int, z3.BoolRef | None]) -> z3.BoolRef | None:
    """Use the reading of a one-bit circuit when compared to a bit literal."""
    if kind == z3.Z3_OP_EQ and z3.is_bv(children[0]) and children[0].size() == 1:
        left, right = children
        for circuit, value in ((left, right), (right, left)):
            if z3.is_bv_value(value):
                return readings.get(circuit.get_id(), term)
    return term


def sort_width_allowed(sort: z3.SortRef, max_width: int | None) -> bool:
    """True if no bit-vector inside ``sort`` (including array sorts) is wider than max_width."""
    if max_width is None:
        return True
    pending, seen = [sort], set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if isinstance(current, z3.ArraySortRef):
            pending.extend((current.domain(), current.range()))
        elif isinstance(current, z3.BitVecSortRef) and current.size() > max_width:
            return False
    return True


def expression_width_allowed(expression: z3.ExprRef, max_width: int) -> bool:
    """Check every subterm, so a narrow result cannot hide wide operands."""
    return all(z3.is_bool(term) or sort_width_allowed(term.sort(), max_width)
               for term in walk(expression))


def subterms(root: z3.ExprRef) -> list[z3.ExprRef]:
    """Every distinct subterm of root, breadth-first from the root."""
    return _breadth_first((root,))


def _breadth_first(roots: tuple[z3.ExprRef, ...]) -> list[z3.ExprRef]:
    """Visit each root in turn, omitting subterms already visited from earlier roots."""
    order, seen = [], set()
    for root in roots:
        key = root.get_id()
        if key in seen:
            continue
        seen.add(key)
        pending = deque([root])
        while pending:
            term = pending.popleft()
            order.append(term)
            for child in term.children():
                key = child.get_id()
                if key not in seen:
                    seen.add(key)
                    pending.append(child)
    return order


def _postorder(roots: tuple[z3.ExprRef, ...]) -> Iterator[tuple[z3.ExprRef, int, list[z3.ExprRef]]]:
    """Visit each distinct subterm after its children, without using recursion."""
    seen = set()
    for root in roots:
        pending: list[tuple[z3.ExprRef, list[z3.ExprRef] | None]] = [(root, None)]
        while pending:
            term, children = pending.pop()
            key = term.get_id()
            if children is not None:
                yield term, key, children
            elif key not in seen:
                seen.add(key)
                children = term.children()
                pending.append((term, children))
                pending.extend((child, None) for child in reversed(children))


class _TermAnalysis:
    """Properties of subterms used in selection, computed once per source DAG."""

    def __init__(self, roots: tuple[z3.ExprRef, ...], max_width: int | None,
                 current_state_only: bool = False):
        self.predicates: dict[int, z3.BoolRef] = {}
        self.wide_terms: set[int] = set()  # Width of the term's own sort.
        self.wide_cones: set[int] = set()  # Width anywhere in the term's descendants.
        self.non_state: set[int] = set()
        readings: dict[int, z3.BoolRef | None] = {}
        # ITE guards use the original Boolean atom with any outer negations removed.
        boolean_atoms: dict[int, z3.BoolRef] = {}
        allowed_sorts: dict[int, bool] = {}
        for term, key, children in _postorder(roots):
            child_ids = [child.get_id() for child in children]
            if current_state_only:
                if is_variable(term):
                    match = VARIABLE.fullmatch(str(term))
                    if match is None or match[1] != "s":
                        self.non_state.add(key)
                        continue
                elif any(child in self.non_state for child in child_ids):
                    self.non_state.add(key)
                    continue

            if z3.is_bool(term):
                kind = term.decl().kind()
                if kind in _ATOMS:
                    boolean_atoms[key] = term
                    predicate = _comparison(term, kind, children, readings)
                    if predicate is not None:
                        self.predicates[key] = predicate
                elif kind == z3.Z3_OP_NOT and child_ids[0] in boolean_atoms:
                    boolean_atoms[key] = boolean_atoms[child_ids[0]]
            elif z3.is_bv(term) and term.size() == 1:
                _read_bit(term, key, term.decl().kind(), children, child_ids, readings, boolean_atoms)
                predicate = readings.get(key)
                if predicate is not None:
                    self.predicates[key] = predicate

            if max_width is not None:
                sort = term.sort()
                sort_id = sort.get_id()
                if sort_id not in allowed_sorts:
                    allowed_sorts[sort_id] = sort_width_allowed(sort, max_width)
                if not allowed_sorts[sort_id]:
                    self.wide_terms.add(key)
                if key in self.wide_terms or any(child in self.wide_cones for child in child_ids):
                    self.wide_cones.add(key)


def select_subterms(root: z3.ExprRef, max_terms: int, max_width: int) -> list[z3.ExprRef]:
    """Pick a bounded, deterministic set of P's subterms for budgeted extraction.

    Each category (states/inputs/reads, comparisons, other words, constants)
    keeps its first max_terms subterms in breadth-first order, and the result
    takes them round-robin so that small budgets still see every category.
    Remaining slots go to one-bit values and arrays.
    """
    return _select(subterms(root), max_terms, _TermAnalysis((root,), max_width))


def _select(candidates: list[z3.ExprRef], max_terms: int, analysis: _TermAnalysis) -> list[z3.ExprRef]:
    anchors, atoms, words, literals, fallback = [], [], [], [], []
    for term in candidates:
        key = term.get_id()
        if z3.is_bool(term):
            bucket = atoms if key in analysis.predicates else None
        elif key in analysis.wide_terms:
            bucket = None
        elif z3.is_bv_value(term):
            bucket = literals
        elif is_variable(term) or z3.is_select(term):
            bucket = anchors  # States, inputs and array reads of any width.
        elif z3.is_bv(term) and term.size() > 1:
            bucket = words
        elif key in analysis.predicates:
            bucket = atoms  # A one-bit comparison circuit, as Pono writes BTOR2 `eq` and friends.
        else:
            bucket = fallback
        if bucket is not None and len(bucket) < max_terms:
            bucket.append(term)
    ranked = (term for group in zip_longest(anchors, atoms, words, literals)
              for term in group if term is not None)
    selected = list(islice(ranked, max_terms))
    return selected + fallback[:max_terms - len(selected)]


def build_vocabulary(hypothesis: z3.BoolRef, max_terms: int | None = None,
                     max_width: int | None = None) -> Vocabulary:
    """Collect P's terms; pass max_terms and max_width to bound the selection."""
    root = hypothesis.arg(0) if z3.is_not(hypothesis) else hypothesis  # P = not bad.
    analysis = _TermAnalysis((root,), max_width if max_terms is not None else None)
    return _classify(_choose(subterms(root), max_terms, analysis), analysis)


def _choose(order: list[z3.ExprRef], max_terms: int | None,
            analysis: _TermAnalysis) -> tuple[z3.ExprRef, ...]:
    """All of ``order`` when uncapped; otherwise a budgeted, width-checked selection."""
    if max_terms is None:
        return tuple(order)
    return tuple(term for term in _select(order, max_terms, analysis)
                 if term.get_id() not in analysis.wide_cones)


def build_model_vocabulary(init: z3.BoolRef, step: z3.BoolRef, max_terms: int | None = None,
                           max_width: int | None = None) -> Vocabulary:
    """Collect current-state terms of the model for induction candidates.

    The source is Pono's I and A (``init``) and A and T and A' (``step``):
    init values, next-state functions and environment constraints. Only
    subterms that read step-0 states alone are kept, since an induction
    candidate talks about one state; inputs and primed variables are dropped.
    """
    roots = (init, step)
    analysis = _TermAnalysis(roots, max_width if max_terms is not None else None,
                             current_state_only=True)
    order = [term for term in _breadth_first(roots) if term.get_id() not in analysis.non_state]
    return _classify(_choose(order, max_terms, analysis), analysis)


def _classify(chosen: tuple[z3.ExprRef, ...], analysis: _TermAnalysis) -> Vocabulary:
    """Sort chosen subterms into numeric terms, words and predicates."""
    terms, words, predicates = [], [], []
    seen_terms, seen_predicates, read_predicates = set(), set(), set()
    for term in chosen:
        predicate = analysis.predicates.get(term.get_id())
        if predicate is not None and predicate.get_id() not in read_predicates:
            read_predicates.add(predicate.get_id())
            key = z3.simplify(predicate).sexpr()
            if not (z3.is_true(predicate) or z3.is_false(predicate)) and key not in seen_predicates:
                seen_predicates.add(key)
                predicates.append(predicate)

        # Booleans and one-bit circuit glue are not numeric words.
        if z3.is_bool(term) or (z3.is_bv(term) and term.size() == 1
                                and not (_one_bit_value(term) or z3.is_bv_value(term))):
            continue
        simplified = z3.simplify(term)
        key = simplified.sexpr()
        if key not in seen_terms:
            seen_terms.add(key)
            terms.append(term)
            if z3.is_bv(term) and not z3.is_bv_value(simplified):
                words.append(term)
    return Vocabulary(chosen, terms, words, predicates)
