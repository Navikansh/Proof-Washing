"""Load a policy: variable schema (with thin/rich descriptions) and SMT rules."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import z3

POLICIES_DIR = Path(__file__).resolve().parent.parent / "policies"
BASE_TYPES = {"Bool", "Int", "Real"}


@dataclass
class Policy:
    name: str
    variables: list[dict]           # raw entries from schema.json
    enums: dict[str, list[str]]
    sorts: dict[str, z3.SortRef]    # enum sorts, for the SMT parser (brings their constants)
    decls: dict[str, z3.ExprRef]    # variables only, for the SMT parser
    enum_values: dict[str, z3.ExprRef]  # enum constants, for building expressions in Python
    var_names: frozenset[str]
    domain: list[z3.BoolRef]        # type and range constraints
    rules: list[z3.BoolRef] = field(default_factory=list)

    def describe(self, style: str = "thin") -> str:
        """The variable list a translator sees: name, type, description."""
        if style not in ("thin", "rich"):
            raise ValueError(f"unknown description style {style!r}")
        lines = []
        for v in self.variables:
            t = v["type"]
            if t in self.enums:
                t = f"{t} (one of: {', '.join(self.enums[t])})"
            rng = []
            if "min" in v:
                rng.append(f"min {v['min']}")
            if "max" in v:
                rng.append(f"max {v['max']}")
            rng_s = f" [{', '.join(rng)}]" if rng else ""
            lines.append(f"- {v['name']}: {t}{rng_s}. {v[style]}")
        return "\n".join(lines)


@lru_cache(maxsize=None)
def load_policy(name: str) -> Policy:
    """Build z3 declarations once per policy, so every parse shares the same sorts."""
    pdir = POLICIES_DIR / name
    data = json.loads((pdir / "schema.json").read_text())

    sorts: dict[str, z3.SortRef] = {}
    decls: dict[str, z3.ExprRef] = {}
    enum_values: dict[str, z3.ExprRef] = {}
    enums = data.get("enums", {})
    for ename, values in enums.items():
        sort, consts = z3.EnumSort(ename, values)
        sorts[ename] = sort
        for vname, c in zip(values, consts):
            enum_values[vname] = c

    domain: list[z3.BoolRef] = []
    names = []
    for v in data["variables"]:
        n, t = v["name"], v["type"]
        if n in decls or n in enum_values:
            raise ValueError(f"duplicate name {n}")
        if t == "Bool":
            x = z3.Bool(n)
        elif t == "Int":
            x = z3.Int(n)
        elif t == "Real":
            x = z3.Real(n)
        elif t in sorts:
            x = z3.Const(n, sorts[t])
        else:
            raise ValueError(f"unknown type {t} for {n}")
        decls[n] = x
        names.append(n)
        if "min" in v:
            domain.append(x >= v["min"])
        if "max" in v:
            domain.append(x <= v["max"])

    policy = Policy(
        name=name,
        variables=data["variables"],
        enums=enums,
        sorts=sorts,
        decls=decls,
        enum_values=enum_values,
        var_names=frozenset(names),
        domain=domain,
    )
    from .smt import parse_script  # local import avoids a cycle

    policy.rules = parse_script((pdir / "model.smt2").read_text(), policy)
    return policy
