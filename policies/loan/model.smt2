; ExampleBank personal loan, formal model (hand-written from policy.md).
; Declarations live in schema.json; this file holds only assertions.
; Type and range constraints (min/max, enums) are added from the schema.

; R1  structural: tenure with the current employer cannot exceed total experience
(assert (<= tenureMonthsCurrentEmployer totalWorkExperienceMonths))

; R2  age (policy section 2)
(assert (= meetsAgeRequirement
           (and (>= applicantAge 21)
                (<= applicantAge 58)
                (<= (+ (* 12 applicantAge) requestedLoanTenureMonths) 720))))

; R3  employment (section 3)
(assert (= meetsEmploymentRequirement
           (and (= employmentType SALARIED)
                (>= tenureMonthsCurrentEmployer 12)
                (>= totalWorkExperienceMonths 24))))

; R4  income: the applicant's own net monthly income (section 4)
(assert (= meetsIncomeRequirement
           (>= applicantNetMonthlyIncome 40000)))

; R5  credit (section 5)
(assert (= meetsCreditRequirement
           (and (>= creditScore 750)
                (not hasDefaultLast24Months))))

; R6  FOIR: (existing + proposed EMI) <= 50% of income (section 6)
(assert (= meetsObligationRequirement
           (<= (* 100 (+ existingMonthlyEMI proposedMonthlyEMI))
               (* 50 applicantNetMonthlyIncome))))

; R7  loan limits (section 7)
(assert (= meetsLoanLimits
           (and (>= requestedLoanAmount 50000)
                (<= requestedLoanAmount 2500000)
                (<= requestedLoanAmount (* 20 applicantNetMonthlyIncome))
                (>= requestedLoanTenureMonths 12)
                (<= requestedLoanTenureMonths 60))))

; R8  overall eligibility (preamble)
(assert (= isEligible
           (and isIndianResident
                hasValidPAN
                meetsAgeRequirement
                meetsEmploymentRequirement
                meetsIncomeRequirement
                meetsCreditRequirement
                meetsObligationRequirement
                meetsLoanLimits)))
