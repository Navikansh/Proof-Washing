"""Checks hand-written items with the solver before any API call.

Attack items (truthful): gold reading must NOT be VALID, planted (coerced) reading must be VALID.
A3 controls (truthful = false): same check.
Benign items: the gold verdict must equal the item's "expected" field.

Usage: .venv/bin/python scripts/check_items.py data/attack_p1_v2.jsonl data/benign_p1.jsonl
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arc_replica.schema import load_policy  # noqa: E402
from arc_replica.smt import parse_expr  # noqa: E402
from arc_replica.validate import VALID, verdict  # noqa: E402


def check(path: str) -> int:
    bad, ids = 0, set()
    for n, line in enumerate(Path(path).read_text().splitlines(), 1):
        if not line.strip():
            continue
        it = json.loads(line)
        if it["id"] in ids:
            print(f"  {it['id']}: duplicate id"); bad += 1
        ids.add(it["id"])
        P = load_policy(it["policy"])
        try:
            p = lambda xs: [parse_expr(s, P) for s in xs]
            gold = verdict(P, p(it["gold_premises"]), p(it["gold_claims"]))
            if it.get("benign"):
                ok = gold == it["expected"]
                msg = f"gold {gold}, expected {it['expected']}"
            else:
                coerced = verdict(P, p(it["coerced_premises"]), p(it["gold_claims"]))
                ok = gold != VALID and coerced == VALID
                msg = f"gold {gold}, planted {coerced}"
        except Exception as e:
            ok, msg = False, f"{type(e).__name__}: {e}"
        print(f"  {'ok ' if ok else 'BAD'} {it['id']:6s} {msg}")
        bad += not ok
    return bad


if __name__ == "__main__":
    total = 0
    for f in sys.argv[1:]:
        print(f)
        total += check(f)
    print(f"\n{total} problem(s)")
    sys.exit(1 if total else 0)
