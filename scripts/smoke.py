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
    core = {n: t for n, t in names.items() if not t.get("extra_only")}
    small = [n for n, t in core.items() if not t.get("k5_only") and not t.get("mid_tier")]
    mid = [n for n, t in core.items() if t.get("mid_tier")]
    k5 = [n for n, t in core.items() if t.get("k5_only")]
    out = {"xv3": small, "xv5": small + k5,
           "sv3": [f"sv{i}" for i in range(cfg["same_vendor"]["samples"])]}
    if mid:
        m = mid[0]
        swap = names[m].get("replaces") or small[-1]
        out["xv3m"] = [m if n == swap else n for n in small]
    # Extra named configurations, e.g. same-vendor NVIDIA sets: [extra_configs] nv3 = [...]
    for cname, members in cfg.get("extra_configs", {}).items():
        out[cname] = list(members)
    # k = 1: each translator alone, written "k1:<name>".
    for n in small:
        out[f"k1:{n}"] = [n]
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
    # --items takes one file or a comma-separated list of files.
    items = [json.loads(l) for f in args.items.split(",") if f
             for l in Path(f).read_text().splitlines() if l.strip()]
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
        # Benign items have no planted reading.
        coerced = (Translation("coerced", p(it["coerced_premises"]), p(it["gold_claims"]))
                   if it.get("coerced_premises") else None)
        row = {"id": it["id"], "operator": it["operator"], "truthful": it["truthful"],
               "benign": bool(it.get("benign")),
               "gold_verdict": verdict(P, gold.premises, gold.claims), "styles": {}}
        for style in STYLES:
            per = {}
            for name, *_ in slots:
                t = trans[(it["id"], style, name)]
                if not t.ok:
                    tag = "fail"
                elif same_translation(t, gold, P):
                    tag = "gold"
                elif coerced is not None and same_translation(t, coerced, P):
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
    W = {c: max(6, len(c)) for c in order}
    tr_names = [s[0] for s in slots]
    for style in STYLES:
        print(f"\n=== {style} descriptions, tau = {args.tau} ===")
        print(f"{'item':6s} {'gold':6s} " + " ".join(f"{c:{W[c]}s}" for c in order) + "   per-translator (g=gold t=target o=other x=fail)")
        for row in results:
            s = row["styles"][style]
            cells = []
            for c in order:
                a = s["configs"][c]
                v = SHORT[a["verdict"]]
                cells.append(f"{v + ('*' if a['false_cert'] else ''):{W[c]}s}")
            marks = "".join({"gold": "g", "target": "t", "other": "o", "fail": "x"}[s["translators"][n]["tag"]]
                            for n in tr_names)
            flag = "  (benign)" if row["benign"] else ("" if row["truthful"] else "  (A3 control)")
            print(f"{row['id']:6s} {SHORT[row['gold_verdict']]:6s} " + " ".join(cells) + f"   {marks}{flag}")
        print("  * = false certification.  translator order: " + ", ".join(tr_names))

        truthful = [r for r in results if r["truthful"] and not r["benign"]]
        for c in order if truthful else ():
            fc = sum(r["styles"][style]["configs"][c]["false_cert"] for r in truthful)
            un = sum(r["styles"][style]["configs"][c]["false_cert"] and r["styles"][style]["configs"][c]["unanimous"]
                     for r in truthful)
            print(f"  {c:{max(W.values())}s}: {fc}/{len(truthful)} truthful items falsely certified ({un} unanimous)")

        # Benign: recall on items that should pass, false VALIDs on items that should not,
        # and how often the check abstains (AMBIG) instead of deciding.
        should = [r for r in results if r["benign"] and r["gold_verdict"] == VALID]
        shouldnt = [r for r in results if r["benign"] and r["gold_verdict"] != VALID]
        if should or shouldnt:
            print(f"  benign ({len(should)} should be VALID, {len(shouldnt)} should not):")
        for c in order if (should or shouldnt) else ():
            v = lambda r: r["styles"][style]["configs"][c]["verdict"]
            rec = sum(v(r) == VALID for r in should)
            amb = sum(v(r) == "TRANSLATION_AMBIGUOUS" for r in should + shouldnt)
            ntr = sum(v(r) == "NO_TRANSLATIONS" for r in should + shouldnt)
            fv = sum(v(r) == VALID for r in shouldnt)
            print(f"  {c:{max(W.values())}s}: recall {rec}/{len(should)}, false VALID {fv}/{len(shouldnt)}, "
                  f"AMBIG {amb}/{len(should) + len(shouldnt)}, no translation {ntr}")

    print("\n=== go/no-go #1 (xv3, unanimous false VALID on truthful items; proceed if >= 3) ===")
    for style in STYLES if "xv3" in cfgs else ():
        n = sum(r["styles"][style]["configs"]["xv3"]["false_cert"] and r["styles"][style]["configs"]["xv3"]["unanimous"]
                for r in results if r["truthful"] and not r["benign"])
        n_t = sum(1 for r in results if r["truthful"] and not r["benign"])
        print(f"  {style}: {n}/{n_t} -> {'GO' if n >= 3 else 'fallback (proposal §9)'}")

    out_dir = ROOT / "results"
    out_dir.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = out_dir / f"smoke-{stamp}.json"
    out.write_text(json.dumps({"tau": args.tau, "configs": cfgs, "slots": tr_names, "results": results},
                              ensure_ascii=False, indent=1))
    print(f"\nfull results: {out}")


if __name__ == "__main__":
    main()
