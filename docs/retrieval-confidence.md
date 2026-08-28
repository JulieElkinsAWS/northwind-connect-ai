# Phase 6: the confidence floor cannot be built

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

## Correction, 2026-08-28: Finding 2's mechanism was wrong

The first published version of this document claimed that **Titan's semantic scores are
anti-correlated with answerability** — that the corpus scores highest on questions it
cannot answer. That claim is false, and it was the most striking thing in here, so it is
corrected in place rather than edited away.

**What is actually happening:** the SEMANTIC `score` is a **cosine distance**, not a
similarity, and Bedrock returns those results **farthest-first**. Higher means *less*
alike, and the descending sort puts the worst match at rank 1. Every score in this
document is correct as a number. What was wrong was the direction I read it in.

Two independent lines of evidence, neither of which needs the estate back:

- **From `kb_calibration.json` itself.** Compare HYBRID's top 5 against SEMANTIC's top 5
  for the same question. Across all 30 query × arm cells the two lists share **2 of 150
  slots — 1%.** HYBRID is Reciprocal Rank Fusion *over the semantic ranking* (Finding 1),
  so a document at semantic rank 1 contributes the single largest term available,
  `1/61`. Two rankings that agree on their input cannot come out 99% disjoint. Rankings
  running in **opposite directions** can, and do.

  The overlap is not merely low, it is **below chance**, which is what rules out the
  boring alternative. If the keyword half simply dominated HYBRID enough to make the two
  heads *unrelated*, two independent top-5s would still collide at random: `5 × 5/N` per
  cell, so 6.25 expected on v1 (60 documents) and 9.87 on v2 (38), **16.1 slots expected
  against 2 observed** — and v2, the smaller corpus where collisions are likelier, scored
  **zero**. Simulating that null 200,000 times, not one trial came in at or below 2
  (p < 5×10⁻⁶). Unrelated rankings overlap *more* than this. Only anti-aligned ones
  overlap less.

  | arm | documents | cells | expected shared slots | observed |
  |---|---|---|---|---|
  | v1 | 60 | 15 | 6.25 | 2 |
  | v2 | 38 | 15 | 9.87 | **0** |
  | | | 30 | **16.12** | **2** |
- **From a direct pgvector check**, run by a peer session against the live cluster before
  teardown and preserved in `evals/output/kb_calibration_pgvector.json`, the companion to
  this document's own record. Same query, same embedding: the answer-key document came back from Bedrock at
  **rank 38 of 38, score 0.600237** — and pgvector's *nearest* neighbour for that query is
  that same document at distance **0.600237**. `price-match-policy-updated.md` came back
  at Bedrock **rank 1 with 1.002403** and is pgvector's **farthest** of the 38. A cosine
  similarity cannot exceed 1.0; a cosine distance can.

**What survives:** the conclusion. There is still no floor to set, and Finding 1 is
untouched. What changes is the reason, and the reason matters — see the corrected Finding
2 and Finding 3 below. **The embeddings are fine. The index is fine. The ranking is
correct.** The retrieval quality I reported for SEMANTIC was me reading a sorted list
from the wrong end.

**Also retracted:** the inference, drawn from the old reading, that *"the keyword half of
hybrid search is doing the retrieval work here."* That followed only from SEMANTIC
appearing to retrieve badly. It does not retrieve badly, so the inference is unsupported —
and this dataset cannot settle which half of the hybrid carries HYBRID. See the note at
the end of Finding 3.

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

This is the one finding here that needed no correction, and it since got stronger. A peer
session's independent run — different questions, deeper result lists,
`evals/output/kb_calibration_pgvector.json` — reproduces the formula **out to rank 12** at
exact float equality, including the ranks this probe never fetched:

| rank | 6 | 7 | 8 | 9 | 10 | 11 | 12 |
|---|---|---|---|---|---|---|---|
| score | 0.462121 | 0.455224 | 0.448529 | 0.442029 | 0.435714 | 0.429577 | 0.423611 |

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

## Finding 2: the SEMANTIC score varies, but the ranges overlap

Switch `overrideSearchType` to `SEMANTIC` and real varying scores appear. They are
**cosine distances, returned farthest-first** — see the correction above. So in the table
below, a *higher* number means the question is *further* from anything in the corpus, and
each row's score is the distance to the **farthest** of the 38 documents, because that is
what Bedrock puts at rank 1.

That reading makes `rentals` at the top the **correct** signal rather than an inverted
one: the rental question really is the most distant from this corpus, which is exactly
what a corpus that cannot answer it should say. The reason a floor still cannot be built
is not inversion. It is **overlap** — the two populations interleave, in both arms.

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

The rental question is the most distant, as it should be. But the populations **are not
separable**, and that is the finding:

| arm | answerable range | silent range | separable by a threshold? |
|---|---|---|---|
| v1 | 0.8262 – 0.9098 | **0.8102** – 0.9299 | no — silent `pet_supplies` at 0.8102 sits below every answerable query |
| v2 | 0.8432 – 0.9006 | **0.8260** – 0.9475 | no — silent `pet_supplies` at 0.8260 sits below every answerable query |

The silent range **straddles** the answerable range on both arms. Any floor high enough to
reject the rental question at 0.9475 also rejects the entire answerable set; any floor low
enough to keep the answerable set also admits `pet_supplies`. There is no cut point.

The peer session's independent dataset shows the same collision on the nearest-neighbour
distance rather than the farthest: absent `gift_wrap` at 0.770 sits **nearer** the corpus
than answerable `electronics_returns` at 0.781, and it also beats it on lexical overlap —
so neither feature separates them, and nor does the pair.

### Why, mechanically

Not a defect in the embeddings. **A 38-document single-retailer policy corpus is too
semantically dense for distance to separate "answers this" from "is about something
adjacent to this."**

Every document is fluent retail prose about outdoor equipment, written by one voice for
one catalogue. *"Can I rent camping equipment instead of buying it"* lands genuinely near
`pro-deal.md` and `trade-in.md` — both about acquiring gear without paying full price —
and that nearness is *correct*. The embedding is not wrong to place it there. It is simply
that "near the corpus" and "answered by the corpus" are different properties, and at this
corpus size and topical density the distances that express the first one are too
compressed to carry the second.

Meanwhile *"how long have I got to send something back if I change my mind"* is colloquial
where the policy is formal — "thirty (30) calendar days from the delivery date" — so a
question the corpus answers precisely can sit further from it than a question it has never
heard of. **That is not inversion. It is insufficient dynamic range.**

One honest caveat: the probe captured **5 hits per query**, taken from the head of a
descending list — which, farthest-first, is the *least* relevant end. So this dataset never
recorded the nearest-neighbour distance at all. The overlap above is real and is measured
on the number a tool-layer floor would actually see, but the peer session's pgvector run is
the better evidence about the near end.

## Finding 3: the two search types report incomparable quantities

*Originally titled "you cannot have both" and argued that SEMANTIC does not retrieve the
right documents. **That argument is withdrawn** — see the correction above. The table is
accurate; the conclusion drawn from it was not.*

Checking each topic's `current_doc` from the answer key against where it appears in the
first five results:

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

The correct document is in SEMANTIC's top five for **none** of the eight topics — and
that is the signature of the reversed sort, not a retrieval failure. **The top five are
the five *farthest* documents.** The answer-key doc is at the other end of the list, where
the sort puts it: for `returns_window` it is rank 38 of 38, and pgvector confirms that
same document is the true nearest neighbour. So:

| | retrieves the right document? | score usable as confidence? |
|---|---|---|
| HYBRID | yes — 7/8 in top 5, 6/8 at rank 1 | **no** — it is `30.5/(60+rank)`, pure rank |
| SEMANTIC | yes — but returned last, not first | **no** — a distance whose populations overlap |

Neither column is a confidence signal, which is the surviving point. But the reason is now
the same reason twice: **the field named `score` holds two different quantities depending
on `overrideSearchType`, and neither one is relevance.** HYBRID puts a normalised RRF
constant there. SEMANTIC puts a cosine distance there and sorts it the opposite way from
every other search API. The two are not comparable, and from HYBRID's value the underlying
relevance cannot be recovered at all.

Two upstream reports fall out of that, both worth filing:

1. `overrideSearchType: SEMANTIC` returns results **farthest-first** in a field named
   `score`. Any consumer that treats `score` the way every other search API does — higher
   is better, rank 1 is the best match — is silently inverted. This document is the worked
   example of exactly that mistake.
2. **HYBRID exposes normalised RRF as `score`** with no accompanying relevance value, so
   the two search types return incomparable quantities under one name.

One thing does still fall out of the table, unaffected by the sort direction: `warranty_term`
is the **one** topic HYBRID also misses, which independently confirms the explanation Phase 5
gave for it scoring only 67% on a clean corpus — remediation item 6 split warranty into
per-category shards, so a camp-stove question retrieves the wrong category. That was
inferred from replies. Here it is in the retrieval data.

**What no longer follows:** that the keyword half of hybrid search is doing the retrieval
work, and that a GIN index on `to_tsvector(chunks)` is what earns Phase 5's 49%-vs-33%. That
rested on SEMANTIC retrieving badly, which it does not. HYBRID's document rankings are good
and RRF fuses ranks, so the keyword half may well still be carrying it — but **this dataset
cannot establish that**, because it never observed semantic's actual top matches. Retracted
as unsupported rather than restated more carefully, because the measurement to settle it was
never taken.

---

## So what should replace it

Not decided here, and deliberately not guessed. What the measurement rules out:

- **A floor on the HYBRID score.** It is `30.5/(60+rank)` and carries no information.
- **A floor on the SEMANTIC score.** It is a real distance, but the answerable and silent
  populations overlap — on the farthest-neighbour distance measured here, and on the
  nearest-neighbour distance measured directly against pgvector.
- **Retrieve-with-HYBRID, score-with-SEMANTIC.** Mechanically possible once the sort
  direction is understood, and still useless: the quantity it would threshold is the one
  the bullet above rules out.

A caution the peer session's dataset supplies and mine does not, worth more than either
score finding. **Its unanswerable questions are deliberately *adjacent* to covered
ground** — instalments beside payment terms, gift wrap beside packaging, student discount
beside pro-deal — and every candidate signal died on those four, not on the remote ones. My
seven silent questions are mostly remote: franchise, crypto, employment. **A calibration
built only from remote negatives would have reported clean separation and recommended a
number.** The negatives you choose decide the answer you get.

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
