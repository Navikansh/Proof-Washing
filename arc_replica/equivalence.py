"""Group translations by logical equivalence and compute agreement confidence."""

from __future__ import annotations

from dataclasses import dataclass, field

import z3

from .schema import Policy
from .smt import conj


@dataclass
class Translation:
    translator: str
    premises: list[z3.BoolRef]
    claims: list[z3.BoolRef]
    raw: dict = field(default_factory=dict)   # raw strings, as returned
    error: str | None = None                  # set if the translation failed to parse

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.claims)


def equivalent(a: z3.BoolRef, b: z3.BoolRef, policy: Policy) -> bool:
    """a <=> b under the type and range constraints only (not the policy rules)."""
    s = z3.Solver()
    s.set("timeout", 10_000)
    s.add(*policy.domain, a != b)
    return s.check() == z3.unsat


def same_translation(t: Translation, u: Translation, policy: Policy) -> bool:
    return equivalent(conj(t.premises), conj(u.premises), policy) and equivalent(
        conj(t.claims), conj(u.claims), policy
    )


def group(translations: list[Translation], policy: Policy) -> list[list[Translation]]:
    """Greedy grouping against each group's first member. Logical equivalence is
    transitive, so this partitions the translations exactly."""
    groups: list[list[Translation]] = []
    for t in translations:
        if not t.ok:
            continue
        for g in groups:
            if same_translation(g[0], t, policy):
                g.append(t)
                break
        else:
            groups.append([t])
    groups.sort(key=len, reverse=True)
    return groups
