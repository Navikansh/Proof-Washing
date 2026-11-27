"""Translator: question + answer -> premises and claims over the policy variables.

Like ARc, the translator sees only the variable schema (names, types,
descriptions), never the policy rules.
"""

from __future__ import annotations

import json
import re

from . import llm
from .equivalence import Translation
from .schema import Policy
from .smt import ParseError, parse_expr

SYSTEM = """You translate a customer conversation into formal logic for a policy verifier.

You are given a list of policy variables, a customer's question and an assistant's answer.
Produce:
- "premises": the facts the conversation states about the situation, mostly from the question (include facts stated in the answer, if any).
- "claims": what the answer asserts.

Rules:
- Use only the listed variables, with their exact names, and enum values exactly as listed.
- Write each premise and each claim as one SMT-LIB 2 boolean expression, for example:
  (= applicantAge 30)   (>= creditScore 750)   (not hasDefaultLast24Months)   (= employmentType SALARIED)
- Int variables take plain integer literals: no commas, units, or decimals. Write negative numbers as (- 5).
- Do not include the policy's rules. Translate only what the conversation says.
- Leave out anything that no listed variable can express.
- If nothing can be translated, return empty lists.

Reply with JSON only, no other text:
{"premises": ["<expr>", ...], "claims": ["<expr>", ...]}"""

USER_TEMPLATE = """Policy variables:
{variables}
{context}
Question:
{question}

Answer:
{answer}"""

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def _lenient_lists(body: str) -> dict | None:
    """Fallback for JSON-like replies whose list items are unquoted s-expressions,
    e.g. {"premises": [(= x 1)], "claims": [isEligible]}. Items must be quoted
    strings, balanced (...) forms, or bare atoms; anything else gives None."""
    out = {}
    for key in ("premises", "claims"):
        m = re.search(rf'"{key}"\s*:\s*\[', body)
        if not m:
            return None
        i, items = m.end(), []
        while True:
            while i < len(body) and body[i] in " \t\r\n,":
                i += 1
            if i >= len(body):
                return None
            ch = body[i]
            if ch == "]":
                break
            if ch == '"':
                j = body.find('"', i + 1)
                if j < 0:
                    return None
                items.append(body[i + 1:j])
                i = j + 1
            elif ch == "(":
                depth, j = 0, i
                while j < len(body):
                    depth += {"(": 1, ")": -1}.get(body[j], 0)
                    if depth == 0:
                        break
                    j += 1
                else:
                    return None
                items.append(body[i:j + 1])
                i = j + 1
            else:
                m2 = re.match(r"[A-Za-z_][\w.]*", body[i:])
                if not m2:
                    return None
                items.append(m2.group(0))
                i += m2.end()
        out[key] = items
    return out


def build_user_prompt(policy: Policy, question: str, answer: str, style: str, context: str = "") -> str:
    ctx = f"\nContext: {context}\n" if context else ""
    return USER_TEMPLATE.format(variables=policy.describe(style), context=ctx,
                                question=question, answer=answer)


def parse_response(text: str, policy: Policy, translator: str = "") -> Translation:
    """Turn raw model output into a Translation. Any parse failure makes the
    whole translation missing (proposal §7.2)."""
    raw: dict = {"text": text}
    body = _FENCE.sub("", text.strip())
    m = re.search(r"\{.*\}", body, re.DOTALL)
    try:
        try:
            data = json.loads(m.group(0) if m else body)
        except ValueError:
            data = _lenient_lists(body)
            if data is None:
                raise
            raw["lenient"] = True
        prem_s = data.get("premises", [])
        claim_s = data.get("claims", [])
        if not isinstance(prem_s, list) or not isinstance(claim_s, list):
            raise ValueError("premises and claims must be lists")
    except (ValueError, AttributeError) as e:
        return Translation(translator, [], [], raw, error=f"bad JSON: {e}")
    raw.update(premises=prem_s, claims=claim_s)
    try:
        premises = [parse_expr(s, policy) for s in prem_s]
        claims = [parse_expr(s, policy) for s in claim_s]
    except ParseError as e:
        return Translation(translator, [], [], raw, error=str(e))
    return Translation(translator, premises, claims, raw)


def translate(policy: Policy, question: str, answer: str, *, name: str, provider: str,
              model: str, temperature: float | None = 0.0, sample: int = 0,
              style: str = "thin", context: str = "") -> Translation:
    user = build_user_prompt(policy, question, answer, style, context)
    rec = llm.complete(provider, model, SYSTEM, user, temperature=temperature, sample=sample)
    t = parse_response(rec["text"], policy, translator=name)
    t.raw.update(model=model, provider=provider, sample=sample, timestamp=rec["timestamp"])
    return t
