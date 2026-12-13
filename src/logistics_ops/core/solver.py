"""Deterministic Z3 QF_LIA solver wrapper with assert_and_track()."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import z3

from logistics_ops.models import VerificationVerdict


@dataclass(frozen=True)
class TrackedZ3Result:
    """Immutable outcome of a tracked Z3 assertion check."""

    verdict: VerificationVerdict
    unsat_core: tuple[str, ...]
    diagnostics: str


def evaluate_tracked_constraints(
    tracked_assertions: Sequence[tuple[str, z3.BoolRef]],
    *,
    timeout_ms: int = 500,
) -> TrackedZ3Result:
    """Evaluate named Z3 constraints deterministically via assert_and_track."""
    solver = z3.Solver()
    solver.set("timeout", timeout_ms)
    solver.set("random_seed", 42)
    solver.set("unsat_core", True)

    seen_labels: set[str] = set()
    for label, expr in tracked_assertions:
        if label in seen_labels:
            raise ValueError(f"Duplicate Z3 tracking label: {label}")
        seen_labels.add(label)
        solver.assert_and_track(expr, z3.Bool(label))

    status = solver.check()
    if status == z3.sat:
        return TrackedZ3Result(
            verdict=VerificationVerdict.SAT,
            unsat_core=(),
            diagnostics="All formal domain invariants satisfied.",
        )
    if status == z3.unsat:
        core = tuple(sorted(str(lit) for lit in solver.unsat_core()))
        joined = ", ".join(core) if core else "UNSAT_NO_CORE"
        return TrackedZ3Result(
            verdict=VerificationVerdict.UNSAT,
            unsat_core=core,
            diagnostics=f"Domain gate UNSAT on invariants: {joined}",
        )
    return TrackedZ3Result(
        verdict=VerificationVerdict.UNSAT,
        unsat_core=("Z3_SOLVER_TIMEOUT",),
        diagnostics="Z3 solver returned unknown/timeout.",
    )
