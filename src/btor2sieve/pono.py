"""Pono is the BTOR2 frontend: it parses each model and says what each property means.

Btor2Sieve has no BTOR2 parser of its own. For each property, Pono reads the
model file and prints the SMT-LIB formula it uses for that property; that
formula is P, the hypothesis everything else works from. Candidate
constraints are built from P's subterms (`vocabulary.py`) and proved against
P with Z3 (`validation.py`).

How P is read: Pono validates the original file, then runs BMC at bound 0 on
the model without its init, environment-constraint, fair and justice lines,
with `--printing-smt-solver`.
Pono prints every SMT query to stderr; the first assertion after the first
`(push 1)` is "the selected bad holds at step 0", so P is its negation. Pono
names variables `state<ID>@0` and `input<ID>@0` after the BTOR2 line IDs;
they are renamed `s_<ID>` and `i_<ID>`. Pono is stopped as soon as the
assertion has been read; its verdict is not needed.

The only thing Btor2Sieve does with the model text itself is split lines into
words (`scan`), to find line IDs, keywords and symbol names: which lines are
`bad`, which to leave out before Pono reads the file, and the counts shown in
reports. It never interprets an expression.

The module also runs Pono as a model checker (`run_pono`) and writes Z3
constraints back into BTOR2 (`Btor2Writer`) for `verify.py`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from time import perf_counter

import z3


ENGINES = ("bmc", "bmc-sp", "dar", "ind", "interp", "ismc", "mbic3", "ic3bits", "ic3ia",
           "msat-ic3ia", "ic3sa", "sygus-pdr")
_VERDICT_EXIT_CODES = {"sat": 0, "unsat": 1, "unknown": 255}
# Lines left out before Pono reads a property: only the property itself is
# assumed, and liveness lines play no part.
PROPERTY_DROPPED = frozenset({"init", "constraint", "fair", "justice"})
_PROBED_OPS = frozenset({"rol", "ror", "usubo"})
# Older Pono builds rotate by the second operand's line ID. Use a non-power-of-two
# width and a literal whose value and ID differ even modulo that width.
_ROTATE_PROBE = """1 sort bitvec 1
2 sort bitvec 5
3 input 2 x
4 input 2 amount
5 input 2 variable_result
6 input 2 constant_result
7 constd 2 8
8 {op} 2 3 4
9 {op} 2 3 7
10 eq 1 8 5
11 eq 1 9 6
12 and 1 10 11
13 bad -12
"""
_USUBO_PROBE = """1 sort bitvec 1
2 sort bitvec 4
3 input 2 x
4 input 2 y
5 usubo 1 3 4
6 bad -5
"""
_PONO_VARIABLE = re.compile(r"(state|input)(\d+)@0")
_PONO_STEP_VARIABLE = re.compile(r"(state|input)(\d+)@([01])")
VARIABLE = re.compile(r"([si])_(\d+)")
NEXT = "__next"  # Suffix of a primed (step-1) variable: s_5 -> s_5__next.


# --- Walking Z3 terms ----------------------------------------------------------

def walk(expr: z3.ExprRef) -> Iterator[z3.ExprRef]:
    """Yield every distinct subterm of ``expr`` once, depth first.

    The order is unspecified; use ``vocabulary.subterms`` when order matters.
    """
    seen, pending = set(), [expr]
    while pending:
        term = pending.pop()
        if term.get_id() in seen:
            continue
        seen.add(term.get_id())
        yield term
        pending.extend(term.children())


def is_variable(term: z3.ExprRef) -> bool:
    """True for a free constant (a state or input once Pono's names are renamed)."""
    return z3.is_const(term) and term.decl().kind() == z3.Z3_OP_UNINTERPRETED


# --- Lines of a model file ---------------------------------------------------

@dataclass(frozen=True)
class Line:
    """One BTOR2 line split into words; nothing is interpreted."""
    number: int              # 1-based line number in the file
    id: int
    op: str
    words: tuple[str, ...]   # the words after the keyword


def scan(text: str) -> list[Line]:
    """Split a model into lines of words, ignoring blank lines and `;` comments."""
    lines = []
    for number, raw in enumerate(text.splitlines(), start=1):
        words = raw.split(";", 1)[0].split()
        if not words:
            continue
        if len(words) < 2 or not words[0].isdigit():
            raise ValueError(f"line {number}: expected a line ID and a keyword")
        lines.append(Line(number, int(words[0]), words[1], tuple(words[2:])))
    return lines


def without(text: str, lines: list[Line], ops: frozenset[str]) -> list[str]:
    """The model's text lines, leaving out lines whose keyword is in `ops`."""
    dropped = {line.number for line in lines if line.op in ops}
    return [raw for number, raw in enumerate(text.splitlines(), start=1) if number not in dropped]


def features(lines: list[Line]) -> dict:
    """Counts shown by `inspect` and stored in reports, taken from the keywords."""
    ops = Counter(line.op for line in lines if line.op != "sort")
    sorts = [line for line in lines if line.op == "sort"]
    widths = [int(line.words[1]) for line in sorts if line.words[:1] == ("bitvec",) and len(line.words) > 1
              and line.words[1].isdigit()]
    return {
        "nodes": sum(ops.values()), "states": ops["state"], "inputs": ops["input"],
        "properties": ops["bad"], "constraints": ops["constraint"],
        "array_sorts": sum(line.words[:1] == ("array",) for line in sorts),
        "max_bit_width": max(widths, default=0),
        "operations": dict(sorted(ops.items())),
        "liveness_nodes": ops["fair"] + ops["justice"],
    }


def _bad_ids(lines: list[Line]) -> list[int]:
    """Line IDs of the `bad` lines, in file order (Pono's -p counts the same way)."""
    return [line.id for line in lines if line.op == "bad"]


def _remaining(deadline: float | None, path: Path) -> float | None:
    if deadline is None:
        return None
    seconds = deadline - perf_counter()
    if seconds <= 0:
        raise ValueError(f"Pono timed out reading {path}")
    return seconds


def _load(pono: str, path: Path, copy: Path, deadline: float | None) -> tuple[str, list[Line]]:
    """Validate the source snapshot before it is rewritten for the SMT dump."""
    copy.write_bytes(path.read_bytes())
    text = copy.read_text()
    lines = scan(text)
    _validate_source(pono, path, copy, len(_bad_ids(lines)), _remaining(deadline, path))
    operators = {line.op for line in lines} & _PROBED_OPS
    if operators:
        with tempfile.TemporaryDirectory() as directory:
            probe = Path(directory) / "probe.btor2"
            for op in sorted(operators):
                _check_operator(pono, path, probe, op, deadline)
    return text, lines


def _validate_source(pono: str, path: Path, copy: Path, count: int, timeout: float | None) -> None:
    # Pono parses the whole file before checking the property index. Deliberately
    # selecting the first nonexistent bad stops it before any solver search.
    command = [pono, "-e", "bmc", "-k", "0", "-p", str(count), "--logging-smt-solver", str(copy)]
    try:
        process = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"Pono did not finish reading {path} within {timeout:.3g}s") from None
    expected = f"Property index {count} is greater than the number of properties in file {copy} ({count})"
    if process.returncode == 2 and any(expected in stream.splitlines()
                                       for stream in (process.stderr, process.stdout)):
        return
    detail = (process.stderr.strip() or process.stdout.strip())[-500:]
    raise ValueError(f"Pono could not read {path}" + (f": {detail}" if detail else ""))


def symbols(lines: list[Line]) -> dict[str, str | None]:
    """User names of states and inputs (`<id> state <sort> <name>`)."""
    return {str(line.id): line.words[1] if len(line.words) > 1 else None
            for line in lines if line.op in {"state", "input"}}


# --- Reading properties with Pono ---------------------------------------------

@dataclass
class Property:
    id: int                   # line ID of the `bad` line
    index: int                # its position among the `bad` lines (Pono's -p)
    hypothesis: z3.BoolRef    # P = not bad, as Pono reads it


@dataclass
class PonoModel:
    path: Path
    lines: list[Line]
    properties: list[Property]
    seconds: float

    @property
    def bad_ids(self) -> list[int]:
        return _bad_ids(self.lines)


def _read_dump(command: list[str], timeout: float | None, until: str,
               what: str) -> tuple[list[str], dict[str, list[str]]]:
    """Stream Pono's BMC query dump and sort its top-level assertions by phase.

    Phases, in the order Pono prints them: ``init`` (before the first
    ``(push``: I and A at step 0), ``bad`` (inside the first push: the bad at
    step 0), ``step`` (after the first ``(pop``: T, A and A' between steps 0
    and 1). Reading stops at the first ``bad`` assertion when ``until`` is
    ``"bad"``, or at the second push when it is ``"step"``.

    Pono prints parse errors on stdout and the dump on stderr, so both are read
    as one stream, and any other message becomes part of the error.
    """
    declarations: list[str] = []
    messages: list[str] = []
    phases: dict[str, list[str]] = {"init": [], "bad": [], "step": []}
    phase, finished = "init", False
    timed_out = threading.Event()
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, errors="replace") as process:
        # Kill from a timer: a silent Pono would otherwise block the read forever.
        def stop_on_timeout() -> None:
            timed_out.set()
            process.kill()

        timer = None
        if timeout is not None:
            timer = threading.Timer(timeout, stop_on_timeout)
            timer.start()
        try:
            assert process.stdout is not None
            for line in process.stdout:
                if timed_out.is_set():
                    break
                if not line.endswith("\n"):
                    messages.append(line.strip())
                    break
                line = line.rstrip()
                if line.startswith("(declare-fun "):
                    declarations.append(line)
                elif line == "(push 1)" and phase == "init":
                    phase = "bad"
                elif line == "(pop 1)" and phase == "bad" and phases["bad"]:
                    phase = "step"
                elif line == "(push 1)" and phase == "step":
                    finished = bool(phases["step"])
                    break
                elif line.startswith(("(push", "(pop")):
                    break
                elif line.startswith("(assert "):
                    phases[phase].append(line)
                    if phase == "bad" and until == "bad":
                        finished = True
                        break
                elif not line.startswith("("):
                    messages.append(line)
                    if line == "error":
                        break
        finally:
            if timer is not None:
                timer.cancel()
            process.kill()
            if timer is not None:
                timer.join()
    if finished:
        return declarations, phases
    if timed_out.is_set():
        raise ValueError(f"Pono did not print {what} within {timeout:.3g}s")
    detail = "\n".join(m for m in messages if m != "error" and not re.fullmatch(r"b\d+", m))[-500:]
    raise ValueError(f"Pono could not read {what}" + (f": {detail}" if detail else ""))


def _read_bad_assertion(command: list[str], timeout: float | None) -> tuple[list[str], str]:
    """Return Pono's declarations and the first assertion after `(push 1)`."""
    declarations, phases = _read_dump(command, timeout, "bad", "the property")
    return declarations, phases["bad"][0]


def free_constants(expr: z3.ExprRef) -> set[z3.ExprRef]:
    return {term for term in walk(expr) if is_variable(term)}


def _rename_variables(formula: z3.ExprRef, pattern: re.Pattern, subject: str,
                      steps: str) -> z3.ExprRef:
    """Rename Pono's variables: state12@0 -> s_12, input3@0 -> i_3, state12@1 -> s_12__next.

    ``pattern`` decides which steps are allowed; any other free constant is an error.
    """
    pairs = []
    for constant in free_constants(formula):
        match = pattern.fullmatch(str(constant))
        if match is None:
            raise ValueError(f"{subject} uses {constant}, which is not a state or input at {steps}")
        primed = match.re.groups == 3 and match[3] == "1"
        name = f"{match[1][0]}_{match[2]}" + (NEXT if primed else "")
        pairs.append((constant, z3.Const(name, constant.sort())))
    return z3.substitute(formula, *pairs) if pairs else formula


def _property(pono: str, path: Path, index: int, property_id: int, timeout: float | None) -> z3.BoolRef:
    command = [pono, "-e", "bmc", "-k", "0", "-p", str(index),
               "--printing-smt-solver", "--logging-smt-solver", str(path)]
    declarations, assertion = _read_bad_assertion(command, timeout)
    try:
        (bad,) = z3.parse_smt2_string("\n".join([*declarations, assertion]))
    except z3.Z3Exception as exc:
        raise ValueError(f"cannot read Pono's property {property_id}: {exc}") from exc
    return z3.Not(_rename_variables(bad, _PONO_VARIABLE, f"Pono's property {property_id}", "step 0"))


def _check_operator(pono: str, path: Path, probe: Path, op: str, deadline: float | None) -> None:
    """Check the executable's actual SMT dump against BTOR2 semantics."""
    if op == "usubo":
        probe.write_text(_USUBO_PROBE)
        property_id = 6
        x, y = z3.BitVecs("i_3 i_4", 4)
        expected = z3.ULT(x, y)
        meaning = "unsigned subtraction borrow"
    else:
        probe.write_text(_ROTATE_PROBE.format(op=op))
        property_id = 13
        x, amount, variable_result, constant_result = z3.BitVecs("i_3 i_4 i_5 i_6", 5)
        rotate = z3.RotateLeft if op == "rol" else z3.RotateRight
        expected = z3.And(variable_result == rotate(x, amount), constant_result == rotate(x, 8))
        meaning = "rotation by the operand value"
    try:
        actual = _property(pono, probe, 0, property_id, _remaining(deadline, path))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}: could not verify Pono's BTOR2 {op} semantics: {exc}") from exc
    solver = z3.Solver()
    remaining = _remaining(deadline, path)
    solver.set(timeout=0 if remaining is None else max(1, min(1000, int(remaining * 1000))))
    solver.add(actual != expected)
    result = solver.check()
    if result == z3.sat:
        raise ValueError(f"{path}: Pono misreads BTOR2 {op}: expected {meaning}")
    if result != z3.unsat:
        raise ValueError(f"{path}: could not verify Pono's BTOR2 {op} semantics: {solver.reason_unknown()}")


def read_model(pono: str, path: Path, *, property_ids: list[int] | None = None,
               timeout: float = 300.0) -> PonoModel:
    """Have Pono read every selected property. A timeout of zero disables the deadline."""
    start = perf_counter()
    deadline = start + timeout if timeout else None
    properties = []
    with tempfile.TemporaryDirectory() as directory:
        stripped = Path(directory) / path.name
        text, lines = _load(pono, path, stripped, deadline)
        bads = _bad_ids(lines)
        selected = bads if property_ids is None else list(property_ids)
        for property_id in selected:
            if property_id not in bads:
                raise ValueError(f"bad directive {property_id} not found in {path}")
        if selected:
            stripped.write_text("\n".join(without(text, lines, PROPERTY_DROPPED)) + "\n")
        for property_id in selected:
            index = bads.index(property_id)
            hypothesis = _property(pono, stripped, index, property_id, _remaining(deadline, path))
            properties.append(Property(property_id, index, hypothesis))
            # Source validation shares the first property's budget. Each later
            # property gets the configured per-property timeout.
            if deadline is not None:
                deadline = perf_counter() + timeout
    return PonoModel(path, lines, properties, perf_counter() - start)


def check_readable(pono: str, path: Path, timeout: float = 300.0) -> None:
    """Raise ValueError unless Pono parses the file and reads every property."""
    read_model(pono, path, timeout=timeout)


# --- Reading the transition system with Pono ----------------------------------

# Lines left out before Pono reads the transition system: no property is
# assumed, and liveness lines play no part. `init`, `next` and `constraint` stay.
SYSTEM_DROPPED = frozenset({"bad", "fair", "justice"})


@dataclass
class TransitionSystem:
    """The model as Pono reads it, for model-derived (induction) candidates.

    ``init`` is I and A at step 0, over ``s_<ID>`` and ``i_<ID>``. ``step`` is
    A and T and A' between steps 0 and 1; step-1 variables are the primed
    names ``s_<ID>__next`` and ``i_<ID>__next``.
    """
    path: Path
    lines: list[Line]
    init: z3.BoolRef
    step: z3.BoolRef
    seconds: float

    @property
    def bad_ids(self) -> list[int]:
        return _bad_ids(self.lines)


def _conjunction(declarations: list[str], assertions: list[str], what: str) -> z3.BoolRef:
    try:
        formulas = z3.parse_smt2_string("\n".join([*declarations, *assertions]))
    except z3.Z3Exception as exc:
        raise ValueError(f"cannot read Pono's {what}: {exc}") from exc
    formula = z3.And(*formulas) if len(formulas) != 1 else formulas[0]
    return _rename_variables(formula, _PONO_STEP_VARIABLE, f"Pono's {what}", "step 0 or 1")


def read_transition_system(pono: str, path: Path, timeout: float = 300.0) -> TransitionSystem:
    """Have Pono read I and A, and A and T and A', from a model file.

    Pono's BMC needs a property, so its `bad` lines are replaced by one
    constant-false `bad` with fresh IDs; it is never used. At bound 1, Pono
    asserts I and A before the first push and A and T and A' after the first
    pop (it adds every `constraint` to both the initial and the transition
    formula, at both steps). A timeout of zero disables the deadline.
    """
    start = perf_counter()
    deadline = start + timeout if timeout else None
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / path.name
        text, lines = _load(pono, path, copy, deadline)
        first = max((line.id for line in lines), default=0) + 1
        placeholder = [f"{first} sort bitvec 1", f"{first + 1} zero {first}", f"{first + 2} bad {first + 1}"]
        copy.write_text("\n".join([*without(text, lines, SYSTEM_DROPPED), *placeholder]) + "\n")
        command = [pono, "-e", "bmc", "-k", "1", "-p", "0",
                   "--printing-smt-solver", "--logging-smt-solver", str(copy)]
        declarations, phases = _read_dump(command, _remaining(deadline, path), "step", "the transition system")
    if not phases["init"]:
        raise ValueError("Pono printed no initial-state assertion")
    init = _conjunction(declarations, phases["init"], "initial states")
    step = _conjunction(declarations, phases["step"], "transition relation")
    return TransitionSystem(path, lines, init, step, perf_counter() - start)


def prime(expr: z3.ExprRef) -> z3.ExprRef:
    """``expr`` one step later: every ``s_<ID>``/``i_<ID>`` becomes its ``__next`` copy."""
    pairs = []
    for constant in free_constants(expr):
        if VARIABLE.fullmatch(str(constant)) is None:
            raise ValueError(f"{constant} is not a current-step state or input")
        pairs.append((constant, z3.Const(str(constant) + NEXT, constant.sort())))
    return z3.substitute(expr, *pairs) if pairs else expr


# --- Writing Z3 formulas back into BTOR2 ---------------------------------------

class EmitError(ValueError):
    """A constraint uses a Z3 operator that has no BTOR2 counterpart here."""


_DIRECT = {
    z3.Z3_OP_NOT: "not", z3.Z3_OP_BNOT: "not", z3.Z3_OP_BNEG: "neg",
    z3.Z3_OP_BREDOR: "redor", z3.Z3_OP_BREDAND: "redand",
    z3.Z3_OP_IMPLIES: "implies", z3.Z3_OP_EQ: "eq", z3.Z3_OP_IFF: "eq", z3.Z3_OP_BCOMP: "eq",
    z3.Z3_OP_ULEQ: "ulte", z3.Z3_OP_ULT: "ult", z3.Z3_OP_UGEQ: "ugte", z3.Z3_OP_UGT: "ugt",
    z3.Z3_OP_SLEQ: "slte", z3.Z3_OP_SLT: "slt", z3.Z3_OP_SGEQ: "sgte", z3.Z3_OP_SGT: "sgt",
    z3.Z3_OP_BSUB: "sub", z3.Z3_OP_BSDIV: "sdiv", z3.Z3_OP_BUDIV: "udiv",
    z3.Z3_OP_BSREM: "srem", z3.Z3_OP_BUREM: "urem", z3.Z3_OP_BSMOD: "smod",
    z3.Z3_OP_BSHL: "sll", z3.Z3_OP_BLSHR: "srl", z3.Z3_OP_BASHR: "sra",
    z3.Z3_OP_BNAND: "nand", z3.Z3_OP_BNOR: "nor", z3.Z3_OP_BXNOR: "xnor",
    z3.Z3_OP_SELECT: "read", z3.Z3_OP_STORE: "write", z3.Z3_OP_ITE: "ite",
}
# N-ary Z3 operators folded left into binary BTOR2 lines.
_FOLD = {
    z3.Z3_OP_AND: "and", z3.Z3_OP_OR: "or", z3.Z3_OP_XOR: "xor",
    z3.Z3_OP_BAND: "and", z3.Z3_OP_BOR: "or", z3.Z3_OP_BXOR: "xor",
    z3.Z3_OP_BADD: "add", z3.Z3_OP_BMUL: "mul", z3.Z3_OP_CONCAT: "concat",
}


def _sort_key(sort: z3.SortRef) -> tuple:
    if sort.kind() == z3.Z3_BOOL_SORT:
        return ("bv", 1)
    if sort.kind() == z3.Z3_BV_SORT:
        return ("bv", sort.size())
    if sort.kind() == z3.Z3_ARRAY_SORT:
        return ("array", _sort_key(sort.domain()), _sort_key(sort.range()))
    raise EmitError(f"unsupported sort {sort}")


class Btor2Writer:
    """Append BTOR2 lines for Z3 formulas over `s_<ID>` and `i_<ID>`.

    New lines are numbered from `first_id`, after the model's largest ID.
    `s_<ID>` and `i_<ID>` are written as references to line `<ID>`; every
    operator gets a new line, with new sort lines as needed.
    """

    def __init__(self, first_id: int):
        self.lines: list[str] = []
        self.next_id = first_id
        self._sorts: dict[tuple, int] = {}
        self._memo: dict[int, int] = {}
        # Z3 reuses an AST ID once its term is freed, so pin every memoized
        # term; otherwise a stale entry could match an unrelated later term.
        self._pinned: list[z3.ExprRef] = []

    def line(self, op: str, *fields: object) -> int:
        id_ = self.next_id
        self.next_id += 1
        self.lines.append(" ".join(map(str, (id_, op, *fields))))
        return id_

    def sort(self, sort: z3.SortRef | tuple) -> int:
        key = sort if isinstance(sort, tuple) else _sort_key(sort)
        if key not in self._sorts:
            if key[0] == "bv":
                self._sorts[key] = self.line("sort", "bitvec", key[1])
            else:
                index, element = self.sort(key[1]), self.sort(key[2])
                self._sorts[key] = self.line("sort", "array", index, element)
        return self._sorts[key]

    def const(self, value: int, width: int) -> int:
        return self.line("const", self.sort(("bv", width)), format(value % (1 << width), "b").zfill(width))

    def bit(self, expr: z3.ExprRef) -> int:
        """Emit a Boolean or one-bit expression and return its line ID."""
        if not (z3.is_bool(expr) or (z3.is_bv(expr) and expr.size() == 1)):
            raise EmitError(f"expected a Boolean or one-bit term, got {expr.sort()}")
        return self.ref(expr)

    def ref(self, root: z3.ExprRef) -> int:
        stack = [(root, False)]
        while stack:
            expr, ready = stack.pop()
            key = expr.get_id()
            if key in self._memo:
                continue
            if not ready:
                stack.append((expr, True))
                stack.extend((child, False) for child in expr.children()
                             if child.get_id() not in self._memo)
                continue
            self._memo[key] = self._emit(expr, [self._memo[c.get_id()] for c in expr.children()])
            self._pinned.append(expr)
        return self._memo[root.get_id()]

    def _emit(self, expr: z3.ExprRef, args: list[int]) -> int:
        kind = expr.decl().kind()
        if kind == z3.Z3_OP_UNINTERPRETED and not args:
            match = VARIABLE.fullmatch(str(expr))
            if match is None:
                raise EmitError(f"symbol {expr} is not a state or input of this model")
            return int(match[2])
        sort = self.sort(expr.sort())
        if kind == z3.Z3_OP_TRUE:
            return self.const(1, 1)
        if kind == z3.Z3_OP_FALSE:
            return self.const(0, 1)
        if kind == z3.Z3_OP_BNUM:
            return self.line("const", sort, expr.as_binary_string().zfill(expr.size()))
        if kind in _FOLD:
            op, children = _FOLD[kind], expr.children()
            result, width = args[0], _sort_key(children[0].sort())[1] if kind == z3.Z3_OP_CONCAT else 0
            for child, arg in zip(children[1:], args[1:]):
                if kind == z3.Z3_OP_CONCAT:  # Intermediate results are narrower than the whole.
                    width += child.size()
                    result = self.line(op, self.sort(("bv", width)), result, arg)
                else:
                    result = self.line(op, sort, result, arg)
            return result
        if kind == z3.Z3_OP_DISTINCT:
            pairs = [self.line("neq", self.sort(("bv", 1)), a, b)
                     for i, a in enumerate(args) for b in args[i + 1:]]
            result = pairs[0]
            for pair in pairs[1:]:
                result = self.line("and", self.sort(("bv", 1)), result, pair)
            return result
        if kind == z3.Z3_OP_EXTRACT:
            high, low = expr.params()
            return self.line("slice", sort, args[0], high, low)
        if kind in (z3.Z3_OP_ZERO_EXT, z3.Z3_OP_SIGN_EXT):
            return self.line("uext" if kind == z3.Z3_OP_ZERO_EXT else "sext", sort, args[0],
                             expr.params()[0])
        if kind == z3.Z3_OP_REPEAT:
            width, result = expr.children()[0].size(), args[0]
            for copy in range(1, expr.params()[0]):
                result = self.line("concat", self.sort(("bv", width * (copy + 1))), result, args[0])
            return result
        if kind in (z3.Z3_OP_ROTATE_LEFT, z3.Z3_OP_ROTATE_RIGHT,
                    z3.Z3_OP_EXT_ROTATE_LEFT, z3.Z3_OP_EXT_ROTATE_RIGHT):
            # Use shifts for compatibility with older Pono builds that misread BTOR2 rotates.
            width = expr.size()
            if kind in (z3.Z3_OP_ROTATE_LEFT, z3.Z3_OP_ROTATE_RIGHT):
                amount = self.const(expr.params()[0] % width, width)
            else:
                amount = self.line("urem", sort, args[1], self.const(width, width))
            rest = self.line("sub", sort, self.const(width, width), amount)
            first, second = ("sll", "srl") if kind in (z3.Z3_OP_ROTATE_LEFT, z3.Z3_OP_EXT_ROTATE_LEFT) \
                else ("srl", "sll")
            # A shift by the full width gives 0 in BTOR2, so a zero rotate stays exact.
            return self.line("or", sort, self.line(first, sort, args[0], amount),
                             self.line(second, sort, args[0], rest))
        if kind in _DIRECT:
            return self.line(_DIRECT[kind], sort, *args)
        raise EmitError(f"no BTOR2 counterpart for Z3 operator {expr.decl().name()}")


# --- Running Pono as a model checker ----------------------------------------

@dataclass
class PonoResult:
    verdict: str  # sat, unsat, unknown, timeout, oom or error
    seconds: float
    returncode: int | None = None
    detail: str | None = None


def run_pono(pono: str, path: Path, engine: str, bound: int, timeout: float) -> PonoResult:
    """Run Pono once and validate its stdout verdict and exit status."""
    command = [pono, "-e", engine, "-k", str(bound), str(path)]
    start = perf_counter()
    try:
        process = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return PonoResult("timeout", perf_counter() - start)
    return parse_pono_result(process.stdout, process.stderr, process.returncode, perf_counter() - start)


def parse_pono_result(stdout: str, stderr: str, returncode: int, seconds: float) -> PonoResult:
    """Read the first verdict line, allowing solver warnings and normalized exits."""
    lines = [line.strip() for line in stdout.splitlines()]
    verdict = next((line for line in lines if line in _VERDICT_EXIT_CODES), None)
    if verdict is not None and "error" not in lines and returncode in {0, _VERDICT_EXIT_CODES[verdict]}:
        warnings = [line for line in lines if "warning" in line.lower()]
        return PonoResult(verdict, seconds, returncode, "; ".join(dict.fromkeys(warnings)) or None)
    detail = (stderr.strip() or stdout.strip())[-500:] or None
    if returncode < 0:  # Killed by a signal, e.g. a segmentation fault inside Pono.
        detail = f"Pono crashed with signal {-returncode}" + (f": {detail}" if detail else "")
    elif verdict is not None:
        detail = f"Pono exited with status {returncode} after printing {verdict}" + (
            f": {detail}" if detail else "")
    return PonoResult("error", seconds, returncode, detail)


def pono_identity(pono: str) -> dict:
    """Resolve the executable and fingerprint it, since --version is not descriptive."""
    resolved = shutil.which(pono)
    if resolved is None:
        raise ValueError(f"Pono executable not found: {pono} (enter nix-shell or pass --pono)")
    digest = hashlib.sha256(Path(resolved).read_bytes()).hexdigest()
    try:
        version = subprocess.run([resolved, "--version"], capture_output=True, text=True,
                                 timeout=30).stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        version = None
    return {"path": resolved, "sha256": digest, "version_output": version}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()
