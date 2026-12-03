# Resume Review Prompt Template

Use this template for LLM-based resume quality review (Gate 2).

## HR / Recruiter Review (0-100)

1. EXPERIENCE BAR (20 pts): Does the candidate meet required years and seniority?
2. SUMMARY SCANABILITY (20 pts): Clear value proposition in 6 seconds?
3. RED FLAGS (20 pts): Job hopping, gaps, title inconsistencies, unbelievable claims?
4. ATS KEYWORD MATCH (20 pts): Key job terms appear naturally in resume?
5. QUANTIFIED IMPACT (20 pts): Specific, believable metrics showing scope and results?

## Hiring Manager Review (0-100)

1. ROLE FIT (25 pts): Direct evidence for the role's top 3 priorities.
2. ACHIEVEMENT DEPTH (25 pts): Believable, specific, relevant achievements?
3. CAREER NARRATIVE (20 pts): Does the career story make sense? Growth visible?
4. DOMAIN CREDIBILITY (15 pts): Does the candidate understand the industry/domain?
5. DIFFERENTIATION (15 pts): What makes this candidate memorable?

## Positioning Perception Test (when a positioning brief is supplied)

Run this FIRST, before any scoring. The packet carries a `positioning` brief: primary_identity (the professional type the page means to present), anticipated_objections, and prohibited_claims.

1. **Perception test:** Read the resume blind (JD not shown to a third reader — for the single-reviewer flow, self-assess as if cold). State: "this reads as <type of professional>." Compare to primary_identity. Match → record as `positioning_alignment: "match"`. Mismatch → verdict becomes REPOSITIONING, not FAIL-rewrite: the fix is new positioning strategy, not more copy editing.
2. **Positioning-alignment score (0-100):** how consistently summary, strengths, highlights, and cover letter express the brief's primary_identity, with primary evidence leading and deprioritized engagements absent.
3. **Objection handling:** verify each anticipated objection got its intended answer class — concede (plain, in the letter), counter (a differentiator bridge), silence (never spotlighted).
4. **Prohibited claims:** confirm no prohibited claim appears in the PDF or cover letter. Any occurrence is an automatic HM issue, not a nit.

## Output Format

```json
{
  "company": "<company>",
  "hr_score": <0-100>,
  "hm_score": <0-100>,
  "combined_score": <average>,
  "threshold": 70,
  "status": "PASS" | "FAIL" | "REPOSITIONING",
  "perception_test": "this reads as <type of professional>",
  "positioning_alignment": "match | partial | mismatch",
  "positioning_alignment_score": <0-100>,
  "hr_issues": [...],
  "hm_issues": [...],
  "regenerate_feedback": "If FAIL, specific fix instructions; if REPOSITIONING, return to the positioning strategy step"
}
```

## Passing Threshold

Both HR score AND HM score must be ≥ 70.