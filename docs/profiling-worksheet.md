# AI Data Readiness — Profiling Worksheet

A reusable probe list for assessing whether a customer's data estate can support
agentic AI. Run each probe, record what you see, then decide what it means.

**The probes are given. The findings are yours.** Filling in "Observed" is
mechanical; filling in "So what?" is the assessment.

Run everything from the repo root. Aurora may take ~20s to wake on the first
query — that is the min-0-ACU cold resume, and it is itself a finding.

Legend for **Sev**: your call. Pick a scale and define it in the assessment.

---

## A. Structure and contracts

### A1 — What is the customer schema, actually?
```bash
uv run python -m tools.query tables
```
Observed:
So what?
Sev:

### A2 — What indexes exist? What lookups are therefore cheap?
```bash
uv run python -m tools.query sql "SELECT indexname, indexdef FROM pg_indexes WHERE tablename='customers'"
```
Observed:
So what?
Sev:

### A3 — What does a caller lookup by phone actually cost?
```bash
uv run python -m tools.query sql "EXPLAIN ANALYZE SELECT * FROM customers WHERE phone = '(738) 354-9311'"
```
Observed:
So what?
Sev:

### A4 — What constraints protect data quality? (Look for what is *absent*.)
```bash
# contype is cast to text: the RDS Data API cannot serialize Postgres "char".
uv run python -m tools.query sql "SELECT conname, contype::text, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid='customers'::regclass"
```
Observed:
So what?
Sev:

### A5 — What access patterns does DynamoDB support? Which agent questions can it answer?
```bash
aws dynamodb describe-table --table-name northwind-orders --region us-west-2 \
  --query '{Keys:Table.KeySchema,GSIs:Table.GlobalSecondaryIndexes[].{Name:IndexName,Keys:KeySchema}}'
```
Observed:
So what?
Sev:

---

## B. Value-level quality

### B1 — How many distinct order status values exist, and how many *should*?
```bash
uv run python -m tools.query dump orders 2>/dev/null | jq -r '[.[].status] | group_by(.) | map({status: .[0], n: length}) | sort_by(-.n)'
```
Observed:
So what?
Sev:

### B2 — Are there status values that differ only by case or whitespace?
```bash
uv run python -m tools.query dump orders 2>/dev/null | jq -r '[.[].status] | unique | map({raw: ., normalized: (. | ascii_downcase | gsub("^\\s+|\\s+$";"") | gsub("[ _]";"-"))}) | group_by(.normalized) | map(select(length > 1))'
```
Observed:
So what?
Sev:

### B3 — Do shipped orders always have tracking?
```bash
uv run python -m tools.query dump orders 2>/dev/null | jq '[.[] | select(.status | ascii_downcase | test("ship|transit|deliver|complete"))] | {shipped_ish: length, null_tracking: map(select(.tracking_number == null)) | length}'
```
Observed:
So what?
Sev:

### B4 — What formats does the phone column hold?
```bash
uv run python -m tools.query sql "SELECT phone FROM customers ORDER BY random() LIMIT 25"
```
Observed:
So what?
Sev:

### B4b — Don't stop at "several formats exist". How many rows can an exact match not find?
```bash
uv run python -m tools.query sql "SELECT count(*) AS total, count(*) FILTER (WHERE phone LIKE '+1%') AS e164, count(*) FILTER (WHERE phone NOT LIKE '+1%') AS not_e164, round(100.0 * count(*) FILTER (WHERE phone NOT LIKE '+1%') / count(*), 1) AS pct_not_e164 FROM customers"
```
B4 tells you formats are inconsistent, which sounds like hygiene. B4b tells you what
share of callers an exact-match lookup against the inbound ANI would fail to find,
which is an operational number and usually a much larger one. Never rate a format
finding until you have this second number — the severity depends entirely on it.

Observed:
So what?
Sev:

### B5 — How complete are the contact channels?
```bash
uv run python -m tools.query sql "SELECT count(*) AS total, count(email) AS has_email, count(phone) AS has_phone FROM customers"
```
Observed:
So what?
Sev:

---

## C. Identity and referential integrity

> These will not show up in a sample of five rows. You have to compare records
> against each other, and compare across systems.

### C1 — Is one human ever represented as two customers?
Hint: strip everything non-numeric from `phone` and look for collisions.
```bash
uv run python -m tools.query sql "SELECT regexp_replace(phone,'[^0-9]','','g') AS digits, count(*) AS n, string_agg(customer_id || '=' || first_name || ' ' || last_name, ' | ') AS who FROM customers GROUP BY 1 HAVING count(*) > 1 ORDER BY 2 DESC LIMIT 20"
```
Observed:
So what?
Sev:

### C1b — Now run the same probe with a different normalization. Does the count change?
```bash
# last 10 digits, so a leading +1 country code cannot hide a collision
uv run python -m tools.query sql "SELECT count(*) AS groups FROM (SELECT right(regexp_replace(phone,'[^0-9]','','g'),10) FROM customers GROUP BY 1 HAVING count(*) > 1) t"
```
If C1b > C1, your detection method was under-reporting. Always run a
duplicate-detection probe at two normalization strengths before you quote a
number to a customer — and note the ordering constraint this creates for the
remediation plan.

Observed:
So what?
Sev:

### C2 — Do all orders point at a customer that exists?
```bash
uv run python -m tools.query dump orders 2>/dev/null | jq -r '[.[].customer_id] | unique | join(",")' > /tmp/order_custs.txt
uv run python -m tools.query sql "SELECT customer_id FROM customers" 2>/dev/null | jq -r '[.[].customer_id] | join(",")' > /tmp/real_custs.txt
python3 -c "
o=set(open('/tmp/order_custs.txt').read().strip().split(','))
r=set(open('/tmp/real_custs.txt').read().strip().split(','))
print(f'order customer_ids: {len(o)}  real: {len(r)}  orphaned: {len(o-r)}')
print('examples:', sorted(o-r)[:8])
"
```
Observed:
So what?
Sev:

### C3 — Can you reconstruct a caller's history across systems from a phone number alone?
Walk it manually: phone → `customer_id` → orders via GSI → tickets via GSI.
```bash
uv run python -m tools.query sql "SELECT customer_id FROM customers WHERE regexp_replace(phone,'[^0-9]','','g') = '7383549311'"
uv run python -m tools.query query-customer orders CUST-1000
uv run python -m tools.query query-customer tickets CUST-1000
```
Observed:
So what?
Sev:

---

## D. Retrievability (can RAG find the right answer?)

### D1 — How many policy docs, and what metadata do they carry?
```bash
uv run python -m tools.query s3-ls
aws s3api head-object --bucket northwind-policies-111122223333-us-west-2 \
  --key policies/returns-policy-final.md --region us-west-2 --query 'Metadata'
```
Observed:
So what?
Sev:

### D2 — Can a retriever tell which version of a policy is current?
```bash
aws s3 cp s3://northwind-policies-111122223333-us-west-2/policies/ /tmp/nwpolicies/ \
  --recursive --region us-west-2 --quiet
grep -rilE "effective|version|revised|[0-9]{4}-[0-9]{2}-[0-9]{2}|20[0-9]{2}" /tmp/nwpolicies/ | wc -l
ls /tmp/nwpolicies | wc -l
```
Observed:
So what?
Sev:

### D3 — Do any two documents claim to be the same policy?
```bash
grep -rh "^# " /tmp/nwpolicies/ | sort | uniq -c | sort -rn | head -12
```
Observed:
So what?
Sev:

### D4 — When two docs share a title, do they agree?
```bash
# -A2 because a blank line follows the "## Policy" heading.
grep -rl "^# Returns Window" /tmp/nwpolicies/ | while read f; do echo "--- $(basename $f)"; grep -A2 "^## Policy" "$f" | tail -1; done
```
Observed:
So what?
Sev:

### D5 — Is any content layout-dependent in a way chunking will damage?
```bash
grep -rl "^|" /tmp/nwpolicies/
cat /tmp/nwpolicies/warranty-coverage-matrix.md
```
Observed:
So what?
Sev:

---

## E. Governance and safety

### E1 — Is prior contact history usable as an agent knowledge source?
```bash
uv run python -m tools.query scan tickets --limit 5
```
Observed:
So what?
Sev:

### E2 — Is there any structured outcome on a ticket, or only prose?
```bash
uv run python -m tools.query dump tickets 2>/dev/null | jq -r '[.[] | keys] | add | unique'
```
Observed:
So what?
Sev:

### E3 — Does free text contain anything that must never reach a model or a log?
```bash
uv run python -m tools.query dump tickets 2>/dev/null | jq -r '[.[] | select(.resolution_note | test("[0-9]{4}[- ][0-9]{4}[- ][0-9]{4}|[0-9]{3}-[0-9]{2}-[0-9]{4}|pw |password"))] | {count: length, examples: (.[0:3] | map(.resolution_note))}'
```
Observed:
So what?
Sev:

---

## F. Operational readiness

### F1 — What is the cold-start latency of the customer database?
```bash
aws rds describe-db-clusters --db-cluster-identifier northwind-customers --region us-west-2 \
  --query 'DBClusters[0].{Status:Status,Capacity:Capacity,Min:ServerlessV2ScalingConfiguration.MinCapacity}'
time uv run python -m tools.query sql "SELECT 1 AS ok"
```
Observed:
So what?
Sev:

### F2 — Which of the four systems can an agent write to safely, and what happens on a retry?
No command. Reason about it: which tools would be writes, and what makes a
duplicate invocation safe or unsafe.
Observed:
So what?
Sev:

---

## Wrap-up

Before you call it done:

- Which probes surfaced a problem you would **not** have found by eyeballing sample rows?
- Which single fix unblocks the most agent capability per unit of effort?
- What would you tell the customer to fix **first**, and what would you tell them to stop worrying about?
- What did you find that this worksheet did not ask about?

---

## Re-running this worksheet as an acceptance test

Every probe above is also the acceptance test for the fix it motivated. Keep the
remediated data in a **separate store** from the original and run the whole sheet
against both — you then have a before/after column per finding instead of an
assertion that things improved.

Two rules make the re-run honest:

1. **Write down the expected direction before you measure**, including
   "unchanged". Three of the twelve checks in this engagement were expected not to
   move (F-01, F-02, F-15) because those findings are not data-fixable at all. A
   before/after table containing only improvements is usually a table with
   findings left out of it, not an estate with no residual risk.
2. **Re-run after the pipeline, not just after the unit tests.** The redactor in
   this engagement passed 21 unit tests and still corrupted notes on its *second*
   invocation, because its own placeholder matched its own pattern. A whole class
   of remediation bug is invisible on run one.

See `docs/remediation-manifest.md` for the worked output, and `tools/verify.py`
for a runnable shape.
