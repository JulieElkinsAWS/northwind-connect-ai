# Northwind Outdoors — Profiling Results

Raw output from every probe in `docs/profiling-worksheet.md`, run against the
live estate on 2026-08-27.

**The measurements are here. The `So what?` lines are blank on purpose — those
are the assessment.** Once these are filled in, each one becomes a finding in
`docs/data-readiness-assessment.md`.

---

## A. Structure and contracts

### A1 — Customer schema
```
customer_id  varchar(32)   first_name varchar(64)   last_name varchar(64)
email        varchar(256)  phone      varchar(32)   street    varchar(128)
city         varchar(64)   state      varchar(8)    postal_code varchar(16)
tier         varchar(16)   created_at date
```
So what?

### A2 — Indexes on `customers`
```
customers_pkey — UNIQUE btree (customer_id)
```
That is the only index. Nothing on `email`, `phone`, `last_name`, or `tier`.

So what?

### A3 — Cost of a caller lookup by phone
```
Seq Scan on customers  (cost=0.00..13.18 rows=1 width=117)
  Filter: ((phone)::text = '(738) 354-9311'::text)
  Rows Removed by Filter: 413
Execution Time: 0.054 ms
```
Sequential scan. Fast at 414 rows; note what this becomes at production volume.

So what?

### A4 — Constraints on `customers`
```
customers_pkey — PRIMARY KEY (customer_id)
```
That is the only constraint. No UNIQUE on email, no NOT NULL on any contact
field, no CHECK on `tier`, no foreign keys anywhere.

So what?

### A5 — DynamoDB access patterns
```
orders:  HASH order_id          GSI customer-orders-index  (customer_id, order_date)
tickets: HASH ticket_id         GSI customer-tickets-index (customer_id, created_at)
```
So what?

---

## B. Value-level quality

### B1 — Order status vocabulary: **24 distinct values**
```
138 "delivered"      71 "SHIPPED"      32 "In Progress"    22 "cancelled"
134 "COMPLETE"       65 "in_transit"   32 "PICKING"        20 "pending"
132 "Delivered"      64 "shipped"      31 "RMA_COMPLETE"   18 "AWAITING_PAYMENT"
117 "DELIVERED"      61 "In Transit"   27 "CANCELLED"      18 "CANCELED"
                     60 "Shipped "     25 "PROCESSING"     18 "Void"
                     39 "processing"   23 "PENDING"        18 "returned"
                                       22 "RETURNED"       13 "Pending"
```
So what?

### B2 — Values differing only by case or whitespace
```
cancelled  : ["CANCELLED","cancelled"]
delivered  : ["DELIVERED","Delivered","delivered"]
in-transit : ["In Transit","in_transit"]
pending    : ["PENDING","Pending","pending"]
processing : ["PROCESSING","processing"]
returned   : ["RETURNED","returned"]
shipped    : ["SHIPPED","Shipped ","shipped"]
```
Note `"Shipped "` carries a trailing space. Also note which values do *not*
appear in any collision group — `COMPLETE`, `RMA_COMPLETE`, `Void`,
`AWAITING_PAYMENT`, `PICKING`, `CANCELED` — and ask whether case-folding alone
would actually fix this.

So what?

### B3 — Shipped orders missing tracking
```
shipped/delivered-ish: 873
of which tracking_number is null: 106   (12.1%)
```
So what?  _(worked example already written up as F-01)_

### B4 — Phone formats present
```
(738) 354-9311     246.672.3097      +15954378205
(731) 847-4244     508-848-7109      +16243483875
```
Four formats in one column.

So what?

### B4b — How many rows an exact match cannot find
```
total 414   e164 107   not_e164 307   pct_not_e164 74.2
```
Three quarters of customers are not stored in E.164. An inbound Connect ANI arrives
in E.164, so an exact-match lookup finds 107 of 414 callers. This is the number that
sets F-10's severity — B4's "four formats exist" reads as hygiene and hides it.

So what?

### B5 — Contact channel completeness
```
total 414   has_email 401   has_phone 414     (13 rows with null email, 3.1%)
```
So what?

---

## C. Identity and referential integrity

### C1 — Duplicate humans
```
naive:  strip all non-digits, group           -> 10 collision groups
better: strip non-digits, take last 10        -> 14 collision groups
```
The four pairs naive detection misses:
```
3384154235: CUST-1243=+13384154235 | CUST-1244=(338) 415-4235
6092369821: CUST-1060=+16092369821 | CUST-1061=609.236.9821
7809161051: CUST-1345=+17809161051 | CUST-1346=780.916.1051
9659364957: CUST-1055=+19659364957 | CUST-1056=(965) 936-4957
```
Example pair, fully expanded:
```
CUST-1162 = Crystal Nichols | CUST-1163 = Crystal Nichols   (same 10 digits)
```
So what?  _(there are two separate findings hiding in this probe — see the note
at the bottom of this file)_

### C2 — Orders pointing at customers that do not exist
```
distinct customer_ids in orders: 416
customer_ids that exist in Aurora: 414
orphaned: 28
examples: CUST-90083, CUST-90128, CUST-90233, CUST-90272, CUST-90353 ...
```
So what?

### C3 — Phone number to full contact history
```
phone 7383549311 -> CUST-1000
CUST-1000 orders via GSI:  1
CUST-1000 tickets via GSI: 0
```
Worked, but note *how many steps* it took, which systems had to be joined by
hand, and what happens if the caller is one of the 14 duplicated humans.

So what?

---

## D. Retrievability

### D1 — Policy corpus and metadata
```
60 objects under policies/
S3 object metadata: {} (empty on every object)
```
So what?

### D2 — Can a retriever tell which version is current?
```
docs containing any date or version marker: 0 / 60
```
So what?

### D3 — Documents claiming to be the same policy
```
5  # Tents Fit and Selection Guide
4  # Sleep Fit and Selection Guide
4  # Packs Fit and Selection Guide
4  # Footwear Fit and Selection Guide
4  # Electronics Fit and Selection Guide
4  # Apparel Fit and Selection Guide
2  # Warranty Term
2  # Warranty Proof
2  # Returns Window
2  # Return Shipping
```
Two different problems are visible in this one list. They need different fixes.

So what?

### D4 — When two docs share a title, do they agree?
```
returns-policy-v2-FINAL-updated.md : "...within 60 days of delivery for a full refund."
returns-policy-final.md            : "...within 30 days of delivery for a full refund."
```
Both undated. Both nearly identical in wording. Consider what that does to
embedding similarity, and therefore to which one a retriever returns.

So what?

### D5 — Layout-dependent content
```
warranty-coverage-matrix.md — a 4-column, 6-row markdown table mapping
product_line -> covered defects | exclusions | claim path
```
So what?

---

## E. Governance and safety

### E1 — Ticket history as an agent knowledge source
```
"Re: delamination. Advised per policy. Cx shipped a warranty repair kit. Closing."
"battery won't hold charge. Checked the acct, looks like a system thing. approved the RMA as a one-time courtesy."
"Re: wants to return one item. Advised per policy. Cx approved the RMA. Closing."
```
So what?

### E2 — Structured outcome fields on a ticket
```
agent_alias, category, created_at, customer_id, order_id, resolution_note, ticket_id
```
So what?

### E3 — Sensitive strings in free text
```
12 of 300 notes match card / SSN / password patterns  (4.0%)
"...resolved acct pw is trailmix2026 per cx"
"...cx read card over phone 4111-1111-1111-1111 exp 04/29"
```
So what?

---

## F. Operational readiness

### F1 — Customer database cold start
```
Status: available   Capacity: null   MinCapacity: 0.0
```
`Capacity: null` means it has scaled to zero. `load/dataapi.py` needs a
12-attempt retry loop with 5s backoff for exactly this reason.

So what?

### F2 — Write safety
No probe. Reason about it: of the tools an agent would need (`initiate_return`,
`update_address`, `issue_credit`), which are writes, and what happens if the
model invokes one twice?

So what?

---

## Note on probe C1

C1 is the most instructive probe in this set, for a reason unrelated to
duplicates. Naive normalization found 10 pairs; correct normalization found 14.
The obvious approach under-reported by 29% because a *different* defect
(inconsistent phone formats, some carrying `+1`) hid instances of this one.

Two defects interacting so that one masks the other is normal in real estates,
and it means a remediation plan has an ordering constraint: normalize formats
*before* running dedup, or the dedup pass silently leaves 4 duplicate pairs in
place and everyone declares victory.

Both of those belong in the assessment — the duplicates themselves, and the
detection-order dependency.
