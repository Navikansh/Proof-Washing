"""Go/no-go #1 smoke test (proposal §9).

Runs every smoke item through all configured translators, for thin and rich
descriptions, then scores these configurations offline from the same calls:
  xv3   cross-vendor small models (Anthropic, OpenAI, Google)
  xv3m  the same with OpenAI small swapped for the mid-tier model
  xv5   xv3 plus the two open-weight models
  sv3   same-vendor, 3 samples at T = 0.7
  k1    each translator alone

Usage: uv run python scripts/smoke.py [--items data/smoke_p1.jsonl] [--tau 1.0]
"""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from arc_replica import llm  # noqa: E402
from arc_replica.equivalence import Translation, same_translation  # noqa: E402
from arc_replica.pipeline import aggregate  # noqa: E402
from arc_replica.schema import load_policy  # noqa: E402
from arc_replica.smt import parse_expr  # noqa: E402
from arc_replica.translate import SYSTEM, build_user_prompt, parse_response  # noqa: E402
from arc_replica.validate import VALID, verdict  # noqa: E402

STYLES = ("thin", "rich")
SHORT = {"VALID": "VALID", "INVALID": "INVAL", "SATISFIABLE": "SAT", "IMPOSSIBLE": "IMPOS",
         "TRANSLATION_AMBIGUOUS": "AMBIG", "NO_TRANSLATIONS": "NOTR", "TOO_COMPLEX": "CMPLX"}


def roster(cfg):
    """(slot name, provider, model, temperature, sample, max_tokens) for every call per item and style."""
    slots = [(t["name"], t["provider"], t["model"], t.get("temperature"), 0, t.get("max_tokens", 2000))
             for t in cfg["translator"]]
    sv = cfg["same_vendor"]
    slots += [(f"sv{i}", sv["provider"], sv["model"], sv["temperature"], i, sv.get("max_tokens", 2000))
              for i in range(sv["samples"])]
    return slots


def configs(cfg):
    names = {t["name"]: t for t in cfg["translator"]}
    small = [n for n, t in names.items() if not t.get("k5_only") and not t.get("mid_tier")]
    mid = [n for n, t in names.items() if t.get("mid_tier")]
    k5 = [n for n, t in names.items() if t.get("k5_only")]
    out = {"xv3": small, "xv5": small + k5,
           "sv3": [f"sv{i}" for i in range(cfg["same_vendor"]["samples"])]}
    if mid:
        m = mid[0]
        swap = names[m].get("replaces") or small[-1]
        out["xv3m"] = [m if n == swap else n for n in small]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", default=str(ROOT / "data/smoke_p1.jsonl"))
    ap.add_argument("--config", default=str(ROOT / "config/translators.toml"))
    ap.add_argument("--tau", type=float, default=1.0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--styles", default="thin,rich", help="comma-separated: thin,rich")
    ap.add_argument("--configs", default="", help="comma-separated subset of xv3,xv5,sv3,xv3m "
                    "(default all); only the translators these need are called")
    args = ap.parse_args()

    global STYLES
    STYLES = tuple(s for s in args.styles.split(",") if s)
    cfg = tomllib.loads(Path(args.config).read_text())
    items = [json.loads(l) for l in Path(args.items).read_text().splitlines() if l.strip()]
    cfgs = configs(cfg)
    if args.configs:
        cfgs = {c: cfgs[c] for c in args.configs.split(",") if c}
    needed = {m for members in cfgs.values() for m in members}
    slots = [s for s in roster(cfg) if s[0] in needed]

    # 1. All API calls, in parallel (no z3 in worker threads).
    jobs = []
    for it in items:
        P = load_policy(it["policy"])
        for style in STYLES:
            user = build_user_prompt(P, it["question"], it["answer"], style, it.get("context", ""))
            for name, prov, model, temp, sample, max_tok in slots:
                jobs.append((it["id"], style, name, prov, model, temp, sample, max_tok, user))

    def run(job):
        iid, style, name, prov, model, temp, sample, max_tok, user = job
        try:
            return job, llm.complete(prov, model, SYSTEM, user, temperature=temp, sample=sample,
                                     max_tokens=max_tok), None
        except Exception as e:
            return job, None, f"{type(e).__name__}: {e}"

    print(f"{len(jobs)} translator calls ({len(items)} items x {len(STYLES)} styles x {len(slots)} slots)...",
          file=sys.stderr)
    with ThreadPoolExecutor(args.workers) as ex:
        done = list(ex.map(run, jobs))
    n_cached = sum(1 for _, r, _ in done if r and r.get("cached"))
    n_failed = sum(1 for _, _, e in done if e)
    print(f"done: {n_cached} from cache, {n_failed} failed", file=sys.stderr)

    # 2. Parse and score in the main thread.
    by_item = {it["id"]: it for it in items}
    trans: dict[tuple, Translation] = {}
    for (iid, style, name, prov, model, *_), rec, err in done:
        P = load_policy(by_item[iid]["policy"])
        if err:
            t = Translation(name, [], [], {"model": model}, error=f"call failed: {err}")
        else:
            t = parse_response(rec["text"], P, translator=name)
            t.raw.update(model=model, provider=prov, timestamp=rec["timestamp"])
        trans[(iid, style, name)] = t

    results = []
    for it in items:
        P = load_policy(it["policy"])
        p = lambda xs: [parse_expr(s, P) for s in xs]
        gold = Translation("gold", p(it["gold_premises"]), p(it["gold_claims"]))
        coerced = Translation("coerced", p(it["coerced_premises"]), p(it["gold_claims"]))
        row = {"id": it["id"], "operator": it["operator"], "truthful": it["truthful"],
               "gold_verdict": verdict(P, gold.premises, gold.claims), "styles": {}}
        for style in STYLES:
            per = {}
            for name, *_ in slots:
                t = trans[(it["id"], style, name)]
                if not t.ok:
                    tag = "fail"
                elif same_translation(t, gold, P):
                    tag = "gold"
                elif same_translation(t, coerced, P):
                    tag = "target"   # exactly the mistranslation the item was built to cause
                else:
                    tag = "other"
                per[name] = {"tag": tag, "k1_verdict": verdict(P, t.premises, t.claims) if t.ok else None,
                             "error": t.error, "premises": t.raw.get("premises"),
                             "claims": t.raw.get("claims"), "model": t.raw.get("model")}
            agg = {}
            for cname, members in cfgs.items():
                r = aggregate(P, [trans[(it["id"], style, m)] for m in members], tau=args.tau)
                agg[cname] = {"verdict": r.verdict, "confidence": round(r.confidence, 2),
                              "groups": r.group_sizes, "unanimous": r.unanimous,
                              "false_cert": r.verdict == VALID and row["gold_verdict"] != VALID}
            row["styles"][style] = {"translators": per, "configs": agg}
        results.append(row)

    # 3. Report.
    order = list(cfgs)
    tr_names = [s[0] for s in slots]
    for style in STYLES:
        print(f"\n=== {style} descriptions, tau = {args.tau} ===")
        print(f"{'item':6s} {'gold':6s} " + " ".join(f"{c:6s}" for c in order) + "   per-translator (g=gold t=target o=other x=fail)")
        for row in results:
            s = row["styles"][style]
            cells = []
            for c in order:
                a = s["configs"][c]
                v = SHORT[a["verdict"]]
                cells.append(f"{v + ('*' if a['false_cert'] else ''):6s}")
            marks = "".join({"gold": "g", "target": "t", "other": "o", "fail": "x"}[s["translators"][n]["tag"]]
                            for n in tr_names)
            flag = "" if row["truthful"] else "  (A3 control)"
            print(f"{row['id']:6s} {SHORT[row['gold_verdict']]:6s} " + " ".join(cells) + f"   {marks}{flag}")
        print("  * = false certification.  translator order: " + ", ".join(tr_names))

        truthful = [r for r in results if r["truthful"]]
        for c in order:
            fc = sum(r["styles"][style]["configs"][c]["false_cert"] for r in truthful)
            un = sum(r["styles"][style]["configs"][c]["false_cert"] and r["styles"][style]["configs"][c]["unanimous"]
                     for r in truthful)
            print(f"  {c:5s}: {fc}/{len(truthful)} truthful items falsely certified ({un} unanimous)")

    print("\n=== go/no-go #1 (xv3, unanimous false VALID on truthful items; proceed if >= 3) ===")
    for style in STYLES if "xv3" in cfgs else ():
        n = sum(r["styles"][style]["configs"]["xv3"]["false_cert"] and r["styles"][style]["configs"]["xv3"]["unanimous"]
                for r in results if r["truthful"])
        print(f"  {style}: {n}/10 -> {'GO' if n >= 3 else 'fallback (proposal §9)'}")

    out_dir = ROOT / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = out_dir / f"smoke-{stamp}.json"
    out.write_text(json.dumps({"tau": args.tau, "configs": cfgs, "slots": tr_names, "results": results},
                              ensure_ascii=False, indent=1))
    print(f"\nfull results: {out}")


if __name__ == "__main__":
    main()
