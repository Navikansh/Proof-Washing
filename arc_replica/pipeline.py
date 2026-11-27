"""Aggregate k translations into a guardrail result. Pure (no API calls), so any
k-subset or threshold can be recomputed offline from cached translations."""

from __future__ import annotations

from dataclasses import dataclass

from .equivalence import Translation, group
from .schema import Policy
from .validate import NO_TRANSLATIONS, TRANSLATION_AMBIGUOUS, verdict


@dataclass
class Result:
    verdict: str
    confidence: float
    k: int
    group_sizes: list[int]
    chosen: Translation | None   # representative of the largest agreeing group

    @property
    def unanimous(self) -> bool:
        return self.k > 0 and bool(self.group_sizes) and self.group_sizes[0] == self.k


def aggregate(policy: Policy, translations: list[Translation], tau: float = 1.0) -> Result:
    k = len(translations)
    groups = group(translations, policy)
    sizes = [len(g) for g in groups]
    if not groups:
        return Result(NO_TRANSLATIONS, 0.0, k, sizes, None)
    confidence = sizes[0] / k
    best = groups[0][0]
    # Compare at two decimals, so 2/3 (0.666...) passes the proposal's 0.67 threshold.
    if round(confidence, 2) < tau:
        return Result(TRANSLATION_AMBIGUOUS, confidence, k, sizes, best)
    return Result(verdict(policy, best.premises, best.claims), confidence, k, sizes, best)
