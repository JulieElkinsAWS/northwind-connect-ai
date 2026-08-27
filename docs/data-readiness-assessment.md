# Northwind Outdoors — AI Data Readiness Assessment

**Author:** _(you)_
**Date:** 2026-08-27
**Systems in scope:** Aurora Postgres `customers` · DynamoDB `northwind-orders` · DynamoDB `northwind-tickets` · S3 `northwind-policies-111122223333-us-west-2`
**Target workload:** Amazon Connect AI agents — self-service order status and returns, answer recommendations for live agents, RAG over policy docs, A2A handoff to a billing agent.

> Work through `docs/profiling-worksheet.md` first, then write this up.
> Do not open `seed/output/defect_ledger.json` until you're done — that's the answer key.

---

## 1. Executive summary

**Verdict: yes, Northwind can put an agent in front of customers in roughly three weeks — but only inside a deliberately narrow boundary, and the boundary is doing the work, not the data.** Seventeen findings are open, five of them severe enough to produce a wrong answer or a disclosure. None of them is fixed in three weeks. What *is* achievable in three weeks is a pilot scoped so that the severe findings cannot fire.

That scope is **chat only, read-only, authenticated callers only, no ticket-history ingestion.** Each exclusion neutralizes a specific severe finding by architecture rather than by cleaning data:

| Scope constraint | Finding it neutralizes | Why the constraint works |
|---|---|---|
| Chat, not voice | F-09 (unindexed caller lookup) | A visible latency indicator is tolerable; silence on a voice call is not |
| Read-only — no write tools | F-18 (no idempotency), F-17 (concessions) | An agent that cannot act cannot act twice, and cannot grant anything |
| Authenticated callers only | F-02 (orphaned customers) | Removes the path where an unresolved identity leads to discussing an address |
| No ticket-history corpus | F-06 (PII in free text), F-17 (exceptions as policy) | Keeps the corpus with the worst governance profile out of the pipeline entirely |
| Policy corpus only after superseded documents are retired | F-03 (contradictory policies) | The one severe finding the pilot cannot dodge, so it must actually be fixed |

**One known coverage limit of that scope.** Authenticated-only means the pilot serves only callers who can be verified. If identity verification uses an email factor, the 13 customers with no email address (F-15) are excluded outright, and the 74.2% of customers not stored in E.164 (F-10) are excluded too if caller lookup exact-matches the inbound ANI rather than normalizing it. The second is a code decision, not a data property — but it is the difference between a pilot covering most callers and one covering a quarter of them. State the expected coverage in the pilot's success criteria up front, or a low containment rate will be read as the agent underperforming when the real cause is that most callers never got past identity resolution.

**Top blocker: F-03 — contradictory, undated policy documents.** It is the only S1 the pilot scope cannot design around, because answering policy questions is the pilot's reason for existing. Two documents state a 30-day and a 60-day return window, neither is dated, and their wording is near-identical, so retrieval has no basis to prefer either and prompt engineering cannot help. The agent will answer confidently and be wrong roughly half the time, and once it states a term Northwind is bound by it.

It is the top blocker specifically because **it is not ours to fix.** Only Northwind's policy owner can say which document is authoritative. Everything else on the pilot's critical path is our own engineering, and therefore estimable.

**Distinguish blockers from gates.** F-06 (payment card and credential strings in 4.0% of ticket notes) is the most alarming finding in this assessment and it is *not* the top blocker. It is fully within our control, cheap, and schedulable — a hard gate that must be closed before any ticket data is ingested, but nothing that can stop the pilot, which does not ingest tickets. Alarm and blocking are different properties, and conflating them puts effort in the wrong place.

**Time to AI-ready:**

| | Estimate | What it is conditional on |
|---|---|---|
| Safe pilot (scoped as above) | **3 weeks** | Northwind's policy owner adjudicating which policy documents are current, within week 1 |
| Full readiness (voice, writes, ticket knowledge, proactive outreach) | **14 weeks** | Resolution taxonomy defined (F-17), OMS archaeology on `COMPLETE`/`Void` (F-05), PCI scope confirmed (F-06) |

Both figures estimate *our* effort and are reliable to the extent that our own work is predictable. **The schedule risk lives entirely in the three customer-owned decisions named above**, none of which can be compressed by adding engineers, and one of which — F-05's OMS archaeology — has genuinely unknown duration because it depends on whether anyone still remembers what a legacy status meant. Treat 14 weeks as conditional on those three landing promptly, and track them as schedule risks rather than as tasks.

**The pattern behind every S1.** Five findings are severe, and they share one property rather than five: the artifact looks well-formed, so nothing downstream can detect the error. A contradictory policy document is valid markdown (F-03). `COMPLETE` is a legitimate string (F-05). A table chunk with a header and half its rows is syntactically correct (F-14). An accurate record of a one-time courtesy is accurate (F-17). A duplicate credit is indistinguishable from a legitimate one (F-18). In every case the agent produces a fluent, confident, wrong result that is logged as a success. This is why output-side controls — guardrails, response filters, prompt instructions — are the wrong layer for all five, and why the remediation plan is weighted toward fail-closed tool contracts that refuse to answer rather than filters that try to catch a bad answer on the way out.

---

## 2. Severity scale

| Sev | Meaning |
|---|---|
| S1 | Agent gives a wrong answer to a customer, or exposes data it shouldn't |
| S2 | Agent cannot complete a high-volume intent; deflection target missed |
| S3 | Degraded experience or added latency; agent still functions |
| S4 | Hygiene; no current agent impact but will bite later |

Three conventions this assessment applies to that scale:

**Severity may be channel-dependent.** F-09 is rated S2 for voice and S3 for chat. The defect is identical; a voice call has no way to show a caller that work is in progress, so the same latency is blocking on one channel and merely degraded on the other. Rating a single severity across channels would either overstate the chat case or understate the voice one.

**Severity ranks concern; dependency ranks order.** The two are independent and section 5 sequences on dependency. F-10 is S3 and is scheduled first, because F-07 (S1), F-08 (S2), and F-09 (S2) all execute incorrectly until it is done. A plan sorted by severity would schedule it last and silently break the three fixes above it.

**Findings have types, and not all are scored.** Scoring everything as a data defect would misattribute several of these.

| Type | Findings | Note |
|---|---|---|
| Data defect | F-01 … F-07, F-10, F-12 … F-17 | The estate as it exists |
| Method | F-08 | A property of our detection, not of their data |
| Architecture | F-18 | Concerns a system not yet built; no probe could surface it |
| Configuration — **not scored** | F-11 | Caused by our own lab settings; scoring it against the estate would be dishonest |

---

## 3. Readiness by system

Scored **R / A / G**. Every cell cites the probe or finding it rests on.

| System | Accessibility | Structure | Quality | Retrievability | Governance | Ready? |
|---|---|---|---|---|---|---|
| Aurora `customers` | **G** — Data API over HTTPS, IAM auth, no VPC path needed | **A** — column types are sane, but PK is the only constraint (A4) | **R** — ≥14 duplicate humans (F-07), 4 phone formats (F-10), 13 null emails (F-15) | **R** — no index on `phone` or `email`; caller lookup is a seq scan (F-09) | **A** — no PII in unexpected columns, but nothing enforces validity at write | **No** |
| DynamoDB `orders` | **G** — direct SDK access, GSI available | **A** — only two access patterns exist; three needed questions unanswerable (F-16) | **R** — 24 status values for ~8 states (F-04), 3 opaque terminal states (F-05), 12.1% null tracking (F-01), 28 orphans (F-02) | **A** — fine by `order_id` or `customer_id`, impossible by anything else (F-16) | **R** — no idempotency mechanism for writes (F-18) | **No** |
| DynamoDB `tickets` | **G** — direct SDK access, GSI available | **R** — no structured outcome field at all; every resolution is prose (F-17) | **A** — the notes are accurate; that is precisely the problem (F-17) | **R** — nothing filterable, so exceptions cannot be excluded from retrieval | **R** — card and credential strings in 4.0% of notes (F-06); exceptions readable as policy (F-17) | **No — do not ingest** |
| S3 policy docs | **G** — 60 objects, encrypted, public access blocked | **A** — clean markdown, but tabular content will not survive chunking (F-14) | **R** — 8 contradictory pairs, none dated (F-03) | **R** — metadata `{}` so no filter can exist (F-12); 25 of 60 docs are near-duplicates (F-13) | **R** — no versioning discipline; superseded and current documents are indistinguishable (F-03) | **No — pilot needs the retirement pass first** |

Two observations the table makes visible that the finding list does not:

**`tickets` is the only system where the "do not ingest" call is unconditional.** It is the corpus a customer is most likely to volunteer as an AI asset — voluminous, free, full of real resolutions — and it has the worst governance profile of the four. Its Quality score is **A** rather than R, which is the point: the data is accurate. Accuracy is not readiness.

**Accessibility is G across all four systems, and it is the least informative column.** Customers routinely equate "the agent can reach it" with "the estate is ready," and every system here is reachable while none is ready. Retrievability and Governance carry the real signal, and both are R or A everywhere.

---

## 4. Findings

_Repeat this block per finding. The "breaks" line is the one that matters —
if you can't name a specific agent capability that fails, it isn't a finding,
it's an observation._

### F-01 — Shipped orders with no tracking number

- **System:** DynamoDB `northwind-orders`
- **Severity:** S2
- **Evidence:** Probe B3 — 106 of 873 orders in a shipped/delivered state have `tracking_number: null` (12.1%)
- **Breaks:** "Where is my order" is the highest-volume self-service intent. A `get_order_status` tool returns a shipped status with no tracking, so the agent either says "your order has shipped" and stops — which reads as evasive and drives a callback — or invents a tracking number. One caller in eight on the top intent hits a dead end, so the deflection target is unreachable regardless of prompt quality.
- **Remediation:** Backfill from the carrier manifest where recoverable. For the remainder, add an explicit `tracking_status: UNAVAILABLE` so the tool returns a known state rather than a null, and give the agent a defined path for it — offer an ETA derived from `order_date` plus the fulfilment SLA, or warm-transfer. The tool must never return a bare null on this intent.
- **Effort:** Backfill 1–2 days given carrier data access. Sentinel value plus prompt path: half a day.
- **Owner:** Customer fulfilment data team for the backfill; us for the tool contract.

### F-02 — Orders referencing customers that do not exist

- **System:** DynamoDB `northwind-orders` → Aurora `customers` (cross-system)
- **Severity:** S1
- **Evidence:** Probe C2 — orders reference 416 distinct `customer_id` values; only 414 exist in Aurora; 28 orders point at IDs in a `CUST-9xxxx` range that has no corresponding customer row. No foreign key exists between the systems (Probe A4: the only constraint on `customers` is its primary key).
- **Breaks:** Identity resolution runs before any tool call, so this fails at the front of the conversation rather than partway through. `lookup_customer` returns nothing for these callers, which means the agent cannot authenticate them, cannot personalise, and cannot evaluate entitlements that depend on `tier`. The severe case is not the empty result — it is what the agent does next. With no customer record and no instruction covering that state, a model asked to be helpful will fall back on whatever the order record does contain, including `ship_to`, and will discuss an address with an unauthenticated caller. That is a disclosure, not a degraded experience, which is why this is S1 rather than S2 despite affecting only 2.3% of orders.
- **Remediation:** Two tracks. **Data:** have the customer identify the source of the `CUST-9xxxx` range — the pattern suggests a migration or a guest-checkout path writing IDs that were never provisioned in the CRM — then either backfill the missing rows or mark the orders as guest orders explicitly. **Tool contract, independent of the data fix:** `lookup_customer` must return an explicit `identity_resolved: false` rather than an empty object, the orchestrator must treat that as a hard gate that blocks every downstream tool carrying customer data, and the agent's instructions must have an unauthenticated branch that offers to take a callback number. Ship the gate first; it is the control that makes the residual data problem safe.
- **Effort:** Tool contract and gate: 2 days. Root-cause analysis with the customer: 1 day of discovery, backfill unknown until the source is understood.
- **Owner:** Us for the gate; customer CRM/commerce team for root cause and backfill.

### F-03 — Superseded and current policy documents coexist with nothing to distinguish them

- **System:** S3 policy corpus (`northwind-policies-…`)
- **Severity:** S1
- **Evidence:** Probe D4 — two documents both titled `# Returns Window` state a 30-day and a 60-day return window respectively. Probe D2 — 0 of 60 documents contain any effective date or version marker. Probe D1 — S3 object metadata is empty on every object. Probe D3 — eight topic pairs share a title, so this is a corpus-wide pattern rather than one stale file. Version intent survives only in filenames (`returns-policy-final.md` vs `returns-policy-v2-FINAL-updated.md`), which a retriever never sees.
- **Breaks:** `search_policy` backs any question about returns, warranty, shipping, or price match. The failure is not a missing answer — it is a **coherent, confident, wrong** answer, which is materially worse than a null because nothing downstream can detect it. A null triggers a fallback path; a fluent wrong answer is delivered to the customer and logged as a success.

  The consequence is commercial, not just experiential: **an agent's statement binds the company.** Once the agent quotes a return window, Northwind honours it, whichever document the retriever happened to surface. And because the corpus contains no signal of currency, the estate cannot determine which document is authoritative — so both failure directions are live simultaneously:

  - Agent quotes the more generous term → the company is committed to terms it did not budget for. Costly, but visible: it surfaces in the refund ledger.
  - Agent quotes the more restrictive term → a customer with a valid entitlement is wrongly refused and leaves. **This produces no artifact anywhere in the business.** There is no record of the refund that never happened, so the error rate is unmeasurable and the problem persists indefinitely.

  The second case is the one to raise with the customer, precisely because the cheaper-sounding failure is the only one they would ever notice.

  Prompt engineering cannot mitigate this. The two documents are near-identical in wording apart from the number, so their embeddings sit almost on top of each other and retrieval has no basis to prefer one. Instructing the model to "use the most current policy" is inert when currency is absent from the corpus.
- **Remediation:** Three layers, in this order.
  1. **Retire, don't just re-rank.** Delete or move superseded documents out of the ingested prefix. This is the only step that actually removes the risk; everything else reduces its probability.
  2. **Add currency to the corpus.** Attach `effective_date`, `policy_version`, `product_line`, and `status: active|superseded` as chunk metadata, and re-ingest with a retrieval filter of `status = active`. Note this is a *content* change as well as a metadata change — the effective date belongs in the document body too, so it survives into the model's context and can be cited.
  3. **Guardrail for the residual.** Require the agent to cite the source document and its effective date on any policy claim, and when retrieval returns two chunks that conflict on a material term, escalate to a human rather than choosing. A conflicting-chunk detector is a better investment here than any prompt revision.

  Also: audit the full corpus for the other seven title-collision pairs before ingesting anything. Assume the customer does not know how many of these they have.
- **Effort:** Corpus audit and retirement decisions: 2–3 days, gated on the customer's policy owner confirming which version is authoritative — this is a business decision, not a data-engineering one, and it is the critical-path item. Metadata schema and re-ingestion: 2 days. Citation requirement and conflict detector: 3 days.
- **Owner:** Customer's policy/legal owner must adjudicate currency — nobody else can. Customer content team for body edits. Us for the metadata schema, ingestion filter, and conflict detector.

### F-04 — Order status has no canonical vocabulary; 24 values represent roughly 8 states

- **System:** DynamoDB `northwind-orders`
- **Severity:** S2
- **Evidence:** Probe B1 — 24 distinct `status` values across 1,200 orders. Probe B2 — 7 groups differ only by case, whitespace, or separator, including `"Shipped "` with a trailing space. Beyond what B2 caught: `CANCELED` (18) and `CANCELLED` (27) are the same state in US and UK spelling, which no case-folding or whitespace rule will ever merge.
- **Breaks:** Note where this does *and does not* break, because it determines the fix. A language model reading `"Shipped "`, `SHIPPED`, or `shipped` understands all three identically — the model is not the failure point. The failure is in every **deterministic** component around it:

  - The return-eligibility gate. `initiate_return` must decide whether an order is in a returnable state. Written against a canonical vocabulary, it silently rejects `"Shipped "` and `CANCELED`, so a caller entitled to a return is refused by the tool before the model is even consulted.
  - Intent routing and any status-conditional branch in the agent's instructions.
  - The measurement layer. Deflection rate and containment are computed by grouping on `status`. With 24 values for 8 states, the baseline the pilot is judged against is wrong, which means nobody can tell whether the agent is working.

  So the customer-visible symptom is not a wrong answer — it is intents that fail for a subset of orders with no pattern anyone can see from the outside, plus a success metric that cannot be trusted. That is S2.
- **Remediation:** Publish a canonical status enum, then map every observed value to it in a **reviewed** lookup table — not a regex. Two constraints on that table:
  1. `COMPLETE` and `RMA_COMPLETE` must **not** be merged. They are lexically similar and semantically opposite: one is an order fulfilled, the other a return processed. A fuzzy or prefix-based mapping collapses them and produces a confidently wrong answer, converting this S2 into an S1. Any normalization built by string similarity rather than by review will make exactly this mistake.
  2. `PICKING` and `AWAITING_PAYMENT` are unambiguous but absent from the canonical set — a coverage gap, not a drift problem. Extend the enum to include them rather than mapping them onto the nearest existing state.

  Enforce at the write path afterwards, or the drift returns: a DynamoDB conditional write or an application-layer validator. Also fix the trailing space at the source — something upstream is concatenating unsanitised input, and status is unlikely to be the only field affected.
- **Effort:** Mapping table plus review: 2 days. Write-path enforcement: 2 days. Backfill of existing records: 1 day. Cheap relative to impact — this is the highest-leverage fix in the assessment.
- **Owner:** Us for the enum and mapping proposal; customer's commerce/OMS team to confirm each mapping and own write-path enforcement.

### F-05 — Terminal status values whose meaning cannot be recovered from the data

- **System:** DynamoDB `northwind-orders`
- **Severity:** S1
- **Evidence:** Probe B1 — `COMPLETE` (134 orders, the second most common value in the table), `Void` (18), and `In Progress` (32) alongside both `PROCESSING` (25) and `PICKING` (32). Probe B2 — none of these appear in any collision group, so normalization does not reach them. Probe A4 — no CHECK constraint on `status`, so nothing ever defined the permitted set.
- **Breaks:** This is F-04's more dangerous half, separated because the remediation is not a mapping exercise. For `COMPLETE`, on 11% of all orders, the estate cannot answer: shipped, delivered, refunded, or closed-without-fulfilment? `Void` could be cancelled before payment, refunded after, or a test record. `In Progress` may be a third name for `PROCESSING`, or a distinct pre-`PICKING` state.

  Where F-04 breaks deterministic code, this breaks the model, and it breaks it in the worst available way. A model asked "where is my order?" and handed `status: COMPLETE` will not stop — it will produce a fluent, plausible reading of the word, most likely "your order is complete and has been delivered." It has no way to signal that the underlying record was ambiguous, and the response is indistinguishable from a correct one in every log and transcript. **No amount of model capability recovers information that is absent from the input**, which is why this is S1 while F-04 is S2, and why neither a stronger model nor a better prompt is a mitigation.

  The compounding risk: if `COMPLETE` in fact includes refunded or cancelled-after-payment orders, the agent will discuss a delivery for an order the customer was refunded for, and may offer a return on it.
- **Remediation:** Sequenced, and the first step is not an engineering task.
  1. **Determine intent at the source.** Have the customer's OMS owner state what writes `COMPLETE`, `Void`, and `In Progress`, and what each meant. Likely archaeology — a migrated legacy state or a decommissioned integration. Until this is answered, nothing downstream can be built correctly.
  2. **Fail closed in the meantime.** `get_order_status` must return `status_confidence: unknown` for any value not in the confirmed canonical set, and the orchestrator must treat that as a hard stop that routes to a human — not as a value to pass into model context. Ship this before the archaeology completes; it is what makes the pilot safe to run while the question is open.
  3. **Cross-check for a second signal.** If `tracking_number` and delivery events can disambiguate `COMPLETE` on most orders, backfill from those rather than guessing. Note this is only partially available given F-01: 12.1% of shipped-ish orders have no tracking, so this recovers some records and not all.
- **Effort:** Fail-closed path: 2 days, and it is not blocked on anything. Source-system archaeology: 1 week of the customer's time, unpredictable — treat as a schedule risk, not a task. Backfill: unknown until step 1 lands.
- **Owner:** Customer's OMS/commerce owner for intent — nobody else can supply it. Us for the fail-closed tool contract.

### F-06 — Payment card and credential strings in free-text ticket notes

- **System:** DynamoDB `northwind-tickets`, field `resolution_note`
- **Severity:** S1
- **Evidence:** Probe E3 — 12 of 300 notes (4.0%) match card, SSN, or password patterns: `"...cx read card over phone 4111-1111-1111-1111 exp 04/29"`, `"...resolved acct pw is trailmix2026 per cx"`. Probe E2 — the ticket schema has no structured resolution field, so `resolution_note` is the only place outcomes are recorded and is therefore unavoidably in scope for any use of ticket history. Probe A4 — no constraint or validation on any free-text field.
- **Breaks:** This is not primarily an agent-quality finding. Ticket history is the intended knowledge source for answer recommendations to live agents, and the moment it is ingested, this text propagates to at least nine destinations:

  1. Model context on every inference request
  2. Bedrock model invocation logs, if enabled
  3. CloudWatch logs from the Lambda tool — any handler that logs its response captures it
  4. Distributed traces; tool input/output captured as span attributes
  5. Vector store — chunked, embedded, and persisted for retrieval
  6. Agent memory / session state, where conversation summaries persist across contacts
  7. Contact Lens transcripts in S3, where they are also indexed for search
  8. Evaluation and regression datasets
  9. The live agent's screen — a human who may hold no PCI training and can screenshot it

  **Only the first four are purgeable.** The vector store requires full re-ingestion, and backups or point-in-time snapshots retain copies regardless. Transcripts are only purgeable if S3 lifecycle rules were configured before go-live. Evaluation datasets are the worst case: once production notes are snapshotted into a test set, that copy is in a repository, forked to laptops, and in git history, where deleting the file does not remove it. Anything a human has seen is outside technical control entirely.

  The consequence is a compliance event, not a degraded experience. Cardholder data reaching a log system brings that system into PCI DSS scope, and the scope change is **retroactive and irreversible** — it cannot be undone by later deleting the records. Credentials in plaintext are an equivalent problem under a different regime.

  This is also why the obvious mitigation is the wrong one. A Guardrails PII filter on the model's **output** protects the customer-facing message and addresses none of the nine sinks, because the text has already traversed the entire pipeline in order to reach the point of being filtered. Output filtering is a last line of defence misread as a control.

  Finally, 4.0% is a rate, not a count. Against a realistic annual ticket volume it implies thousands of affected records, which changes nothing about the severity and everything about the cost and duration of remediation.
- **Remediation:** Redact at **ingestion**, before the text reaches any store or log.
  1. Detection and redaction in the ingestion path — Comprehend PII detection or Bedrock Guardrails run as a pre-processing step, replacing matched spans with typed placeholders (`[CARD_REDACTED]`) rather than deleting them, so the note stays readable and the redaction is auditable.
  2. Remediate historical records before first ingestion, not after. Ordering is the whole control: once ingested, the sinks above are in play and the cost rises by an order of magnitude.
  3. Set CloudWatch log retention explicitly, scrub tool payloads from traces, and confirm S3 lifecycle rules on transcripts — all before go-live, since each is only cheap in advance.
  4. Treat redaction as a gate on the eval pipeline too: no snapshot of production notes into a repository without it.
  5. Fix the intake path so agents stop writing card numbers into free text — a structured resolution field (see F-07 on unstructured outcomes) plus agent guidance. Detection alone leaves the source producing new instances indefinitely.
- **Effort:** Ingestion-time redaction: 1 week including validation of recall against known patterns. Historical scrub: 3 days. Log/trace/transcript configuration: 2 days. Intake fix: needs the customer's contact-centre operations owner and is slower than any of the above.
- **Owner:** Customer's security/compliance owner must set the redaction standard and confirm PCI scope — this is not a call the delivery team can make. Us for the ingestion-path implementation. Customer's contact-centre ops for intake behaviour.
- **Note on this assessment document:** The sample strings above are quoted from a synthetic dataset and are deliberately non-functional (`4111-1111-1111-1111` is the published industry test card). In a real engagement, an assessment that quotes matched examples verbatim becomes a tenth sink — copy the pattern and the count, never the value.

### F-07 — One human represented as two customer records

- **System:** Aurora `customers`
- **Severity:** S1
- **Evidence:** Probe C1b — at least 14 groups of records share the same last 10 phone digits, e.g. `CUST-1162 = Crystal Nichols | CUST-1163 = Crystal Nichols`. Probe A4 — no UNIQUE constraint on `email` and no `canonical_customer_id` column, so nothing has ever prevented or recorded a merge. Probe A2 — no index on `phone` or `email`, so no dedup check was ever cheap enough to run at write time.
- **Breaks:** Identity resolution precedes every tool call, so both failure directions land before the conversation has properly started, and they are not symmetric.

  **Under-merge (the current state).** `lookup_customer` resolves the caller to `CUST-1162` while their recent orders sit on `CUST-1163`. The agent reports fewer orders than the caller knows they placed, or none at all. It will also mis-evaluate anything keyed to the customer record — `tier`-based entitlements, loyalty status, prior contact history — because half the caller's history is on the other row. The caller's own knowledge directly contradicts the agent, which is the single fastest way to lose their willingness to use self-service at all. That is S2 on its own.

  **Over-merge (the state a careless fix produces).** The obvious remediation is to have the agent match on phone and combine whatever it finds. This is a disclosure engine. A phone number is not a person: households share landlines, partners share numbers, and mobile numbers are reassigned. **Probe C1b cannot distinguish "one human with two records" from "two humans sharing a phone"** — both look identical in its output. An agent that merges on phone similarity will authenticate the caller against one record and then read out another person's order history and shipping address.

  This is what makes the finding S1. The severity does not come from the 14 pairs; it comes from the fact that the intuitive fix for a moderate problem creates a severe one. Same failure mode as fuzzy-matching `COMPLETE` to `RMA_COMPLETE` in F-04: string similarity substituted for verified identity.
- **Remediation:** Do not merge at runtime. Ever — runtime merging is the disclosure path.
  1. **Tool contract first, and it is unblocked.** `lookup_customer` must be able to return `candidates: [...]` with a count, not a single record. On more than one candidate, the orchestrator does not choose: the agent asks a distinguishing question the caller can answer (order number, postal code, last order date) and resolves the identity explicitly, or transfers to a human. Ship this before any data work; it makes both failure directions safe.
  2. **Offline merge with human adjudication.** Resolve duplicates as a batch process with review, not an automated pass. Adjudicate on multiple corroborating signals — phone *and* address *and* name — never phone alone. Preserve both source rows and add `canonical_customer_id` so a wrong merge is reversible. An irreversible merge of two real people is worse than the duplicate.
  3. **Prevent recurrence.** Add a UNIQUE constraint on normalized email, index `phone` and `email`, and run a duplicate check at write time — currently impossible at acceptable cost because of the missing indexes (see F-09).
  4. Order this **after** phone-format normalization. See F-08; running it first leaves at least four known pairs in place.
- **Effort:** Tool contract and disambiguation flow: 3 days, not blocked on anything. Normalization plus dedup pass: 1 week. Human adjudication of the resulting candidate list: depends on the true count, which is not yet known — see F-08.
- **Owner:** Us for the tool contract and the candidate-generation pass. Customer's CRM data steward must own adjudication; merging customer identities is a business decision with reversibility consequences, not a data-cleaning task.

### F-08 — The duplicate count is a floor, and remediation has a mandatory ordering

- **System:** Aurora `customers` — and this assessment's own method
- **Severity:** S2
- **Evidence:** Probe C1 with naive normalization (strip all non-digits) found **10** collision groups. Probe C1b with correct normalization (`right(digits, 10)`) found **14**. The four hidden pairs each have one row carrying a `+1` country code: `CUST-1243 = +13384154235 | CUST-1244 = (338) 415-4235`. Probe B4 — four distinct phone formats coexist in one column.
- **Breaks:** This is a finding about the remediation plan and about detection method, not about a defect in a record. It is included deliberately, because both consequences are the kind that get discovered after go-live.

  **One defect masks another.** Inconsistent phone formatting (F-10) conceals instances of duplicate identity (F-07). The obvious detection method under-reported by **29%**. Nothing in the data signals that it was under-reporting; the naive query returns a clean, plausible answer of 10.

  **Therefore the remediation plan has a hard ordering constraint.** Normalize phone formats *before* running deduplication. Run them in the other order — or in parallel — and the dedup pass silently leaves at least four known duplicate pairs in place while every dashboard reports the duplicate problem as closed. The failure is invisible by construction: the pass reports success, and the residual only surfaces later as an F-07 incident that everyone believes was already fixed.

  **And 14 is a floor, not a count.** 14 is what phone-based detection finds after correct normalization. It says nothing about duplicates that share an email but not a phone, or a name and address but neither, or that differ by a typo in every field. Each additional match key will move the number again. The honest statement to the customer is *"at least 14, by phone; we do not yet know the true figure"* — quoting 14 as the answer commits to a remediation scope that is certain to be wrong, and the overrun will look like poor estimation rather than an acknowledged unknown.
- **Remediation:**
  1. Sequence the plan explicitly: normalize formats → re-run detection → dedup → verify. Make the dependency visible in the plan itself so nobody parallelises it for schedule reasons.
  2. Before quoting any figure, run detection across multiple independent match keys — normalized phone, normalized email, name + postal code, fuzzy name + address — and report the union with the method stated. Add keys until the number stops moving; that is the signal you have converged, not the absence of ideas.
  3. Add a verification step *after* dedup that re-runs detection at a stronger normalization than the one used to generate the candidate list. A dedup pass that cannot demonstrate a post-state count is not finished.
- **Effort:** Sequencing: no cost, it is a planning decision. Multi-key detection: 2 days. Verification step: 1 day.
- **Owner:** Us.
- **Generalizable:** A detection probe measures the intersection of the defect and the method used to look for it. Run every detection probe at two or more normalization strengths before quoting a number to a customer, and report the method alongside the figure. This applies well beyond duplicate identity — it is the reason to distrust any single-query defect count, including the ones in this assessment.

### F-09 — No index supports caller lookup; identity resolution is a sequential scan

- **System:** Aurora `customers`
- **Severity:** S2 for voice, S3 for chat
- **Evidence:** Probe A2 — `customers_pkey` on `customer_id` is the only index. Nothing on `phone`, `email`, `last_name`, or `tier`. Probe A3 — `EXPLAIN ANALYZE` on a phone lookup shows `Seq Scan`, 413 rows removed by filter, 0.054 ms.
- **Breaks:** 0.054 ms is not the finding; it is the measurement that lets you predict the finding. This estate holds 414 customers and a sequential scan is O(n), so the cost grows linearly with the customer base and then worse than linearly once the table exceeds `shared_buffers` and every lookup goes to disk. Nobody indexes `customer_id` lookups and discovers this problem, because the primary key hides it — it appears only on the lookup path the agent actually uses.

  The exposure comes from *where* on the call this sits. Identity resolution runs on turn one of every contact, before any other work can start, and an agent turn typically issues several tool calls whose latencies add. Channel changes the verdict:

  - **Voice**: a caller experiences silence past roughly a second as a broken call, and there is nowhere to put a spinner. A lookup that consumes most of the conversational budget before the model has produced its first token makes the turn feel broken regardless of answer quality. S2 — the intent cannot complete acceptably even when it completes correctly.
  - **Chat**: users tolerate a visible latency indicator. Degraded, not blocking. S3.

  Two compounding effects worth stating rather than leaving implicit. This stacks on the cold-start behaviour in F-11: an unindexed scan against a cluster that has scaled to zero is slow *after* it has finished being unavailable. And the absent index is why F-07's write-time duplicate check is unaffordable today — one missing index is blocking a separate S1's prevention story.
- **Remediation:** Add indexes on normalized `phone` and lowered `email`. Index the normalized form, not the raw column, or the index will not be used by a query that normalizes at read time — an expression index (`ON customers (right(regexp_replace(phone,'[^0-9]','','g'),10))`) or a generated canonical column. This must land alongside F-10; indexing a column holding four formats produces an index no realistic query can use. Then re-run probe A3 and confirm the plan is an index scan rather than assuming it.
- **Effort:** Half a day, gated on F-10. This is the cheapest fix in the assessment.
- **Owner:** Customer's DBA to apply; us to specify the queries the indexes must serve.

### F-10 — Four phone number formats in a single column

- **System:** Aurora `customers`
- **Severity:** **Conditional on implementation — S3 if caller lookup normalizes at read time, S1 if it exact-matches.** Scheduled first regardless; see the sequencing note below.
- **Evidence:** Probe B4 — `(738) 354-9311`, `246.672.3097`, `+15954378205`, `508-848-7109` all present in `phone`. Probe B4b — **307 of 414 customers (74.2%) are not stored in E.164**; only 107 are. Probe A4 — no CHECK constraint or validation on the column.
- **Why the severity is conditional:** An inbound Connect ANI arrives in E.164. A lookup that exact-matches it against this column resolves 107 of 414 callers and fails on the other 74.2% — identity resolution collapsing at turn one for three callers in four, which is S1 by any reading. A lookup that normalizes at read time resolves all of them and merely pays for a sequential scan (F-09), which is S3.

  The distinction is worth stating rather than picking a number, because it is a **property of code that has not been written yet**, and it is exactly the sort of thing an implementer gets wrong by writing the obvious query. Recording it as flatly S3 would invite precisely that. This mirrors F-09's voice/chat split: same defect, severity set by a choice made downstream of the data.
- **Breaks:** Directly, very little. Nothing is unreadable, no customer sees a wrong answer because a number has dots in it, and a model handles any of these formats without difficulty. Judged on its own consequences this is housekeeping.

  Its significance is entirely in what it blocks:

  - It **masks F-07**. Formats carrying `+1` hid four duplicate pairs from detection, a 29% under-report (F-08).
  - It **blocks F-09**. An index on a column holding four formats cannot serve a lookup that normalizes at read time.
  - It blocks caller matching from Connect. The ANI arrives in E.164; nothing in this column reliably matches E.164 without transformation, so every lookup is forced into a normalizing expression, which is precisely what defeats the index.

  So this defect's cost is not its own impact — it is the three fixes that cannot proceed until it is resolved.
- **Remediation:** Normalize to E.164 in a new canonical column and **retain the original**. Do not overwrite: the raw value is the audit trail if a normalization rule turns out to be wrong, and a lossy in-place update cannot be reviewed after the fact. Backfill, then enforce at the write path with validation plus a CHECK constraint, or the drift resumes immediately. Extension numbers and any non-US numbers need an explicit decision before the backfill runs, not during it.
- **Effort:** 2 days including backfill and validation.
- **Owner:** Customer's CRM team for the write-path fix; us for the normalization rules and backfill script.
- **Why this is sequenced ahead of higher-severity work:** On dependency, not severity. Severity ranks what to care about; dependency ranks what to do first. F-07 (S1), F-08 (S2), and F-09 (S2) each require this to be complete before they can be executed correctly, and F-07's remediation will silently fail if it is not. A plan sorted by severity alone would schedule this last and quietly break the three fixes above it.

### F-11 — Cold-start latency on the customer database — *not a customer defect*

- **System:** Aurora `northwind-customers`
- **Severity:** Not scored. **This is our configuration, not a finding against the estate.**
- **Evidence:** Probe F1 — `Status: available`, `Capacity: null`, `MinCapacity: 0.0`. `load/dataapi.py` requires 12 retry attempts at 5s backoff to survive a resume from zero.
- **Why this is recorded but not scored:** `MinCapacity: 0` was set deliberately in `infra/data-estate.yaml` to hold this lab at storage-only cost. The cold start is a consequence of a choice made by the assessor, so scoring it as a defect in the customer's estate would be dishonest — and in a real engagement the opposite problem is more common: a cluster provisioned well above its floor, costing money to avoid a latency cliff nobody measured. Recorded here so the number in probe F1 is not misread later as a customer problem.

  **The generalizable shape is real, and belongs in the recommendations regardless.** Any dependency that can be cold puts a latency cliff on the first contact after an idle period, and contact centres are idle by definition — overnight silence, then the 08:00 queue lands on a cold cluster. The person who is first in the queue absorbs the entire resume time, and they are also the least likely to be in a forgiving mood. This is invisible in load testing, which warms everything before it measures anything, and invisible in average latency, which buries it.
- **Recommendation for a production estate:** Set a floor above zero for anything on the synchronous path of a customer contact, sized to the resume behaviour rather than to steady-state load. Keep the retry-with-backoff in the tool layer anyway — it costs nothing and covers failover as well as resume. Measure p99 latency for the first contact of the day separately from the daily aggregate, or this class of problem cannot be seen at all.
- **Owner:** Us, at deployment time.

### F-15 — 13 customers have no email address; email-dependent actions fail silently

- **System:** Aurora `customers`
- **Severity:** S2 — see the note on volume below
- **Evidence:** Probe B5 — 414 customers, 401 with an email, 414 with a phone. 13 rows (3.1%) have a null email and no alternative written channel. Probe A4 — no NOT NULL constraint on either contact column, so nothing prevented this at write time.
- **Breaks:** The affected customers can reach the agent — they all have phones — so identity resolution succeeds and the conversation proceeds normally. The failure is at the end, on the actions that need a written channel: return labels, RMA confirmations, order confirmations, transcript delivery.

  What makes this S2 rather than a 3% annoyance is that **it fails silently and in the wrong direction.** `initiate_return` executes, the RMA is created, the tool returns success, the agent tells the caller their label is on the way, and the log records a completed intent. Nobody learns otherwise for several days, at which point the customer calls back about a label that was never sent — and now the return window is partly consumed by the delay.

  That repeat contact is a failed deflection, which is the severity definition. Worse, it is a failed deflection recorded as a success, so it degrades the metric the pilot is judged on while being uncountable in it. A loud failure at 3% would be cheaper than a silent one.

  **Second consequence: email is also an authentication factor.** If caller verification uses an email challenge or a one-time code to a registered address, these 13 customers cannot be authenticated at all — and the pilot is scoped to authenticated callers only. So they are not degraded by this finding; they are **excluded from the pilot entirely**, and nothing in the current design notices or records that. Confirm with Northwind which factors identity verification uses before go-live: if email is one of them, this finding also sets a floor on pilot coverage, and that floor belongs in the pilot's success criteria rather than being discovered from the numbers afterwards.
- **Remediation:** Two parts, and the second matters more.
  1. Backfill where an email exists in another system; capture it in-conversation where it does not.
  2. **Make the tool contract honest, independent of the backfill.** `initiate_return` must check for a deliverable channel *before* committing the action and return an explicit `delivery_channel: none` rather than a bare success. The agent then has a real branch: read the RMA number aloud, offer SMS, or capture an email address during the call. Any tool that reports success for an action whose customer-visible half cannot complete is misreporting, and the same audit applies to every other write tool — this is a contract bug that happens to have been exposed by a data gap.
- **Effort:** Tool contract and agent branch: 2 days, unblocked. Backfill: 1 day if another source exists.
- **Owner:** Us for the contract. Customer's CRM team for backfill and for a NOT NULL-with-fallback rule at intake.
- **Note on volume:** S3 is defensible at 3.1% if that rate holds at scale. The severity rests on the silence, not the count — if the tool reported the failure honestly this would be S3 without argument.

### F-16 — Access patterns support only two questions; everything else is a scan

- **System:** DynamoDB `northwind-orders`, `northwind-tickets`, plus the Aurora↔DynamoDB boundary
- **Severity:** S2
- **Evidence:** Probe A5 — `orders` is `HASH order_id` with one GSI on `(customer_id, order_date)`; `tickets` is `HASH ticket_id` with one GSI on `(customer_id, created_at)`. No other index exists on either table. Probe C3 — reconstructing one caller's history took three calls across two systems: phone → `customer_id` in Aurora, then a GSI query per DynamoDB table.
- **Breaks:** Two distinct problems, and conflating them produces the wrong fix.

  **Questions that cannot be answered at any latency.** The key schema, not performance, is the limit:
  - *"Which orders are stuck in `PICKING`?"* — no status index. This forecloses proactive outreach entirely, which is usually the highest-value agentic use case after deflection because it prevents contacts rather than handling them.
  - *"Whose order is this tracking number for?"* — no tracking index, so an inbound carrier-exception webhook cannot be resolved to a customer.
  - *"Which orders shipped yesterday?"* — no date index outside the customer GSI, so any time-ranged question requires a full scan.

  A scan over 1,200 items is trivial; over the customer's real volume it is unaffordable per contact and will be quietly dropped from scope during build, with nobody recording that a capability was lost.

  **Cost of stitching what *is* reachable.** Three sequential round trips across two systems for one caller's history, with the model orchestrating them. Each call adds latency and a failure mode, and each is a chance for the model to sequence incorrectly or stop early with a partial answer. There is no single view of a customer anywhere in the estate.
- **Remediation:** Different fixes for the two halves.
  1. **A composite tool fixes the stitching, and only that.** `get_customer_360(customer_id)` fans out to Aurora and both GSIs server-side, in parallel rather than serially, with uniform error handling and one model-visible call. This removes three sequencing decisions from the model, which is the main reliability gain. But a composite tool can only compose queries the key schema already permits — it does nothing for the three questions above.
  2. **New access patterns require new indexes.** Add a GSI on `(status, order_date)` and one on `tracking_number`. Sparse GSIs keep the cost low. Decide this against a written list of the questions the agent must answer, because on-demand GSIs are cheap but not free and every one is a write-amplification cost.
  3. **A2A boundary:** give the billing agent its own scoped access through the same tool layer under a narrower IAM role. Do not have it call back through the orchestrator — that creates a circular dependency, doubles latency, and makes failures hard to attribute. The composite tool becomes shared infrastructure with per-agent authorization, not per-agent copies.
- **Effort:** Composite tool: 3 days. GSIs plus backfill: 2 days each. Access-pattern workshop with the customer to enumerate required questions: 1 day, and it should precede both.
- **Owner:** Us for the tool layer. Customer's platform team for GSIs. Joint for the access-pattern list — this is the artifact that should have existed before the tables were designed.

### F-17 — Ticket outcomes exist only as prose, and prose teaches exceptions as policy

- **System:** DynamoDB `northwind-tickets`
- **Severity:** S1
- **Evidence:** Probe E2 — the full attribute set is `agent_alias, category, created_at, customer_id, order_id, resolution_note, ticket_id`. There is no `resolution`, `outcome`, or `disposition` field; the outcome of every ticket exists only inside free text. Probe E1 — *"battery won't hold charge. Checked the acct, looks like a system thing. approved the RMA as a one-time courtesy."*
- **Breaks:** This finding is different in kind from every other one here, and the difference is the point: **the data is accurate.** That note is a true, faithful record of what a human agent decided. Nothing is stale, malformed, duplicated, or missing. It is correct data that is unsuitable as a knowledge source, and customers reliably conflate those two properties — "our ticket data is clean" is offered as evidence of readiness when cleanliness was never the relevant question.

  **The exception-generalization mechanism.** Ticket history is the intended source for answer recommendations. An agent retrieves that note and learns that a battery complaint gets an RMA. The words "one-time courtesy" are the exception marker — the human wrote them precisely to signal *do not treat this as precedent* — and nothing in the retrieval pipeline treats them as anything but more prose in a chunk. Embeddings do not encode "this was an exception." So the agent presents a discretionary concession as though it were policy, to everyone whose ticket resembles that one.

  Two things make this S1 rather than a quality issue. It is a **financial control failure**: concessions granted at model scale with no approval path, no budget, and no volume cap, presented to customers as their entitlement — and once stated, F-03's logic applies and the company is bound. And it **compounds**: the agent's own transcripts become the next iteration's retrieval corpus, so a single exception propagates and gains apparent weight with every repetition. There is no natural correction, because each restatement makes it look more like established practice.

  **Secondary consequence: no measurement is possible.** With outcomes locked in prose, "what fraction of delamination tickets ended in an RMA" cannot be computed without an LLM pass over every note. So there is no baseline for the agent's concession rate, no retrieval filter on outcome, and no way to detect the generalization above once it starts. The control failure and the blindness to it have the same root cause.

  **Third consequence: repeat contacts cannot be detected, so the pilot's headline metric has no denominator.** Identifying a repeat contact requires knowing what happened on the prior one — whether it resolved, whether a promised action completed. In prose, that is unavailable to any query. Deflection rate is therefore reported as *contacts the agent handled* rather than *contacts that did not come back*, and those diverge in exactly the cases that matter. It is the same blindness F-15 creates by a different route: F-15 hides individual silent failures, this hides the aggregate. An agent could be generating repeat contacts at scale and every dashboard would show the pilot succeeding.

  Two of this assessment's severe findings are therefore undetectable *because of* a third finding, which is a reason to treat structured outcomes as observability infrastructure rather than as data hygiene.
- **Remediation:**
  1. **Add structured outcome fields** — `resolution_type` (enum), `concession_granted` (bool), `concession_value`, `policy_exception` (bool), `authorized_by`. Backfill historically with an LLM extraction pass plus sampled human validation; enforce at intake going forward. `policy_exception` is the field that matters most and is the one nobody asks for.
  2. **Filter exceptions out of retrieval.** Once `policy_exception` exists, exclude those tickets from the knowledge base by metadata filter (F-12 is a prerequisite — there is nothing to filter on until it lands). Exceptions are valuable for audit and worthless as precedent.
  3. **Do not let the agent grant concessions at all in the pilot.** Concessions route to a human, full stop. This is a policy decision, not a data fix, and it is the only control that holds while items 1 and 2 are in flight.
  4. Reconsider whether raw ticket prose belongs in a knowledge base at all. Curated policy documents and a structured resolution taxonomy are a better source; historical prose is a tempting corpus because it is voluminous and free, which is not the same as being correct to learn from.
- **Effort:** Schema and intake change: 1 week, needs the customer's ticketing platform. Extraction backfill plus validation: 1 week. Concession routing rule: 1 day and it is unblocked — do it first.
- **Owner:** Customer's contact-centre operations owner must define the resolution taxonomy and the concession policy; this is their process being encoded, and getting it wrong is a business risk they own. Us for extraction, filtering, and the routing control.
- **Generalizable:** Accuracy and suitability as a knowledge source are independent properties. Ask of every candidate corpus not "is this correct?" but "what will a model conclude from this, and is that conclusion one we would endorse?" Records of human discretion — exceptions, courtesies, escalations, judgement calls — are the most dangerous category, because they are accurate records of decisions that were explicitly not meant to generalize.

### F-18 — No write is idempotent; duplicate invocation causes duplicate financial action

- **System:** DynamoDB `northwind-orders`, `northwind-tickets` — and the tool layer that does not yet exist
- **Severity:** S1
- **Type:** Architecture finding, not a data defect. **No probe surfaced this**, and none could — it concerns a system not yet built. Recorded because the assessment's question is whether this estate can support agents, and an estate with no idempotency mechanism cannot safely support agentic writes at all.
- **Evidence:** Probe A4 — no constraints on either DynamoDB table beyond the partition key; nothing prevents a duplicate logical action. Probe A5 — the key schema offers no natural dedup: `order_id` is the only unique axis and a second return against the same order is a valid distinct write as far as the table is concerned. The planned write tools are `initiate_return`, `update_address`, and `issue_credit`.
- **Breaks:** The three tools have materially different exposure, and treating them uniformly wastes effort on one while leaving another unprotected.

  - **`update_address` — already idempotent.** It sets an absolute value, so applying it twice yields the state applying it once yields. Nothing to add. Worth stating explicitly, because a blanket "make all writes idempotent" mandate spends real effort here for zero risk reduction.
  - **`initiate_return` — damaging but recoverable.** Two RMAs against one order means two labels, potentially two refunds, and a reconciliation problem. Visible and fixable.
  - **`issue_credit` — the S1.** A duplicated credit is a direct, unauthorized financial loss. Technically reversible and practically not: clawing back a credit a customer has already seen is a hostile conversation that costs more in goodwill than the credit was worth, so in practice it is written off. The loss is silent — a second credit looks exactly like a legitimate one in the ledger — and it scales with contact volume rather than being bounded by anything.

  **What actually causes duplicate invocation, and why the usual framing is wrong.** The instinct is to attribute this to infrastructure failure and build retry handling. But most duplicate invocations occur when **nothing has failed**:

  1. A tool call times out client-side *after committing server-side*. The retry targets a successful operation. No failure occurred at any layer.
  2. Lambda async invocations retry twice by default — retries exist whether or not they were designed for.
  3. The model re-emits a call because the first result looked ambiguous or empty. **This assessment's own findings supply those triggers:** F-01's null tracking and F-15's silent success both give a model reason to conclude the action did not take and try again. Data defects are not merely correctness problems; they are causes of duplicate writes.
  4. Parallel tool-call blocks, where a model emits the same call twice within one turn.
  5. The caller restates their request and the agent has no memory that it already acted.

  So the requirement is not careful retry handling — it is **idempotency**: the write must be safe to repeat, because repetition cannot be prevented.
- **Remediation:** Conditional writes against a client-supplied idempotency key. Two implementation details, each fatal if got wrong:
  1. **The key must not be model-generated.** A model asked to produce a unique token will produce two. Derive it deterministically from stable inputs — Connect contact ID + order ID + action type — so the same logical intent always yields the same key regardless of how many times the model asks.
  2. **On `ConditionalCheckFailedException`, return the original result, not an error.** An error tells the model the action failed; it will then retry a third time or inform the customer their credit did not go through when it did. The duplicate-suppression path must be indistinguishable from success from the model's point of view.

  Implement as `PutItem` with `ConditionExpression: attribute_not_exists(idempotency_key)` into an actions table, holding the original response for replay. Where a credit and its ledger entry must both land, use `TransactWriteItems` with `ClientRequestToken`, which provides native idempotency over a 10-minute window — note that window is shorter than some retry chains, so it complements rather than replaces the conditional write. For the pilot, keep `issue_credit` out of the agent's tool set entirely and route credits to a human; idempotency makes the write safe to repeat but does not make the decision to issue it correct.
- **Effort:** Idempotency layer with an actions table: 1 week, covering all write tools at once. Per-tool key derivation: 1 day each. Routing credits to a human for the pilot: no cost, and it is the control that lets the pilot start before the layer is finished.
- **Owner:** Us. This is entirely tool-layer architecture and does not depend on the customer.
- **Generalizable:** A data readiness assessment that reports only what its probes found will miss every finding of this class. Probes examine the estate as it exists; write safety is a property of the interaction between the estate and a system not yet built. Reserve a section of every assessment for reasoning about the target architecture, not just measuring the source data.

### F-12 — Policy documents carry no metadata, so no retrieval filter can exist

- **System:** S3 policy corpus
- **Severity:** S2
- **Evidence:** Probe D1 — 60 objects under `policies/`, S3 object metadata `{}` on every one. Probe D3 — the corpus spans at least six product lines (tents, sleep, packs, footwear, electronics, apparel) with no attribute distinguishing them. `load/main.py` passes no `Metadata=` argument on upload, so the absence is total rather than partial.
- **Breaks:** This is separable from F-03 and needs stating separately: assume every document has been correctly dated and every superseded version retired, so F-03 is fully closed. This finding survives that, because it is not about which document is right — it is about the retriever having no attribute to filter on.

  The consequence lands on tool design, which is where it is easy to miss. A Bedrock Knowledge Base `Retrieve` call filters via `retrievalConfiguration.vectorSearchConfiguration.filter`, and a filter can only reference metadata keys that exist in the index. With `{}` there is nothing to reference. So `search_policy(query, product_line=...)` **cannot be implemented** — the parameter has nowhere to go. Missing metadata does not merely degrade a tool's results; it deletes a tool parameter that would otherwise have been part of the design.

  What that costs, concretely: *"what's the warranty on my tent?"* Unfiltered semantic search across six product-line guides and two warranty-term documents returns whichever chunk is lexically nearest, which may well be the footwear warranty. The agent then states footwear terms for a tent, fluently. The same applies to any question whose correct answer depends on scope the query text does not carry — product line, customer tier, region, channel. The agent cannot ask for what it cannot filter on.

  It also forecloses entitlement scoping. There is no way to restrict retrieval to documents a given customer tier is permitted to see, because there is no attribute expressing that. Any such rule would have to live in the prompt, which is a request rather than a control.
- **Remediation:** Define a metadata schema before ingestion, not after: `product_line`, `policy_type`, `effective_date`, `status`, `region`, `audience`. In a Bedrock KB this means a `.metadata.json` sidecar per object, so it is an ingestion-pipeline change rather than an S3 tagging exercise. Derive values from document content and structure with review — filenames are the only current signal and they are unreliable (see F-03). Then design the tool signature *from* the schema: every metadata key is a candidate filter parameter, and that mapping is the deliverable.
- **Effort:** Schema definition: 2 days. Backfill and re-ingestion of 60 documents: 2 days. At real corpus scale the backfill is the dominant cost and needs classification support rather than manual tagging.
- **Owner:** Us for the schema and the tool contract it enables. Customer's content owner to confirm classification, particularly `audience` and `region`.

### F-13 — Near-duplicate documents crowd out relevant results

- **System:** S3 policy corpus
- **Severity:** S3
- **Evidence:** Probe D3 — five documents titled `# Tents Fit and Selection Guide`, four each for sleep, packs, footwear, electronics, and apparel. Twenty-five of 60 documents are members of a same-title group of four or more.
- **Breaks:** Distinct from F-03, and the distinction is the finding. F-03's same-title pairs **contradict** — that is a correctness problem. These groups of four and five almost certainly do not contradict; they **overlap**. Nothing in them is wrong, which is exactly why this gets missed.

  The damage is to precision. Five near-identical documents produce near-identical chunks with near-identical embeddings, so they score similarly against any query and occupy several top-k slots at once. The genuinely distinct chunk that answers the question is displaced by redundant restatements of the same content.

  The intuitive fix makes it worse. Raising `k` admits more redundancy alongside more noise, increases token cost and latency on every call, and pushes the useful chunk toward the middle of the context window where retrieval attention is weakest. `k` is not the lever here; corpus consolidation is.

  S3 rather than S2 because the agent still answers, and usually answers correctly — it is paying more and performing worse than it needs to. It becomes S2 if the displaced chunk is the one carrying a material term.
- **Remediation:** Consolidate each same-title group into one document per product line, or differentiate them with metadata (F-12) so retrieval can scope to one. Consolidation is preferable: it reduces corpus size, removes the future contradiction risk that any duplicated content carries, and needs no retrieval-side change. Before consolidating, diff within each group — a pair that turns out to disagree is an F-03 instance and must be adjudicated, not merged.
- **Effort:** 3 days for 60 documents. At scale this needs near-duplicate clustering rather than reading.
- **Owner:** Customer's content owner. Us to supply the clustering and the diffs.

### F-14 — Tabular content will not survive naive chunking

- **System:** S3 policy corpus — `warranty-coverage-matrix.md`
- **Severity:** S1
- **Evidence:** Probe D5 — a six-column markdown table mapping `product_line` to covered defects, exclusions, and claim path. This is the authoritative source for warranty questions, and its meaning is carried entirely by its layout.
- **Breaks:** A fixed-size chunker splits on character count with no awareness of table structure, producing two failure shapes with very different risk profiles.

  **Rows without the header.** The model receives unlabeled columns and generally hedges or declines. Bad, but self-announcing — it degrades visibly and someone notices.

  **Header plus a subset of rows.** This is the S1. The chunk is syntactically valid markdown, correctly headed, internally coherent — and silently truncated. The model has no way to know rows 5 onward existed. Asked about a product line that appeared in a row outside the chunk, it does not decline; it answers from the rows it can see and tells the customer their product line has no warranty coverage. A wrongful denial of a warranty claim, generated from a fragment that looks complete at every layer of inspection.

  This is the same mechanism as F-03 and F-05: **the artifact looks well-formed, so nothing downstream can detect the error.** That property, not the volume, is what makes all three S1.
- **Remediation:** Table-aware chunking — the correct fix, and it means never splitting a table across chunks. Options, in order of preference: keep the whole table in one chunk if it fits the embedding model's window; otherwise split by row group with the header row repeated in every chunk, plus an explicit "rows N–M of P" marker so truncation is visible to the model rather than invisible; or restructure the matrix into one short document per product line, which removes the problem instead of mitigating it. For a corpus this size the last option is cheapest and most robust.

  Then add a pre-ingestion check that fails the pipeline on any chunk containing an unbalanced table fragment. Do not rely on inspecting output quality — this defect produces confident answers, so sampling responses will not reveal it.
- **Effort:** Chunking configuration and validation: 3 days. Restructuring this document: half a day. Corpus-wide audit for other layout-dependent content — nested lists, code blocks, definition lists have the same exposure: 2 days.
- **Owner:** Us for the chunking strategy and the pipeline check. Customer's content owner if restructuring.

---

## 5. Remediation plan

Sequenced on **dependency**, not severity. The `Blocks` column is the justification for the ordering — where an item appears out of severity order, that column says why.

### Wave 0 — enables the scoped pilot (weeks 1–3)

Everything here is ours except item 2, which is the pilot's only external dependency.

| # | Action | Closes | Effort | Blocks |
|---|---|---|---|---|
| 1 | Route all concessions and credits to a human; agent grants nothing | F-17, F-18 (pilot-scope mitigation) | 1 day | Makes read-only scope safe. Do this first — it is the cheapest control in the plan |
| 2 | **Retire superseded policy documents** from the ingested prefix | F-03 | 2–3 days | Pilot policy retrieval. **Gated on Northwind's policy owner** — the pilot's critical path |
| 3 | Identity gate — `lookup_customer` returns `candidates[]` / `identity_resolved: false`; orchestrator hard-blocks downstream tools carrying customer data | F-02, F-07 | 3 days | Authenticated-only scope |
| 4 | Honest tool contracts — no bare nulls. `tracking_status: UNAVAILABLE`, `status_confidence: unknown`, `delivery_channel: none`, each with a defined agent branch | F-01, F-05, F-15 | 3 days | Every read intent in the pilot |
| 5 | Policy metadata schema + re-ingest with `status = active` filter | F-12 | 4 days | Items 7, 23, and 29 — nothing can be filtered until this exists |
| 6 | Table-aware chunking; restructure the warranty matrix per product line; pipeline check failing on unbalanced table fragments | F-14 | 3 days | Warranty intents |
| 7 | Require source + effective-date citation on policy claims; conflicting-chunk detector escalates instead of choosing | F-03 (residual) | 3 days | Needs item 5 |

### Wave 1 — customer identity (weeks 4–6). **Strict ordering.**

| # | Action | Closes | Effort | Blocks |
|---|---|---|---|---|
| 8 | **Normalize phone to E.164** in a new canonical column; retain the original as audit trail | F-10 | 2 days | Items 9, 10, 11. S3 severity, scheduled first — see F-10 |
| 9 | Re-run duplicate detection across **multiple** match keys (phone, email, name+postcode, fuzzy name+address); report the union with the method stated | F-08 | 2 days | Item 11 — remediation scope is unknown until this runs. Needs item 8 |
| 10 | Expression indexes on normalized `phone` and lowered `email`; re-verify probe A3 shows an index scan | F-09 | 0.5 days | Write-time dedup checks. Needs item 8 |
| 11 | Dedup pass with **human adjudication**; add `canonical_customer_id`; preserve both source rows so merges are reversible | F-07 | 1 week + customer adjudication | Needs items 8, 9. Never merge at runtime |
| 12 | Email backfill; capture-in-conversation where none exists | F-15 | 1 day | — |
| 13 | Write-path constraints — UNIQUE on normalized email, NOT NULL-with-fallback on contact channels, CHECK on `tier` | F-07, F-15 (recurrence) | 2 days | Needs items 10, 11 |

### Wave 2 — order status (weeks 4–8, parallel to Wave 1)

| # | Action | Closes | Effort | Blocks |
|---|---|---|---|---|
| 14 | **OMS archaeology** — what writes `COMPLETE`, `Void`, `In Progress`, and what did each mean? | F-05 | Customer, ~1 week, **unpredictable** | Items 15, 16, 26. **Schedule risk, not a task** |
| 15 | Canonical status enum + **reviewed** mapping table. Never fuzzy-match: `COMPLETE` ≠ `RMA_COMPLETE` | F-04, F-05 | 2 days | Item 26. Needs item 14 |
| 16 | Write-path enforcement (conditional write or app validator) + backfill of existing records | F-04 (recurrence) | 3 days | Needs item 15 |

### Wave 3 — ticket corpus (weeks 6–12). **Gated.**

| # | Action | Closes | Effort | Blocks |
|---|---|---|---|---|
| 17 | **PII redaction at ingestion** — typed placeholders, not deletion | F-06 | 1 week | **HARD GATE: no ticket data enters any store, log, index, or eval set until this is live.** Ordering is the entire control |
| 18 | Historical PII scrub of existing notes | F-06 | 3 days | Must precede item 22 |
| 19 | CloudWatch retention, trace payload scrubbing, S3 lifecycle on Contact Lens transcripts | F-06 | 2 days | Must precede go-live — each is only cheap in advance |
| 20 | Resolution taxonomy + concession policy defined | F-17 | Customer, **unpredictable** | Item 21. **Schedule risk** |
| 21 | Structured outcome fields incl. `policy_exception`, `concession_granted`, `authorized_by`; enforce at intake | F-17, F-06 (source) | 1 week | Item 23. Needs item 20 |
| 22 | LLM extraction backfill of historical outcomes + sampled human validation | F-17 | 1 week | Needs items 18, 21 |
| 23 | Exclude `policy_exception` tickets from the knowledge base by metadata filter | F-17 | 2 days | Needs items 5, 21 |

### Wave 4 — capability expansion (weeks 9–14)

| # | Action | Closes | Effort | Blocks |
|---|---|---|---|---|
| 24 | Access-pattern workshop — enumerate, in writing, every question the agent must answer | F-16 | 1 day | Items 25, 26. Should have existed before the tables were designed |
| 25 | Composite `get_customer_360` — server-side parallel fan-out, one model-visible call | F-16 | 3 days | Needs item 24 |
| 26 | GSIs on `(status, order_date)` and `tracking_number` | F-16 | 4 days | **Needs item 15.** Indexing `status` before the enum is canonical builds an index over 24 values — the same trap as item 8 → 11 |
| 27 | Idempotency layer — actions table, conditional write on a deterministically derived key, replay original response on `ConditionalCheckFailedException` | F-18 | 1 week | All write tools. Key must never be model-generated |
| 28 | Per-tool key derivation (`update_address` needs none — already idempotent) | F-18 | 1 day each | Needs item 27 |
| 29 | Consolidate near-duplicate policy documents; diff each group first — a disagreeing pair is an F-03 instance, not a merge candidate | F-13 | 3 days | Needs item 5 |
| 30 | Aurora `MinCapacity` floor above zero; monitor first-contact-of-day p99 separately from the daily aggregate | F-11 | 1 day | At deploy |

### Critical path to pilot

Item 2 → item 7. Everything else in Wave 0 runs in parallel and is ours. **The three-week estimate is entirely a function of how fast Northwind's policy owner adjudicates document currency**; if that slips a week, the pilot slips a week, and no amount of engineering effort compensates. Escalate it in week 1, not week 3.

### Two non-obvious ordering constraints

Both have the identical shape — a low-severity item that silently corrupts a high-severity fix if run late — and both are the kind of thing a severity-sorted plan gets wrong:

1. **Item 8 before item 11.** Dedup before phone normalization leaves ≥4 known duplicate pairs in place while reporting success (F-08).
2. **Item 15 before item 26.** A GSI built on `status` before the enum is canonical indexes 24 values for ~8 states, so status-based queries return partial results — and, being an index, it will look authoritative.

---

## 6. Recommended sequencing

**Fix before any agent goes live** — Wave 0, items 1–7. Note what this list is and is not: it contains exactly one data fix (item 2, retiring superseded documents). The other six are **tool contracts and fail-closed controls**. That ratio is the recommendation. Every severe finding here produces a fluent, confident, wrong answer that no output filter can catch, so the control that works is a tool that declines to answer rather than a filter that tries to sanitize one. Items 17 and 19 also belong here the moment ticket data enters scope.

**Fix before scaling beyond pilot:**
- Voice — requires items 8 and 10, or the latency cliff in F-09 becomes blocking rather than degraded.
- Any write tool — requires items 27 and 28. Read-only is what makes the pilot safe; do not relax it before the idempotency layer exists.
- Ticket-history knowledge — requires items 17–23 in that order. This is the largest single body of work in the plan and it gates the highest-value capability.
- Proactive outreach — requires items 15, 24, and 26.

**Accept for now, revisit later:**
- **F-13** near-duplicate proliferation (S3). Costs tokens and precision; answers stay correct. Defer to item 29.
- **F-15** null emails at 3.1%. Item 4's honest tool contract makes the failure visible, which is the part that mattered; the backfill can wait.
- **F-16** unanswerable access patterns. Real, but they gate capabilities not in the pilot.
- **A residual duplicate population.** Do not chase F-07 to zero. Accept a tracked residual under `canonical_customer_id` rather than forcing irreversible merges on ambiguous cases — an incorrect merge of two real people is worse than the duplicate it removes.

**Explicitly not worth fixing:**
- **Merging `COMPLETE` and `RMA_COMPLETE`.** Actively harmful. They are lexically close and semantically opposite, and any normalization built on string similarity will collapse them, converting an S2 into an S1.
- **Indexes on `last_name` or `tier`.** No access pattern needs them. Speculative indexes cost write amplification forever in exchange for a query nobody issues. Index against item 24's written list, nothing else.
- **Overwriting the raw `phone` column.** Keep the original alongside the canonical form. The audit trail is worth more than the storage, and a lossy in-place normalization cannot be reviewed after the fact.
- **Prompt engineering as a mitigation for F-03, F-05, or F-14.** Not a scheduling deferral — it does not work at all. "Use the most current policy" is inert when currency is absent from the corpus; no instruction recovers a meaning that `COMPLETE` does not carry; no instruction reveals table rows outside the chunk. Time spent here reads as progress and produces none, which makes it worse than doing nothing.
- **F-11's cold start, as a data finding.** Set a floor at deploy (item 30) and move on. This was our lab configuration, not Northwind's problem.

---

## 7. What I could not determine

### Retrieval was never tested

**The single largest gap in this assessment.** No knowledge base was built, no embeddings were generated, and no retrieval query was ever run. Every claim about *what retrieval will actually return* is a reasoned prediction from the corpus's properties, not a measurement:

- F-03's assertion that near-identical policy documents produce colliding embeddings, so retrieval cannot prefer the current one.
- F-13's assertion that near-duplicate chunks occupy multiple top-k slots and crowd out the distinct chunk.
- F-14's assertion that a fixed-size chunker will split the warranty matrix, and where.

These are well-founded — they follow from how embedding similarity and fixed-size chunking work — but they are inferences about a system that does not exist yet, and the severity ratings on F-03, F-13, and F-14 rest on them. Chunking strategy, embedding model, and `k` are all still unchosen, and any of the three could change the magnitude (though none removes the underlying defect).

**What would close this gap:** build the knowledge base against the corpus as it stands, run a fixed probe set — including the returns-window question — and record which document each query actually retrieves. That measurement is a prerequisite for quoting a real error rate to Northwind, and it should happen before, not after, the remediation in Wave 0 items 5–7, so there is a pre-state to compare against.

### The contradiction count is a floor, not a count

Probe D3 detects contradictions only between documents that **share a title**. Two documents can disagree on a material term under different headings — "Returns Window" versus "Refund Eligibility" — and that population is entirely unmeasured. So "eight contradictory pairs" is what one detection method found, and F-08's rule applies to it as much as to the duplicate count: report the floor and state the method. Closing this needs semantic contradiction detection across the corpus, not title matching.

### Rates were measured on a small, synthetic estate

Every percentage here comes from 414 customers, 1,200 orders, 300 tickets, and 60 documents — and the estate was generated for this exercise rather than sampled from production. Two consequences:

- **The rates may not hold.** 12.1% null tracking and 4.0% PII-bearing notes are properties of this dataset. They set expectations for a real profiling run; they are not findings about Northwind.
- **Defect classes absent here are absent by construction, not by absence.** A real estate is likely to carry character-encoding damage, inconsistent timezone handling, soft-deleted records still visible to queries, mid-table schema migrations, and multi-tenant boundary leakage. None could appear in this corpus, and the profiling worksheet does not probe for any of them — a gap in the reusable artifact, not just in this assessment.

### No probe measured change over time

Every probe is a single point in time, which means the assessment cannot distinguish a **historical** defect from an **active** one. Whether the `CUST-9xxxx` orphan range is a closed legacy migration or a guest-checkout path still writing new orphans today decides whether the fix is a backfill or a pipeline change — and F-02's remediation is written without knowing which. The same question applies to status drift: a fixed vocabulary needs a mapping table, whereas a vocabulary still accreting new spellings needs write-path enforcement first. Resolving this needs the same probes re-run against a second point in time, or access to change history.

### Systems never seen, and one unverified assumption

No CRM, no billing platform — despite a planned A2A billing agent whose data access is specified in F-16 without ever having seen the system it will read from — no carrier or manifest data, and no Connect instance. Most consequentially, **F-01's remediation assumes a carrier manifest exists and is accessible for the tracking backfill, and that was never verified.** If it does not, F-01's fix reduces to the sentinel value alone and 106 orders stay permanently trackingless. That materially changes the finding, and it is stated as an assumption rather than a fact.

Also open: whether Northwind's logging platforms are already in PCI scope, which determines whether F-06 is a scope *change* or a scope *violation* — a materially different conversation with their compliance owner.
