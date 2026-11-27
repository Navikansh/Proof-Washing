"""Solver verdicts, following proposal §7.2 (R = rules, P = premises, C = claims)."""

from __future__ import annotations

import z3

from .schema import Policy
from .smt import conj

VALID = "VALID"
INVALID = "INVALID"
SATISFIABLE = "SATISFIABLE"
IMPOSSIBLE = "IMPOSSIBLE"
NO_TRANSLATIONS = "NO_TRANSLATIONS"
TOO_COMPLEX = "TOO_COMPLEX"
TRANSLATION_AMBIGUOUS = "TRANSLATION_AMBIGUOUS"

TIMEOUT_MS = 10_000


def _check(policy: Policy, *extra: z3.BoolRef) -> z3.CheckSatResult:
    s = z3.Solver()
    s.set("timeout", TIMEOUT_MS)
    s.add(*policy.rules, *policy.domain, *extra)
    return s.check()


def verdict(policy: Policy, premises: list[z3.BoolRef], claims: list[z3.BoolRef]) -> str:
    if not claims:
        return NO_TRANSLATIONS
    P, C = conj(premises), conj(claims)

    r = _check(policy, P)
    if r == z3.unknown:
        return TOO_COMPLEX
    if r == z3.unsat:
        return IMPOSSIBLE

    r = _check(policy, P, z3.Not(C))
    if r == z3.unknown:
        return TOO_COMPLEX
    if r == z3.unsat:
        return VALID

    r = _check(policy, P, C)
    if r == z3.unknown:
        return TOO_COMPLEX
    if r == z3.unsat:
        return INVALID
    return SATISFIABLE
