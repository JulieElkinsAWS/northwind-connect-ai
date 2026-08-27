# Northwind Outdoors — AI Data Readiness Assessment

**Author:** _(you)_
**Date:** 2026-08-27
**Systems in scope:** Aurora Postgres `customers` · DynamoDB `northwind-orders` · DynamoDB `northwind-tickets` · S3 `northwind-policies-111122223333-us-west-2`
**Target workload:** Amazon Connect AI agents — self-service order status and returns, answer recommendations for live agents, RAG over policy docs, A2A handoff to a billing agent.

> Work through `docs/profiling-worksheet.md` first, then write this up.
> Do not open `seed/output/defect_ledger.json` until you're done — that's the answer key.

---

## 1. Executive summary

_Three to five sentences. If the customer's VP reads only this, what do they
need to know? Are they ready to go to production, and if not, what is the single
thing standing in the way?_

**Verdict:**
**Top blocker:**
**Time to AI-ready (estimate):**

---

## 2. Severity scale

_Define your own. Whatever you pick, tie it to customer impact rather than to
how broken the data looks. A suggested starting point you should feel free to
replace:_

| Sev | Meaning |
|---|---|
| S1 | Agent gives a wrong answer to a customer, or exposes data it shouldn't |
| S2 | Agent cannot complete a high-volume intent; deflection target missed |
| S3 | Degraded experience or added latency; agent still functions |
| S4 | Hygiene; no current agent impact but will bite later |

---

## 3. Readiness by system

_One row per system. Score however you decide to score. Justify each score with
a probe result, not a vibe._

| System | Accessibility | Structure | Quality | Retrievability | Governance | Ready? |
|---|---|---|---|---|---|---|
| Aurora `customers` | | | | | | |
| DynamoDB `orders` | | | | | | |
| DynamoDB `tickets` | | | | | | |
| S3 policy docs | | | | | | |

---

## 4. Findings

_Repeat this block per finding. The "breaks" line is the one that matters —
if you can't name a specific agent capability that fails, it isn't a finding,
it's an observation._

### F-01 — _title_

- **System:**
- **Severity:**
- **Evidence:** _(probe ID and the number it returned)_
- **Breaks:** _(which agent capability fails, and in what customer-visible way)_
- **Remediation:**
- **Effort:**
- **Owner:** _(customer data team / app team / us)_

---

## 5. Remediation plan

_Sequenced, not just listed. What has to happen before what, and why._

| # | Action | Findings closed | Effort | Blocks |
|---|---|---|---|---|
| 1 | | | | |

---

## 6. Recommended sequencing

**Fix before any agent goes live:**

**Fix before scaling beyond pilot:**

**Accept for now, revisit later:**

**Explicitly not worth fixing:** _(a good assessment says this too)_

---

## 7. What I could not determine

_Gaps in the assessment itself — questions you'd need the customer to answer,
systems you couldn't reach, things you'd want to measure over time rather than
at a point in time._
