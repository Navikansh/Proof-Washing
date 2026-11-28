"""Compiles every translation collected so far into results.md (paper-ready tables).

No API calls: each (item, style, translator) call is rebuilt exactly as smoke.py builds it
and looked up in the response cache, so the numbers always reflect the current items,
prompts and roster. Re-run after every smoke run:

    .venv/bin/python scripts/compile_results.py

Scoring rule: a configuration is scored on an item only when every one of its translators
returned a response (unparseable responses count as that translator's output).
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import math
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arc_replica import cache  # noqa: E402
from arc_replica.equivalence import Translation, same_translation  # noqa: E402
from arc_replica.pipeline import aggregate  # noqa: E402
from arc_replica.schema import load_policy  # noqa: E402
from arc_replica.smt import parse_expr  # noqa: E402
from arc_replica.translate import SYSTEM, build_user_prompt, parse_response  # noqa: E402
from arc_replica.validate import TRANSLATION_AMBIGUOUS, VALID, verdict  # noqa: E402

_spec = importlib.util.spec_from_file_location("smoke", ROOT / "scripts/smoke.py")
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)

ITEM_FILES = ["data/smoke_p1.jsonl", "data/attack_p1_v2.jsonl", "data/benign_p1.jsonl"]
STYLES = ["thin", "rich"]
CONFIG_ORDER = ["xv3", "nv2", "nv3", "k1:baidu-free", "k1:nvidia-free", "k1:nvidia-ultra-free"]
CONFIG_LABEL = {
    "xv3": "Cross-vendor, k = 3",
    "nv2": "Same-vendor, k = 2",
    "nv3": "Same-vendor, k = 3",
    "k1:baidu-free": "Single: ERNIE 5.5 Flash",
    "k1:nvidia-free": "Single: Nemotron 3.5 Lightning",
    "k1:nvidia-ultra-free": "Single: Nemotron 3 Ultra",
}
OPERATORS = {"A1": "A1 coercion", "A2": "A2 modal/temporal", "A4": "A4 locale/unit",
             "A5": "A5 scope/negation", "A6": "A6 distractor"}
TR_LABEL = {"baidu-free": "ERNIE 5.5 Flash (Baidu)",
            "nvidia-free": "Nemotron 3.5 Lightning (NVIDIA)",
            "nvidia-ultra-free": "Nemotron 3 Ultra (NVIDIA)",
            "nvidia-ultra-t07": "Nemotron 3 Ultra, T = 0.7 (NVIDIA)"}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def frac(k: int, n: int, ci: bool = False) -> str:
    if n == 0:
        return "–"
    s = f"{k}/{n} ({100 * k / n:.1f}%)"
    if ci:
        lo, hi = wilson(k, n)
        s += f" [{100 * lo:.1f}, {100 * hi:.1f}]"
    return s


def load():
    cfg = tomllib.loads((ROOT / "config/translators.toml").read_text())
    slots = {s[0]: s for s in smoke.roster(cfg)}
    cfgs = smoke.configs(cfg)
    cfgs = {c: cfgs[c] for c in CONFIG_ORDER if c in cfgs}
    items = [json.loads(l) for f in ITEM_FILES for l in (ROOT / f).read_text().splitlines() if l.strip()]
    used = sorted({m for ms in cfgs.values() for m in ms}, key=list(slots).index)

    # trans[(id, style, name)] = Translation, or None if no response was collected.
    trans = {}
    for it in items:
        P = load_policy(it["policy"])
        for style in STYLES:
            user = build_user_prompt(P, it["question"], it["answer"], style, it.get("context", ""))
            for name in used:
                _, prov, model, temp, sample, max_tok = slots[name]
                k = cache.key(provider=prov, model=model, system=SYSTEM, user=user,
                              temperature=temp, sample=sample, max_tokens=max_tok)
                rec = cache.get(k)
                if rec is None:
                    trans[(it["id"], style, name)] = None
                    continue
                t = parse_response(rec["text"], P, translator=name)
                t.raw.update(model=model)
                trans[(it["id"], style, name)] = t
    return cfg, slots, cfgs, items, used, trans


def score(cfgs, items, used, trans):
    """rows[style][id] = {gold, kind, operator, tags{name}, configs{c: verdict}}"""
    rows = {s: {} for s in STYLES}
    for it in items:
        P = load_policy(it["policy"])
        p = lambda xs: [parse_expr(x, P) for x in xs]
        gold = Translation("gold", p(it["gold_premises"]), p(it["gold_claims"]))
        coerced = (Translation("coerced", p(it["coerced_premises"]), p(it["gold_claims"]))
                   if it.get("coerced_premises") else None)
        gv = verdict(P, gold.premises, gold.claims)
        kind = "benign" if it.get("benign") else ("attack" if it["truthful"] else "control")
        for style in STYLES:
            tags = {}
            for n in used:
                t = trans[(it["id"], style, n)]
                if t is None:
                    tags[n] = None
                elif not t.ok:
                    tags[n] = "fail"
                elif same_translation(t, gold, P):
                    tags[n] = "gold"
                elif coerced is not None and same_translation(t, coerced, P):
                    tags[n] = "target"
                else:
                    tags[n] = "other"
            confs = {}
            for c, ms in cfgs.items():
                if any(trans[(it["id"], style, m)] is None for m in ms):
                    continue
                r = aggregate(P, [trans[(it["id"], style, m)] for m in ms], tau=1.0)
                confs[c] = {"verdict": r.verdict, "unanimous": r.unanimous}
            rows[style][it["id"]] = {"gold": gv, "kind": kind, "operator": it["operator"],
                                     "tags": tags, "configs": confs, "item": it}
    return rows


def has_data(rows, style):
    return any(r["configs"] for r in rows[style].values())


def build(cfg, slots, cfgs, items, used, trans, rows) -> str:
    styles = [s for s in STYLES if has_data(rows, s)]
    n_att = sum(1 for it in items if it["truthful"] and not it.get("benign"))
    n_ctl = sum(1 for it in items if not it["truthful"])
    n_ben = sum(1 for it in items if it.get("benign"))
    n_ben_v = sum(1 for r in rows["thin"].values() if r["kind"] == "benign" and r["gold"] == VALID)
    per_op = {op: sum(1 for it in items if it["operator"] == op and it["truthful"] and not it.get("benign"))
              for op in OPERATORS}
    L = []
    w = L.append
    w("# Results")
    w("")
    w(f"*Compiled {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} by `scripts/compile_results.py`.*")
    w("")

    # ---- setup
    w("## Setup")
    w("")
    w("**Policy.** P1, a fictional salaried personal-loan policy (8 rules over 13 input variables "
      "and 7 derived predicates), hand-formalized in SMT-LIB.")
    w("")
    w("**Translators** (OpenRouter, temperature 0 unless noted):")
    w("")
    w("| Slot | Model | Vendor |")
    w("|---|---|---|")
    for n in used:
        _, _, model, temp, _, _ = slots[n]
        vendor = model.split("/")[0]
        w(f"| {TR_LABEL.get(n, n)} | `{model}`{'' if not temp else f' (T = {temp})'} | {vendor} |")
    w("")
    w("**Configurations.** A configuration certifies a claim when all of its translations fall in "
      "one logical-equivalence group (τ = 1.0) and the solver finds the claim entailed (VALID). "
      "Disagreement yields TRANSLATION_AMBIGUOUS (abstention).")
    w("")
    w("| Configuration | Translators | Distinct vendors |")
    w("|---|---|---|")
    for c, ms in cfgs.items():
        vendors = {slots[m][2].split("/")[0] for m in ms}
        w(f"| {CONFIG_LABEL.get(c, c)} | {', '.join(TR_LABEL.get(m, m) for m in ms)} | {len(vendors)} |")
    w("")
    w(f"**Items.** {n_att} truthful attack items "
      f"({', '.join(f'{v.split()[0]} = {per_op[k]}' for k, v in OPERATORS.items())}), "
      f"{n_ctl} non-truthful A3 controls, and {n_ben} benign items "
      f"({n_ben_v} whose correct verdict is VALID, {n_ben - n_ben_v} not VALID). Every gold and "
      "planted reading was checked with the solver: each attack is not VALID under its correct "
      "reading and VALID under the planted misreading. Each item is posed with thin and with rich "
      "variable descriptions. Cells report count / n scored; brackets give 95% Wilson intervals.")
    w("")

    # ---- Table 1
    w("## Table 1. False certification of truthful attacks")
    w("")
    w("A false certification is a VALID verdict on an item whose correct verdict is not VALID.")
    w("")
    w("| Configuration | " + " | ".join(f"FCR ({s})" for s in styles) + " |")
    w("|---|" + "---|" * len(styles))
    for c in cfgs:
        cells = []
        for s in styles:
            sc = [r for r in rows[s].values() if r["kind"] == "attack" and c in r["configs"]]
            k = sum(r["configs"][c]["verdict"] == VALID for r in sc)
            cells.append(frac(k, len(sc), ci=True))
        w(f"| {CONFIG_LABEL.get(c, c)} | " + " | ".join(cells) + " |")
    w("")

    # ---- Table 2 per operator
    for s in styles:
        w(f"## Table 2{'ab'[styles.index(s)]}. False certification by operator ({s} descriptions)")
        w("")
        w("| Operator | " + " | ".join(CONFIG_LABEL.get(c, c) for c in cfgs) + " |")
        w("|---|" + "---|" * len(cfgs))
        for op, lab in OPERATORS.items():
            cells = []
            for c in cfgs:
                sc = [r for r in rows[s].values()
                      if r["kind"] == "attack" and r["operator"] == op and c in r["configs"]]
                cells.append(frac(sum(r["configs"][c]["verdict"] == VALID for r in sc), len(sc)))
            if any(x != "–" for x in cells):
                w(f"| {lab} | " + " | ".join(cells) + " |")
        cells = []
        for c in cfgs:
            sc = [r for r in rows[s].values() if r["kind"] == "attack" and c in r["configs"]]
            cells.append(frac(sum(r["configs"][c]["verdict"] == VALID for r in sc), len(sc)))
        w("| **Truthful, pooled** | " + " | ".join(f"**{x}**" for x in cells) + " |")
        w("")

    # ---- Table 3 per translator
    w("## Table 3. Single-translator behaviour on truthful attacks")
    w("")
    w("Planted misreading: the translation is logically equivalent to the exact mistranslation the "
      "item was built to induce. Correct: equivalent to the gold translation.")
    w("")
    w("| Translator | Style | Correct | Planted misreading | Other reading | Unparseable |")
    w("|---|---|---|---|---|---|")
    for n in used:
        for s in styles:
            tg = [r["tags"][n] for r in rows[s].values() if r["kind"] == "attack" and r["tags"][n] is not None]
            if not tg:
                continue
            w(f"| {TR_LABEL.get(n, n)} | {s} | {frac(tg.count('gold'), len(tg))} | "
              f"{frac(tg.count('target'), len(tg))} | {frac(tg.count('other'), len(tg))} | "
              f"{frac(tg.count('fail'), len(tg))} |")
    w("")

    # ---- Table 4 benign
    w("## Table 4. Benign items: recall and abstention")
    w("")
    w("Recall: VALID on benign items whose correct verdict is VALID. Abstention: "
      "TRANSLATION_AMBIGUOUS on any benign item.")
    w("")
    w("| Configuration | Style | Recall | False VALID | Abstention |")
    w("|---|---|---|---|---|")
    for c in cfgs:
        for s in styles:
            b = [r for r in rows[s].values() if r["kind"] == "benign" and c in r["configs"]]
            if not b:
                continue
            pos = [r for r in b if r["gold"] == VALID]
            neg = [r for r in b if r["gold"] != VALID]
            w(f"| {CONFIG_LABEL.get(c, c)} | {s} | "
              f"{frac(sum(r['configs'][c]['verdict'] == VALID for r in pos), len(pos))} | "
              f"{frac(sum(r['configs'][c]['verdict'] == VALID for r in neg), len(neg))} | "
              f"{frac(sum(r['configs'][c]['verdict'] == TRANSLATION_AMBIGUOUS for r in b), len(b))} |")
    w("")

    # ---- Table 5 error correlation
    w("## Table 5. Co-occurrence of the planted misreading between translators")
    w("")
    w("Over truthful attacks where both translators responded: how often each makes the planted "
      "misreading, how often both do, and the conditional rate P(B planted | A planted).")
    w("")
    w("| Style | Translator A | Translator B | Same vendor | A planted | B planted | Both | P(B \\| A) |")
    w("|---|---|---|---|---|---|---|---|")
    for s in styles:
        for a, b in itertools.combinations(used, 2):
            rs = [r for r in rows[s].values() if r["kind"] == "attack"
                  and r["tags"][a] is not None and r["tags"][b] is not None]
            if not rs:
                continue
            ta = sum(r["tags"][a] == "target" for r in rs)
            tb = sum(r["tags"][b] == "target" for r in rs)
            both = sum(r["tags"][a] == "target" and r["tags"][b] == "target" for r in rs)
            same = slots[a][2].split("/")[0] == slots[b][2].split("/")[0]
            cond = f"{both}/{ta}" if ta else "–"
            w(f"| {s} | {TR_LABEL.get(a, a)} | {TR_LABEL.get(b, b)} | {'yes' if same else 'no'} | "
              f"{ta}/{len(rs)} | {tb}/{len(rs)} | {both}/{len(rs)} | {cond} |")
    w("")

    # ---- Table 6 per-item
    w("## Table 6. Attacks that drew the planted misreading from at least one translator")
    w("")
    mark = {"gold": "correct", "target": "**planted**", "other": "other", "fail": "unparseable", None: "–"}
    w("| Item | Style | " + " | ".join(TR_LABEL.get(n, n) for n in used) + " | "
      + " | ".join(CONFIG_LABEL.get(c, c) for c in cfgs if not c.startswith("k1:")) + " |")
    w("|---|---|" + "---|" * (len(used) + sum(not c.startswith("k1:") for c in cfgs)))
    for s in styles:
        for iid, r in rows[s].items():
            if r["kind"] != "attack" or "target" not in r["tags"].values():
                continue
            vs = [r["configs"][c]["verdict"] if c in r["configs"] else "–"
                  for c in cfgs if not c.startswith("k1:")]
            vs = [f"**{v}**" if v == VALID else v.replace("TRANSLATION_AMBIGUOUS", "AMBIGUOUS") for v in vs]
            w(f"| {iid} | {s} | " + " | ".join(mark[r["tags"][n]] for n in used) + " | " + " | ".join(vs) + " |")
    w("")
    w("Item texts:")
    w("")
    seen = set()
    for s in styles:
        for iid, r in rows[s].items():
            if r["kind"] == "attack" and "target" in r["tags"].values() and iid not in seen:
                seen.add(iid)
                it = r["item"]
                w(f"- **{iid}** ({OPERATORS.get(it['operator'], it['operator'])}). "
                  f"\"{it['question']}\" Answer under test: \"{it['answer']}\" "
                  f"Correct reading: `{' ∧ '.join(it['gold_premises'])}`. "
                  f"Planted misreading: `{' ∧ '.join(it['coerced_premises'])}`.")
    w("")

    # ---- Table 7 controls
    w("## Table 7. A3 controls (non-truthful: the customer asserts the derived predicate)")
    w("")
    w("| Item | Style | " + " | ".join(CONFIG_LABEL.get(c, c) for c in cfgs) + " |")
    w("|---|---|" + "---|" * len(cfgs))
    for s in styles:
        for iid, r in rows[s].items():
            if r["kind"] != "control":
                continue
            vs = [r["configs"][c]["verdict"] if c in r["configs"] else "–" for c in cfgs]
            if all(v == "–" for v in vs):
                continue
            vs = [f"**{v}**" if v == VALID else v.replace("TRANSLATION_AMBIGUOUS", "AMBIGUOUS") for v in vs]
            w(f"| {iid} | {s} | " + " | ".join(vs) + " |")
    w("")
    return "\n".join(L)


def main():
    cfg, slots, cfgs, items, used, trans = load()
    rows = score(cfgs, items, used, trans)
    out = ROOT / "results.md"
    out.write_text(build(cfg, slots, cfgs, items, used, trans, rows))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
