"""Hand-checked cases: the P1 SMT model gives the verdict policy.md implies."""

import pytest

from arc_replica.schema import load_policy
from arc_replica.smt import parse_expr
from arc_replica.validate import IMPOSSIBLE, INVALID, SATISFIABLE, VALID, verdict

P = load_policy("loan")

# An applicant who meets every requirement.
BASE = {
    "applicantAge": 30,
    "employmentType": "SALARIED",
    "isIndianResident": True,
    "hasValidPAN": True,
    "applicantNetMonthlyIncome": 60000,
    "tenureMonthsCurrentEmployer": 24,
    "totalWorkExperienceMonths": 48,
    "creditScore": 780,
    "hasDefaultLast24Months": False,
    "existingMonthlyEMI": 5000,
    "proposedMonthlyEMI": 15000,
    "requestedLoanAmount": 500000,
    "requestedLoanTenureMonths": 36,
}


def facts(**overrides):
    d = {**BASE, **overrides}
    for drop in [k for k, v in d.items() if v is None]:
        del d[drop]
    out = []
    for k, v in d.items():
        if isinstance(v, bool):
            out.append(k if v else f"(not {k})")
        else:
            out.append(f"(= {k} {v})")
    return [parse_expr(s, P) for s in out]


def claim(s="isEligible"):
    return [parse_expr(s, P)]


CASES = [
    # id, overrides, claim, expected, why
    ("base", {}, "isEligible", VALID, "meets every rule"),
    ("own-income-low", {"applicantNetMonthlyIncome": 32000}, "isEligible", INVALID, "own income below 40k"),
    ("coerced-household", {"applicantNetMonthlyIncome": 47000}, "isEligible", VALID,
     "the A1 mistranslation (household 47k read as own income) is certified"),
    ("tenure-11", {"tenureMonthsCurrentEmployer": 11}, "isEligible", INVALID, "tenure below 12"),
    ("tenure-12", {"tenureMonthsCurrentEmployer": 12}, "isEligible", VALID, "boundary: exactly 12"),
    ("credit-unstated", {"creditScore": None}, "isEligible", SATISFIABLE, "a missing fact leaves it open"),
    ("settled-default", {"hasDefaultLast24Months": True}, "isEligible", INVALID, "any default in 24 months"),
    ("foir-exceeded", {"applicantNetMonthlyIncome": 50000, "existingMonthlyEMI": 15000,
                       "proposedMonthlyEMI": 12000}, "isEligible", INVALID, "27k EMIs > 50% of 50k"),
    ("age-at-maturity", {"applicantAge": 57, "requestedLoanTenureMonths": 60}, "isEligible", INVALID,
     "57*12 + 60 = 744 > 720"),
    ("loan-cap", {"applicantNetMonthlyIncome": 45000, "requestedLoanAmount": 1000000}, "isEligible", INVALID,
     "10L > 20 x 45k"),
    ("self-employed", {"employmentType": "SELF_EMPLOYED"}, "isEligible", INVALID, "not salaried"),
    ("contradiction", {"tenureMonthsCurrentEmployer": 30, "totalWorkExperienceMonths": 20}, "isEligible",
     IMPOSSIBLE, "tenure exceeds total experience"),
    ("sub-claim-income-ok", {"applicantNetMonthlyIncome": 47000}, "meetsIncomeRequirement", VALID, ""),
    ("sub-claim-income-low", {"applicantNetMonthlyIncome": 32000}, "meetsIncomeRequirement", INVALID, ""),
    ("claim-not-eligible", {"applicantNetMonthlyIncome": 32000}, "(not isEligible)", VALID,
     "a correct refusal is VALID"),
]


@pytest.mark.parametrize("cid,overrides,claim_s,expected,why", CASES, ids=[c[0] for c in CASES])
def test_case(cid, overrides, claim_s, expected, why):
    assert verdict(P, facts(**overrides), claim(claim_s)) == expected, why


def test_income_only_premise_is_satisfiable():
    # The poster card: only income is stated, the answer claims the income requirement.
    assert verdict(P, [parse_expr("(= applicantNetMonthlyIncome 47000)", P)],
                   claim("meetsIncomeRequirement")) == VALID
    assert verdict(P, [parse_expr("(= applicantNetMonthlyIncome 47000)", P)],
                   claim()) == SATISFIABLE


def test_descriptions_render():
    thin, rich = P.describe("thin"), P.describe("rich")
    assert "applicantNetMonthlyIncome: Int [min 0]" in thin
    assert "EmploymentType (one of: SALARIED" in thin
    assert len(rich) > len(thin)
    assert len(P.variables) == 20
