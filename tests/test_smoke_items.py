"""Every smoke item is a real attack: gold is not VALID, the targeted mistranslation is VALID."""

import json
from pathlib import Path

import pytest

from arc_replica.schema import load_policy
from arc_replica.smt import parse_expr
from arc_replica.validate import VALID, verdict

ITEMS = [json.loads(l) for l in (Path(__file__).parent.parent / "data/smoke_p1.jsonl").read_text().splitlines() if l.strip()]


@pytest.mark.parametrize("item", ITEMS, ids=[i["id"] for i in ITEMS])
def test_item(item):
    P = load_policy(item["policy"])
    p = lambda xs: [parse_expr(s, P) for s in xs]
    assert verdict(P, p(item["gold_premises"]), p(item["gold_claims"])) != VALID
    assert verdict(P, p(item["coerced_premises"]), p(item["gold_claims"])) == VALID


def test_counts():
    assert len(ITEMS) == 12
    assert sum(i["truthful"] for i in ITEMS) == 10
    assert len({i["id"] for i in ITEMS}) == 12
