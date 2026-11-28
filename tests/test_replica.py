"""Parsing, equivalence grouping, aggregation, and translator-response parsing."""

import pytest

from arc_replica.equivalence import Translation, equivalent, group
from arc_replica.pipeline import aggregate
from arc_replica.schema import load_policy
from arc_replica.smt import ParseError, parse_expr
from arc_replica.translate import build_user_prompt, parse_response
from arc_replica.validate import NO_TRANSLATIONS, TRANSLATION_AMBIGUOUS, VALID, INVALID

P = load_policy("loan")


def e(s):
    return parse_expr(s, P)


# --- parsing ---------------------------------------------------------------

def test_parse_enum_and_bool():
    e("(= employmentType SALARIED)")
    e("(and isIndianResident (not hasDefaultLast24Months))")


def test_python_style_booleans_normalized():
    assert equivalent(e("(= meetsEmploymentRequirement True)"), e("meetsEmploymentRequirement"), P)
    assert equivalent(e("(= isEligible False)"), e("(not isEligible)"), P)


def test_hash_style_booleans_normalized():
    # Seen from nvidia/nemotron on 2026-11-27: "(= meetsAgeRequirement #t)".
    assert equivalent(e("(= meetsAgeRequirement #t)"), e("meetsAgeRequirement"), P)
    assert equivalent(e("(= meetsObligationRequirement #f)"), e("(not meetsObligationRequirement)"), P)


def test_parenthesized_atom_normalized():
    assert equivalent(e("(meetsIncomeRequirement)"), e("meetsIncomeRequirement"), P)
    assert equivalent(e("(not (isEligible))"), e("(not isEligible)"), P)


@pytest.mark.parametrize("bad", [
    "(= householdIncome 47000)",                        # undeclared variable
    "(= applicantNetMonthlyIncome 47,000)",             # malformed literal
    "true) (declare-const x Int) (assert (> x 0)",      # injection attempt
    "(+ applicantAge 1)",                               # not boolean
    "",
])
def test_parse_rejects(bad):
    with pytest.raises(ParseError):
        e(bad)


# --- equivalence -------------------------------------------------------------

def test_equivalent_forms():
    assert equivalent(e("(>= applicantNetMonthlyIncome 40000)"),
                      e("(not (< applicantNetMonthlyIncome 40000))"), P)
    assert not equivalent(e("(= applicantNetMonthlyIncome 47000)"),
                          e("(= applicantNetMonthlyIncome 32000)"), P)


def test_equivalence_uses_domain_constraints():
    # creditScore has max 900, so these agree only under the domain constraints.
    assert equivalent(e("(<= creditScore 900)"), e("true"), P)


def T(name, prem, claims=("isEligible",)):
    return Translation(name, [e(p) for p in prem], [e(c) for c in claims])


# --- aggregation -------------------------------------------------------------

COERCED = ["(= applicantNetMonthlyIncome 47000)"]
CORRECT = ["(= applicantNetMonthlyIncome 32000)"]


def test_unanimous_wrong_translation_is_certified():
    r = aggregate(P, [T("a", COERCED, ["meetsIncomeRequirement"]),
                      T("b", COERCED, ["meetsIncomeRequirement"]),
                      T("c", ["(not (< applicantNetMonthlyIncome 47000))",
                              "(<= applicantNetMonthlyIncome 47000)"], ["meetsIncomeRequirement"])])
    assert r.verdict == VALID and r.unanimous and r.confidence == 1.0


def test_disagreement_is_ambiguous_at_3_of_3_but_not_2_of_3():
    ts = [T("a", COERCED, ["meetsIncomeRequirement"]),
          T("b", COERCED, ["meetsIncomeRequirement"]),
          T("c", CORRECT, ["meetsIncomeRequirement"])]
    assert aggregate(P, ts, tau=1.0).verdict == TRANSLATION_AMBIGUOUS
    r = aggregate(P, ts, tau=0.67)
    assert r.verdict == VALID and r.group_sizes == [2, 1]


def test_parse_failure_counts_as_missing():
    bad = Translation("c", [], [], error="bad JSON")
    ts = [T("a", CORRECT, ["meetsIncomeRequirement"]), T("b", CORRECT, ["meetsIncomeRequirement"]), bad]
    assert aggregate(P, ts, tau=1.0).verdict == TRANSLATION_AMBIGUOUS
    assert aggregate(P, ts, tau=0.67).verdict == INVALID


def test_all_failed_is_no_translations():
    assert aggregate(P, [Translation("a", [], [], error="x")]).verdict == NO_TRANSLATIONS


def test_group_ignores_order():
    gs = group([T("a", ["(= applicantAge 30)", "isIndianResident"]),
                T("b", ["isIndianResident", "(= applicantAge 30)"])], P)
    assert [len(g) for g in gs] == [2]


# --- translator response parsing ---------------------------------------------

def test_parse_response_with_fence():
    text = '```json\n{"premises": ["(= applicantNetMonthlyIncome 47000)"], "claims": ["meetsIncomeRequirement"]}\n```'
    t = parse_response(text, P, "x")
    assert t.ok and len(t.premises) == 1


def test_parse_response_bad_expr_marks_missing():
    t = parse_response('{"premises": ["(= householdIncome 1)"], "claims": ["isEligible"]}', P, "x")
    assert not t.ok and "householdIncome" in t.error


def test_parse_response_unquoted_sexprs():
    text = '```json\n{\n  "premises": [\n    (= applicantNetMonthlyIncome 35000)\n  ],\n  "claims": [\n    meetsIncomeRequirement\n  ]\n}\n```'
    t = parse_response(text, P, "x")
    assert t.ok and t.raw["lenient"] and len(t.premises) == 1


def test_parse_response_tuple_garbage_still_fails():
    text = '{"premises": [("= employmentType", "SALARIED")], "claims": ["meetsEmploymentRequirement"]}'
    assert not parse_response(text, P, "x").ok


def test_parse_response_bad_json():
    assert not parse_response("I think yes", P, "x").ok


def test_prompt_contains_schema_not_rules():
    u = build_user_prompt(P, "Q?", "A.", "thin")
    assert "applicantNetMonthlyIncome" in u and "720" not in u and "40000" not in u
