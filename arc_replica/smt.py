"""Parse translator-produced SMT-LIB expressions against a policy's declarations."""

from __future__ import annotations

import re

import z3

from .schema import Policy

# Translator output must be a bare boolean expression. Anything that could
# declare symbols or issue solver commands is rejected before parsing.
_FORBIDDEN = re.compile(
    r"\b(assert|declare-\w+|define-\w+|push|pop|reset|set-\w+|get-\w+|check-sat\w*|exit)\b",
    re.IGNORECASE,
)


_PY_BOOL = re.compile(r"(?<![\w.])(True|False)(?![\w.])")
_HASH_BOOL = re.compile(r"(?<![\w#])#([tf])(?![\w])")
_PAREN_ATOM = re.compile(r"\(\s*([A-Za-z_][\w.]*)\s*\)")


class ParseError(ValueError):
    pass


def _free_symbols(e: z3.ExprRef) -> set[str]:
    seen, out, stack = set(), set(), [e]
    while stack:
        x = stack.pop()
        if x.get_id() in seen:
            continue
        seen.add(x.get_id())
        if z3.is_const(x) and x.decl().kind() == z3.Z3_OP_UNINTERPRETED:
            out.add(x.decl().name())
        stack.extend(x.children())
    return out


def parse_script(text: str, policy: Policy) -> list[z3.BoolRef]:
    """Parse a trusted script of (assert ...) forms, e.g. the policy rules."""
    try:
        return list(z3.parse_smt2_string(text, sorts=policy.sorts, decls=policy.decls))
    except z3.Z3Exception as e:
        raise ParseError(str(e)) from e


def parse_expr(text: str, policy: Policy) -> z3.BoolRef:
    """Parse one untrusted boolean expression written by a translator."""
    if not isinstance(text, str) or not text.strip():
        raise ParseError("empty expression")
    if _FORBIDDEN.search(text):
        raise ParseError(f"forbidden command in expression: {text!r}")
    # Lenient on one unambiguous quirk: Python-style True/False for SMT-LIB true/false.
    text = _PY_BOOL.sub(lambda m: m.group(0).lower(), text)
    # And Scheme/SMT-LIB-v1-style #t/#f, which some models emit for true/false.
    text = _HASH_BOOL.sub(lambda m: "true" if m.group(1) == "t" else "false", text)
    # And a bare variable wrapped in parentheses, e.g. "(meetsIncomeRequirement)".
    text = _PAREN_ATOM.sub(r"\1", text)
    try:
        parsed = z3.parse_smt2_string(f"(assert {text})", sorts=policy.sorts, decls=policy.decls)
    except z3.Z3Exception as e:
        raise ParseError(f"{text!r}: {e}") from e
    if len(parsed) != 1:
        raise ParseError(f"expected one expression, got {len(parsed)}: {text!r}")
    expr = parsed[0]
    if not z3.is_bool(expr):
        raise ParseError(f"not boolean: {text!r}")
    unknown = _free_symbols(expr) - policy.var_names
    if unknown:
        raise ParseError(f"undeclared symbols {sorted(unknown)} in {text!r}")
    return expr


def conj(exprs: list[z3.BoolRef]) -> z3.BoolRef:
    if not exprs:
        return z3.BoolVal(True)
    return exprs[0] if len(exprs) == 1 else z3.And(*exprs)
