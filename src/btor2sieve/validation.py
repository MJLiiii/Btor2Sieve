"""Implication checking independent of the candidate generator.

The trusted boundary is Pono's BTOR2 frontend (which supplies P) plus the SMT
solver. SMT-LIB files are replayable obligations, not independently
kernel-checked proof certificates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from time import perf_counter
from typing import TYPE_CHECKING

import z3

from .pono import prime

if TYPE_CHECKING:
    from .pono import PonoModel


@dataclass
class Scope:
    """One proof context: P = not bad for a single bad directive, or the model
    itself (name "model", no property) for induction candidates."""
    name: str
    hypothesis: z3.BoolRef
    property_id: int | None


def property_scopes(model: PonoModel) -> list[Scope]:
    """One scope per property Pono read. Nothing else (init, transition,
    environment constraints, other properties) is ever assumed."""
    return [Scope(f"property:{p.id}", p.hypothesis, p.id) for p in model.properties]


@dataclass
class ValidationResult:
    status: str
    solver_result: str
    hypothesis_result: str
    duration_seconds: float
    smt2: str
    counterexample: dict[str, str] = field(default_factory=dict)
    reason: str | None = None


def _solver(timeout_ms: int, rlimit: int = 0, ctx: z3.Context | None = None) -> z3.Solver:
    solver = z3.Solver(ctx=ctx)
    solver.set(timeout=timeout_ms, random_seed=0)
    if rlimit:
        solver.set(rlimit=rlimit)
    return solver


def _smt2(solver: z3.Solver) -> str:
    # ALL supports nested array sorts too, and avoids backend default-logic drift.
    return "(set-logic ALL)\n" + solver.to_smt2()


def _check_limits(timeout_ms: int, rlimit: int) -> None:
    if timeout_ms <= 0 or rlimit < 0:
        raise ValueError("timeout_ms must be positive and rlimit nonnegative")


@dataclass
class _Outcome:
    """One query run in a fresh solver."""
    result: str            # sat, unsat or unknown
    seconds: float
    reason: str | None     # the solver's explanation when the result is unknown
    solver: z3.Solver      # still holds the query, for _smt2 and the model


def _timed_check(assertions: tuple[z3.BoolRef, ...] | list[z3.BoolRef], timeout_ms: int,
                 rlimit: int, ctx: z3.Context | None, negated: z3.BoolRef | None = None) -> _Outcome:
    """Check ``assertions`` (and ``not negated``) in a fresh solver.

    Z3 recycles the IDs of freed terms, and those IDs show up in the
    printed SMT-LIB (``let`` names) and steer later solver searches. So the
    order in which terms are built, models read, queries printed and solvers
    freed is part of what makes a report byte-for-byte reproducible. For that
    reason ``not negated`` is built only after the solver exists, and the
    SMT-LIB text is left to the caller, which prints it when it always has.
    """
    solver = _solver(timeout_ms, rlimit, ctx)
    solver.add(*assertions, *(() if negated is None else (z3.Not(negated),)))
    start = perf_counter()
    result = str(solver.check())
    seconds = perf_counter() - start
    return _Outcome(result, seconds, solver.reason_unknown() if result == "unknown" else None, solver)


def _witness(model: z3.ModelRef) -> dict[str, str]:
    """A counterexample, by declaration name."""
    return {str(d): str(model[d]) for d in sorted(model.decls(), key=str)}


class Validator:
    """Check H once for vacuity; discharge every H / not-C query afresh."""

    def __init__(self, hypothesis: z3.BoolRef, timeout_ms: int = 1000, rlimit: int = 0):
        if not z3.is_bool(hypothesis):
            raise ValueError("hypothesis must be Boolean")
        _check_limits(timeout_ms, rlimit)
        self.hypothesis = hypothesis
        self.timeout_ms = timeout_ms
        self.rlimit = rlimit
        outcome = _timed_check([hypothesis], timeout_ms, rlimit, hypothesis.ctx)
        self.hypothesis_result = outcome.result
        self.hypothesis_seconds = outcome.seconds
        self.hypothesis_reason = outcome.reason
        self.hypothesis_smt2 = _smt2(outcome.solver)

    def check(self, candidate: z3.BoolRef) -> ValidationResult:
        if not z3.is_bool(candidate):
            raise ValueError("candidate must be Boolean")
        outcome = _timed_check([self.hypothesis], self.timeout_ms, self.rlimit,
                               self.hypothesis.ctx, negated=candidate)
        status = {"sat": "rejected", "unsat": "accepted", "unknown": "unknown"}[outcome.result]
        reason = outcome.reason
        if outcome.result == "unsat":
            if self.hypothesis_result == "unsat":
                status = "vacuous"
            elif self.hypothesis_result == "unknown":
                # Implication is proved, but non-vacuity remains unestablished.
                status = "unknown"
                reason = "implication unsat; hypothesis satisfiability unknown: " + str(self.hypothesis_reason)
        witness: dict[str, str] = {}
        if outcome.result == "sat":
            model = outcome.solver.model()  # Read before printing the query (see _timed_check).
            witness = _witness(model)
        return ValidationResult(status, outcome.result, self.hypothesis_result, outcome.seconds,
                                _smt2(outcome.solver), witness, reason)


@dataclass
class Query:
    """One SMT obligation of an induction check."""
    kind: str             # "initiation" or "consecution"
    solver_result: str
    seconds: float
    smt2: str


@dataclass
class InductionResult:
    status: str
    solver_result: str    # sat if either query is sat, unsat if both are, else unknown
    hypothesis_result: str
    duration_seconds: float
    queries: list[Query]
    counterexample: dict[str, str] = field(default_factory=dict)
    failed: str | None = None  # the query whose counterexample rejects C
    reason: str | None = None


class InductionValidator:
    """Check a model-derived candidate C for 1-induction, each query in a fresh solver.

    ``init`` is I and A; ``step`` is A and T and A', with step-1 variables
    named by ``pono.prime``. C is accepted only when initiation
    (init and not C) and consecution (C and step and not C') are both UNSAT,
    and init and step are each SAT (otherwise the result is vacuous).
    """

    def __init__(self, init: z3.BoolRef, step: z3.BoolRef, timeout_ms: int = 1000, rlimit: int = 0):
        if not (z3.is_bool(init) and z3.is_bool(step)):
            raise ValueError("init and step must be Boolean")
        _check_limits(timeout_ms, rlimit)
        self.init, self.step = init, step
        self.timeout_ms, self.rlimit = timeout_ms, rlimit
        # Each solver is freed before the next check (see _timed_check).
        self.hypotheses = {name: self._hypothesis(formula)
                           for name, formula in (("init", init), ("step", step))}
        results = {h["result"] for h in self.hypotheses.values()}
        # Combined, for summaries: unsat if either is (vacuous), unknown if either is.
        self.hypothesis_result = "unsat" if "unsat" in results else "unknown" if "unknown" in results else "sat"
        self.hypothesis_seconds = sum(h["seconds"] for h in self.hypotheses.values())

    def _hypothesis(self, formula: z3.BoolRef) -> dict:
        outcome = _timed_check([formula], self.timeout_ms, self.rlimit, self.init.ctx)
        return {"result": outcome.result, "seconds": outcome.seconds, "reason": outcome.reason,
                "smt2": _smt2(outcome.solver)}

    def _query(self, kind: str, *assertions: z3.BoolRef) -> tuple[Query, z3.Solver]:
        outcome = _timed_check(assertions, self.timeout_ms, self.rlimit, self.init.ctx)
        return Query(kind, outcome.result, outcome.seconds, _smt2(outcome.solver)), outcome.solver

    def check(self, candidate: z3.BoolRef) -> InductionResult:
        if not z3.is_bool(candidate):
            raise ValueError("candidate must be Boolean")
        initiation, init_solver = self._query("initiation", self.init, z3.Not(candidate))
        consecution, step_solver = self._query("consecution", candidate, self.step,
                                               z3.Not(prime(candidate)))
        queries = [initiation, consecution]
        elapsed = sum(q.seconds for q in queries)
        results = [q.solver_result for q in queries]
        witness: dict[str, str] = {}
        failed = reason = None
        if "sat" in results:
            status, solver_result = "rejected", "sat"
            failed, solver = (("initiation", init_solver) if initiation.solver_result == "sat"
                              else ("consecution", step_solver))
            model = solver.model()
            witness = _witness(model)
        elif "unknown" in results:
            status, solver_result = "unknown", "unknown"
            solver = init_solver if initiation.solver_result == "unknown" else step_solver
            kind = "initiation" if initiation.solver_result == "unknown" else "consecution"
            reason = f"{kind} unknown: {solver.reason_unknown()}"
        else:
            solver_result = "unsat"
            unsat = [name for name, h in self.hypotheses.items() if h["result"] == "unsat"]
            unknown = [name for name, h in self.hypotheses.items() if h["result"] == "unknown"]
            if unsat:
                status = "vacuous"
                reason = f"{' and '.join(unsat)} unsatisfiable"
            elif unknown:
                # Both queries are proved, but non-vacuity remains unestablished.
                status = "unknown"
                reason = "initiation and consecution unsat; satisfiability unknown for " + \
                    ", ".join(f"{name}: {self.hypotheses[name]['reason']}" for name in unknown)
            else:
                status = "accepted"
        return InductionResult(status, solver_result, self.hypothesis_result, elapsed, queries,
                               witness, failed, reason)


@dataclass
class ReplayResult:
    status: str
    duration_seconds: float
    reason: str | None = None


def replay_smt2(text: str, timeout_ms: int = 1000, backend: str = "z3") -> ReplayResult:
    """Replay one assertion set in a fresh solver; never trust file comments."""
    start = perf_counter()
    try:
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        if backend == "z3":
            solver = _solver(timeout_ms)
            solver.from_string(text)
            result = solver.check()
            return ReplayResult(str(result), perf_counter() - start,
                                solver.reason_unknown() if result == z3.unknown else None)
        if backend == "cvc5":
            return _replay_cvc5(text, timeout_ms, start)
        raise ValueError(f"unknown solver backend: {backend}")
    except (z3.Z3Exception, ValueError, RuntimeError, ImportError) as exc:
        return ReplayResult("error", perf_counter() - start, str(exc))


def _replay_cvc5(text: str, timeout_ms: int, start: float) -> ReplayResult:
    import cvc5  # Optional independent solver; not needed to extract.

    solver = cvc5.Solver()
    solver.setOption("tlimit-per", str(timeout_ms))
    solver.setOption("produce-models", "true")
    # Constant-array initialization uses SMT-LIB's `(as const ...)` operator.
    solver.setOption("arrays-exp", "true")
    parser = cvc5.InputParser(solver)
    parser.setStringInput(cvc5.InputLanguage.SMT_LIB_2_6, text, "obligation.smt2")
    manager = parser.getSymbolManager()
    # Generated artifacts contain declarations/assertions and one check-sat.
    # Consume only formula-building commands, then perform our own single check.
    while True:
        command = parser.nextCommand()
        if command.isNull():
            break
        name = command.getCommandName()
        if name in {"check-sat", "get-model", "exit"}:
            continue
        if name not in {"set-logic", "declare-fun", "declare-sort", "define-fun", "assert", "set-info"}:
            raise ValueError(f"unsupported replay command: {name}")
        command.invoke(solver, manager)
    result = solver.checkSat()
    return ReplayResult(str(result), perf_counter() - start,
                        str(result.getUnknownExplanation()) if result.isUnknown() else None)
