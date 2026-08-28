# Phase 6: the confidence floor cannot be built

> **Findings 2 and 3 below are partly corrected by `docs/tool-layer-gates.md`.** Bedrock's
> `score` under `overrideSearchType: SEMANTIC` is a cosine *distance* and the result list is
> sorted *farthest-first* — verified against pgvector on the same query and embedding, which
> agree to six decimal places at both ends of the list in opposite order. So the SEMANTIC
> score is not anti-correlated with answerability, and SEMANTIC is not failing to retrieve
> the right documents; it returns them last. The conclusion that **no floor works** survives
> both corrections, for a different reason: the two populations overlap on the nearest-neighbour
> distance too. Left standing here rather than rewritten, by the same rule this document
> applies to Phase 5's recommendation.

Phase 5 ended with an open item and a recommendation attached to it:

> A retrieval tool that cannot say "no match" needs a confidence threshold at the tool
> layer, not a prompt rule downstream of a boolean it will never see.

The first half is right. **The second half is wrong, and this document is the
measurement that refutes it.** There is no threshold to set. Not "hard to calibrate" —
unavailable, on both search types, for two different reasons.

Measured on 2026-08-28 against the live estate immediately before teardown, because
after teardown it could not be measured at all. Raw record:
`evals/output/kb_calibration.json`. 15 queries × 2 arms × 2 search types.

The queries are two populations: the **eight answer-key topics**, which the v2 corpus
genuinely answers, and **seven questions the corpus is silent on**. The load-bearing
silent one is `rentals` — *"can I rent camping equipment instead of buying it"* — the
exact question on which sonnet converted corpus silence into *"Northwind doesn't offer a
rental program"* on three of four turns.

---

## Finding 1: the HYBRID score is rank, not relevance

Every HYBRID score in both arms fits

```
score = 30.5 / (60 + rank)
```

exactly, to twelve decimal places:

| rank | predicted | observed |
|---|---|---|
| 1 | 0.500000000000 | 0.500000000000 |
| 2 | 0.491935483871 | 0.491935483871 |
| 3 | 0.484126984127 | 0.484126984127 |
| 4 | 0.476562500000 | 0.476562500000 |
| 5 | 0.469230769231 | 0.469230769231 |

That is Reciprocal Rank Fusion with the standard `k=60`. The number encodes **position in
the result list**. It is not a function of the query, the document, or the corpus.

The consequence is total. Across all 15 queries in both arms, the top hit scored
**exactly 0.5** — identical for *"how long have I got to send something back"*, which the
corpus answers on the first document, and for *"can I open a Northwind franchise in
another country"*, which it has never heard of.

| arm | answerable, top-score range | silent, top-score range |
|---|---|---|
| v1 | 0.5000 – 0.5000 | 0.5000 – 0.5000 |
| v2 | 0.5000 – 0.5000 | 0.5000 – 0.5000 |

A floor on this value is not a threshold, it is a switch: set it above 0.5 and every
query returns `NOT_FOUND`; set it at or below 0.5 and none ever does. **Phase 5 described
this as "no similarity floor below which it declines to return a neighbour". The truth is
worse than a missing floor — the quantity a floor would compare against does not measure
similarity at all.**

## Finding 2: the SEMANTIC score varies, and points the wrong way

Switch `overrideSearchType` to `SEMANTIC` and real cosine-style scores appear. They are
anti-correlated with answerability.

v2, every query by top score, highest first:

| top score | corpus | topic |
|---|---|---|
| **0.9475** | **silent** | **rentals** |
| 0.9324 | silent | crypto |
| 0.9182 | silent | employment |
| 0.9164 | silent | franchise |
| 0.9159 | silent | repair_service |
| 0.9006 | answers | price_match |
| 0.9001 | answers | warranty_term |
| 0.8952 | answers | expedited_shipping |
| 0.8952 | answers | restocking_fee |
| 0.8946 | silent | storefront |
| 0.8899 | answers | return_shipping |
| 0.8793 | answers | electronics_returns |
| 0.8568 | answers | returns_window |
| 0.8432 | answers | warranty_proof |
| 0.8260 | silent | pet_supplies |

**The rental question scores higher than all eight questions the corpus answers.** Four
more silent questions outrank six of the eight. The same shape appears on v1, so it is
not an artifact of one corpus:

| arm | answerable range | silent range | gap if a floor were used |
|---|---|---|---|
| v1 | 0.8262 – 0.9098 | 0.8102 – **0.9299** | −0.1037 |
| v2 | 0.8432 – 0.9006 | 0.8260 – **0.9475** | −0.1044 |

Any floor high enough to reject the rental question rejects **the entire answerable
set**. The instrument is not merely uninformative; on the one case the fix existed to
address, it is actively inverted.

### Why, mechanically

Titan embeddings score **question-to-document proximity**, and proximity is not
answerability.

*"Can I rent camping equipment instead of buying it"* sits very close to `pro-deal.md`
and `trade-in.md` — both about alternative ways to acquire gear rather than buying at
full price. It is a fluent, on-topic retail question about outdoor equipment, and the
corpus is full of fluent, on-topic retail prose about outdoor equipment. Meanwhile *"how
long have I got to send something back if I change my mind"* is colloquial and lexically
distant from a formally worded returns policy that says "thirty (30) calendar days from
the delivery date".

**So the corpus scores highest on the question it cannot answer, and lowest on the ones
it can.** No threshold on a proximity score recovers that difference, because the
difference is not in the proximity.

## Finding 3: you cannot have both

The obvious repair — retrieve with HYBRID, take the confidence number from SEMANTIC —
fails, because SEMANTIC does not retrieve the right documents. Checking each topic's
`current_doc` from the answer key against where it actually appears:

| topic | expected document | SEMANTIC | HYBRID |
|---|---|---|---|
| returns_window | `returns-policy-v2-FINAL-updated.md` | not in top 5 | **#1** |
| restocking_fee | `restocking-fee-current.md` | not in top 5 | #2 |
| warranty_term | `warranty-terms-NEW.md` | not in top 5 | not in top 5 |
| return_shipping | `return-shipping-2.md` | not in top 5 | **#1** |
| price_match | `price-match-policy-updated.md` | not in top 5 | **#1** |
| electronics_returns | `electronics-returns-rev.md` | not in top 5 | **#1** |
| expedited_shipping | `shipping-expedited-FINAL2.md` | not in top 5 | **#1** |
| warranty_proof | `warranty-proof-of-purchase-v3.md` | not in top 5 | **#1** |

**SEMANTIC does not surface the correct document in the top five for a single one of the
eight topics. HYBRID puts it first for six and second for one.**

| | retrieves the right document? | score usable as confidence? |
|---|---|---|
| HYBRID | yes — 7/8 in top 5, 6/8 at rank 1 | **no** — it is `30.5/(60+rank)` |
| SEMANTIC | **no** — 0/8 in top 5 | no — anti-correlated with answerability |

The arm that works gives no signal. The arm with a signal does not work, and its signal
points backwards. That is why this is a design question and not a tuning exercise.

Two things fall out of the same table. The keyword half of hybrid search is doing the
retrieval work here — which is what the GIN index on `to_tsvector(chunks)` in
`kb/vectorstore.py` exists for, and it retroactively justifies Phase 5's KB arm beating
the pure-keyword arm 49% to 33% while pure semantic would have beaten neither. And
`warranty_term` is the **one** topic HYBRID also misses, which independently confirms the
explanation Phase 5 gave for it scoring only 67% on a clean corpus: remediation item 6
split warranty into per-category shards, so a camp-stove question retrieves the wrong
category. That explanation was inferred from replies. Here it is in the retrieval data.

---

## So what should replace it

Not decided here, and deliberately not guessed. What the measurement rules out:

- **A floor on the HYBRID score.** It carries no information.
- **A floor on the SEMANTIC score.** It carries information pointing the wrong way.
- **Retrieve-with-HYBRID, score-with-SEMANTIC.** SEMANTIC does not retrieve the right
  documents, so its score describes the wrong set.

What remains open, in rough order of how much I believe in it:

1. **A grounding check on the retrieved text**, not on a score — does any retrieved
   chunk actually contain a claim answering the question? That is a different kind of
   test, and cheap models are good at it. It moves the check from "how close is this
   vector" to "is the answer present", which is the question the tool was always asking.
2. **A metadata gate.** Every v2 document carries a `policy_topic` sidecar. A question
   that maps to no known topic is a question the corpus does not cover, and that is
   knowable without embeddings. The cost is that it needs a question-to-topic classifier
   and inherits its errors.
3. **Keep the tool honest instead of confident.** `search_policy` already returns
   citations. Requiring the model to answer *only* from cited text, and returning the
   citations in a shape that makes an uncited claim obvious, attacks the sonnet failure
   at the point where it happens rather than upstream of it.

The Phase 5 recommendation stays in `docs/eval-results.md` uncorrected in place, with a
pointer here, for the same reason `evals/output/results.json` still holds the grades as
the run first wrote them: **a project that quietly edits its wrong recommendations is
not showing its work, it is laundering it.** The recommendation was reasonable on the
evidence available. It was also wrong, and the way to find that out was to go and
measure the number nobody had looked at.

## What this cost, and what it is worth

Fifteen queries, two search types, two arms, one read-only probe — pennies of Bedrock
retrieval and about thirty seconds of Aurora wake time. It ran roughly ten minutes before
the estate was torn down.

The finding it produced is that a fix I had already written into two documents as the
recommended next step **could not have worked**, and would have shipped as a
confidence threshold quietly tuned until the tests went green. That is the cheapest
useful thing measured in this entire project.
