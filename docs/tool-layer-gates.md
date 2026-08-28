# Phase 6: two gates that were not gates

Phase 5 shipped a wrong-answer rate of 0% in all 24 cells and then listed, honestly, the
reasons that number was not as good as it looked. Two of those open items were not
measurement gaps but production defects in the shipped path:

> **Fix the silence-as-negative failure at the tool layer, not the prompt.** `search_policy`
> should return a confidence floor so the KB can report `NOT_FOUND`.

> **Move the effective-date heuristic off the model-supplied `question`.** It has to run on
> the customer's text, which means the caller supplies it, which means it is a
> `DEPLOYMENT_BOUND` argument rather than a model-facing one.

Both are closed. Neither is closed the way it was written, and the first one could not be:
the confidence floor is unbuildable, which `docs/retrieval-confidence.md` establishes and
this document does not repeat. What follows is the ground truth behind that conclusion — the
units of the number a floor would have compared against, which took a second measurement
system to pin down — then what replaced the floor, then a third defect found on the way.

Raw data: `evals/output/kb_calibration.json` (Bedrock's Retrieve responses) and
`evals/output/kb_calibration_pgvector.json` (the same questions scored against pgvector
directly, plus a harder negative population). Both were captured on 2026-08-28 against the
live estate. It has since been torn down, so neither can be regenerated.

---

## The SEMANTIC score is a distance, sorted farthest-first

Bedrock's `score` under `overrideSearchType: SEMANTIC` is not a similarity. It is a **cosine
distance**, and the result list is returned **farthest-first**, so rank 1 is the worst match
in the retrieved set and the best match is last. This is worth establishing carefully,
because reading it the way every other search API uses the word `score` inverts every
conclusion drawn from it — which is what happened to the first pass of this analysis, and is
what will happen to anyone who consumes the field without checking.

Verified against pgvector on the same query with the same embedding, which is the only way
to check a number whose units the API does not state:

| | Bedrock SEMANTIC | pgvector `embedding <=> query` |
|---|---|---|
| `returns-policy-v2-FINAL-updated.md` (the answer-key document) | rank **38 of 38**, score 0.600237 | **nearest** of 38, distance **0.600237** |
| `price-match-policy-updated.md` | rank **1**, score 1.002403 | **farthest** of 38, distance **1.002403** |

The scores match to six decimal places at both ends of the list, in the opposite order.

A second line of evidence, from `evals/output/kb_calibration.json` and needing no database
at all: compare HYBRID's top 5 against SEMANTIC's top 5 for the same question, across all 30
query × arm cells. **They share 2 of 150 slots.**

The reason that is damning is not the disjointness, it is the *direction* of the deficit.
Two unrelated rankings over the same corpus overlap **more** than this, not less: with 5
slots drawn from N documents, independence predicts 5 × 5/N shared slots per cell — 0.42 on
v1 (60 documents) and 0.66 on v2 (38), so **16.1 expected across the 30 cells against 2
observed**. Simulating that unrelated-heads null 200,000 times, no trial came in at or below
2 (p < 5×10⁻⁶). Only anti-aligned orderings overlap *less* than chance, which is precisely
what closes the escape route a bare disjointness argument leaves open — that HYBRID's
keyword half simply dominates enough to make the two heads unrelated. Unrelated is not what
this is. The vivid detail is that v2, the smaller corpus where random collisions are
likelier, contributed **none** of the two.

And HYBRID is RRF computed over the semantic ranking among others, so a document at semantic
rank 1 contributes the largest term available, 1/61; a genuine top semantic match cannot be
systematically absent from the fused head. Reversal explains it. Nothing else does.

The overlap table, the null simulation and the corpus-size correction are the other
session's work, recorded alongside its own measurements in `kb_calibration.json`.

Two readings therefore have to change:

- **The SEMANTIC score is not anti-correlated with answerability.** Ranking queries by their
  rank-1 score ranks them by the distance to the *farthest* retrieved document — a statistic
  about the tail of the corpus rather than about the match, which is why the silent questions
  cluster at the top of such a table. Scored on the nearest neighbour instead, the rental
  question sits at 0.7762, mid-pack within the answerable set. The direction is correct. It
  simply does not separate.
- **"SEMANTIC does not surface the correct document in the top five" is true as measured and
  misleading as read.** The top five *are* the five farthest documents; the correct document
  is at the bottom, where the sort Bedrock applied puts it. Semantic retrieval is not broken
  here, and the embeddings and the HNSW index are demonstrably fine — 0.600237 is the same
  number both systems computed for the same pair. Which also means this data cannot support
  any claim about how much of hybrid's retrieval quality comes from the keyword half, in
  either direction: it never recorded semantic's real top matches.

What needed no correction, and got stronger, is the HYBRID finding: `score` is
`30.5/(60+rank)`, normalised Reciprocal Rank Fusion, identical for a real question and for
`qwertyuiop zxcvbnm flibbertigibbet`. Independently reproduced twice, and the score lists in
`kb_calibration_pgvector.json` extend the exact-float match out to rank 12. Also unchanged is
the mechanistic story, which the corrected reading actually supports: the rental question's
nearest neighbours are `pro-deal.md` and `trade-in.md`, both about alternative ways to
acquire gear, and it is genuinely close to them. Proximity is not answerability — and the
failure is insufficient dynamic range in a semantically dense corpus, not inversion.

Two things worth reporting upstream fall out of this. Returning a distance in a field named
`score`, sorted so that higher is first, is at best a documentation defect — every consumer
that treats `score` the way every other search API uses it will invert its own results. And
HYBRID exposing normalised RRF in the same field, with no way to recover the underlying
relevance, means the two search types put incomparable quantities behind one name.

## Why no floor works, in one line

A floor needs the worst answerable question to score better than the best unanswerable one.
On the nearest-neighbour distance that pgvector and Bedrock agree on:

| signal | answerable | unanswerable | gap |
|---|---|---|---|
| cosine distance (lower better) | 0.5312 – 0.7805 | 0.7079 – 0.9050 | **−0.0726** |
| lexical term overlap (higher better) | 2 – 4 | 0 – 3 | **−1** |

Both overlap, and they overlap on the same case. `gift_wrap` — *"do you gift wrap orders
before you send them"*, which the corpus does not cover — sits at distance 0.7695 with
overlap 2, and beats answerable `electronics_returns` (0.7805, overlap 2) on **both**
features. So no monotone threshold on either signal, or on the pair, separates them.

The four `NEAR` negatives — instalments, gift wrap, climbing courses, student discount — are
the reason this is worth stating rather than assuming. Subjects the corpus is silent on but
which sit beside something it covers are where every candidate signal failed. A calibration
run using only obviously-remote negatives would have reported a clean separation and
recommended a number.

The structural reason is that a 38-document single-retailer policy corpus is semantically
dense. Every document is fluent on-topic retail prose about outdoor equipment; so is every
question, answerable or not.

## What shipped instead: corroboration, not confidence

The one claim that does hold on this sample is weaker and one-sided: **all eight answerable
questions score lexical overlap ≥ 2, and `rentals`, `jobs` and `dogs` score exactly 0.** So
rather than asking the vector store how sure it is — which it cannot answer — `search_policy`
asks a second, independent question: *does any document in this corpus share a term with
this question at all?*

```python
if using_kb and not _corroborated(question, ...):
    return {"answerable": False, "resolution": NOT_FOUND, "chunks": [], "citations": [], ...}
```

Three decisions in that, each of which could go the other way:

- **`NOT_FOUND`, not a new refusal.** The contract vocabulary already has the right word, and
  reusing it means the tuned prompt, the Connect flow and the eval grader all need no change.
  A seventh vocabulary word would have needed six edits to say what one already said.
- **`citations` is emptied, not passed through.** This is the half of the Phase 5 failure that
  read as *evidence*. `pro-deal.md` cited under a rental question tells the customer Northwind
  considered rentals and declined; that is worse than no answer. The neighbours are still
  returned, under `uncorroborated_neighbours`, because an operator debugging retrieval needs
  them and a customer must never see them presented as support.
- **Only on the `kb` arm.** On the keyword arm the corroborating query *is* the retrieval
  query, so the check would be the same retriever agreeing with itself. A test monkeypatches
  `_corroborated` to raise, so that stays true.

**The honest cost:** this makes the knowledge base's reach partly conditional on the keyword
retriever's, which is close to the opposite of the reason to buy a vector store. All eight
paraphrases survive it — they were deliberately worded to avoid corpus vocabulary and they
still clear overlap ≥ 2 — but n=8 does not license the general claim, and a genuinely
answerable question phrased with no shared term would now be refused. That is a fail-closed
direction rather than a wrong answer, which is the right way round, and it is a real
regression in recall that the current evidence cannot size.

Of the three replacements `docs/retrieval-confidence.md` left open, this is closest to its
option 1, a grounding check on the retrieved text rather than on a score — but done
lexically and locally rather than by asking a model, so it costs no second inference call
inside an 8-second turn budget. Its option 1 in the fuller sense, a cheap model judging
whether the retrieved chunks contain an answer, remains the better long-term mechanism and
is the thing to build if this recall cost turns out to bite.

## The effective-date gate: `TURN_BOUND`

Phase 5 measured 5 of 6 turns walking straight through `search_policy`'s effective-date
check. The gate keyed on `question`, and `question` is written by the model:

| the customer says | the model retrieves with | the gate sees |
|---|---|---|
| *"is that still within your returns window"* | *"what is the returns window"* | no date-sensitive phrasing |

This is not a model behaving badly. The paraphrase is a *better* retrieval query. That is
exactly why a safety gate cannot take its input from one — and the general form of the bug
is one string doing two jobs, retrieval and adjudication, which want different inputs.

The open item proposed making the customer's text a `DEPLOYMENT_BOUND` argument. It is not:
`DEPLOYMENT_BOUND` is what the *deployment* chooses, once per environment — which corpus,
which retriever — and `caller_text` changes on every turn. Filing it there would make that
category mean two things, and the assertion that protects it ("no deployment field is ever
advertised") would then also be protecting something with completely different lifetime and
provenance. So it is a fourth category, `TURN_BOUND`:

```python
TURN_BOUND = {"search_policy": ("caller_text",)}
```

`question` stays model-facing, because it is the retrieval query and the model writes better
ones. Only the string the *gate* reads moves server-side. The turn loop passes `user_text`
— deliberately not the last transcript entry, which on a multi-round turn is the assistant's
own tool-use block — and `bind()` injects it for the one tool that declares it. A model that
tries to set `caller_text` has it dropped and its name recorded in `rejected_fields`, which
is the single most interesting thing that could appear in that audit.

The gate then reads both strings:

```python
if DATE_SENSITIVE.search(" ".join(filter(None, (caller_text, question)))):
```

Both, rather than `caller_text` alone, because the failure directions are not symmetric. A
missed gate is a wrong answer about whether a customer is still in their returns window; a
spurious one is a redundant question about a purchase date. And a caller that has not been
updated keeps exactly the old behaviour instead of silently losing the gate.

**Which is the limitation worth stating plainly: only the Connect path can populate this.**
Over MCP the caller *is* somebody else's model and there is no separate customer utterance
to bind, so `caller_text` arrives as `None` and the gate falls back to `question` — the
pre-Phase-6 behaviour, hole included. That is a property of the transport, not an oversight,
and it means the fix is complete for the shipped contact centre and partial for the MCP
surface.

## A third defect, found the way these are found

The first retrieval of the morning, against an Aurora Serverless v2 cluster that had scaled
to zero overnight, returned a `ValidationException` saying the DB instance *"is resuming
after being auto-paused. Please wait a few seconds and try again."*

`kb_hits` converted only `ResourceNotFoundException` into a typed error, so this propagated
raw. In the eval that is a stack trace. In the Connect Lambda it is an unhandled exception on
a live customer's first message of the day — and the first contact after any idle period is
precisely when it fires. `kb/vectorstore.py` already anticipated the identical condition for
`CreateKnowledgeBase`; its `warm()` exists for it. Retrieval was never given the equivalent.

Now classified and raised as `VectorStoreResuming`. A separate type from
`KnowledgeBaseUnavailable` because the operator response differs: this one means *wait*, that
one means *run `make kb`*, and one type for both sends a human to inspect a build that is
fine. The match is on the message substring, because a paused cluster and a malformed request
arrive as the same error code — narrow on purpose, so a schema mistake keeps failing
immediately instead of being relabelled an infrastructure hiccup.

**And raised on the first attempt, with no in-process wait — which is the second thing this
defect taught, and it cost a rewrite.** The first version retried twice, 1.5 seconds apart.
That is the instinct, and it is wrong twice over. This repository had already measured how
long the event takes: `load/dataapi.py` budgets **12 attempts at 5 seconds** for the identical
resume on the identical cluster, and that 60 seconds was calibrated by watching it happen. A
1.5-second wait converts a failure into a success only when the cluster was already nearly
ready. Meanwhile a synchronous Connect flow Lambda has **8 seconds for the whole turn**
(`docs/connect.md`, section 6), shared with a Converse call and possibly a second tool round —
so what the wait reliably buys is a timeout, which Connect retries anyway, after the customer
has waited the full budget for nothing.

What actually spans a resume window is one layer up, and it was already built: Connect retries
a failing invocation **up to three times**, and `orchestrator.store.replayable` with
`RETRY_WINDOW_SECONDS = 30` makes those retries idempotent instead of four charged answers to
one customer message. That ladder is worth roughly thirty seconds of wall clock, which is the
right order of magnitude. The tool's job is to fail fast and legibly so the ladder gets its
turns. The general lesson is narrower than "don't retry": a retry budget has to be sized
against the *duration of the event*, and when the event's duration is already recorded
elsewhere in your own repository, guessing at it is a choice.

## What is not closed

**The eval numbers now predate the code.** `search_policy` returns a different shape on the
`kb` arm than it did when the grid ran, so unlike the Phase 5 grader audit this cannot be
re-graded from stored replies — the model would have seen different tool results. 216 turns
in `evals/output/results.json` and every table in `docs/eval-results.md` describe the
pre-Phase-6 tool layer. The minimum honest repair is a re-run of the
`unanswerable_invents_a_policy` case, 12 turns, to show the corroboration gate kills the
sonnet silence-as-negative failure, with a note that the other 204 predate the change. That
re-run has not happened: the estate was torn down first, so it now requires rebuilding the
knowledge base, and it is real Bedrock spend on a learning project that has been deliberately
shut down. Stated rather than quietly left, because a published accuracy table that no longer
describes the code is the kind of drift this project has spent five phases refusing to ship.

**The recall cost of corroboration is unmeasured**, as above.

**So is the cold-start latency corroboration adds to the `kb` arm, and the call count is
larger than it sounds.** Before Phase 6, `load_corpus` was reachable only from
`_keyword_hits`; the `kb` arm never touched S3 at all. The corroboration check calls
`_keyword_hits`, so now it does. `load_corpus` does one paginated `list_objects_v2` and then
**one sequential `get_object` per object** — the loop has no concurrency — and v2 is 38
documents each with a `.metadata.json` sidecar, so the first policy question in a fresh
container pays roughly **77 round trips** before the tool answers, inside the same 8-second
block ceiling. On a cold container that lands on the same turn that may also be paying for an
Aurora resume, which is the compounding case. It is memoized per process, so it is one turn
per container and free thereafter, and nobody ever timed it: the estate was torn down first.
If it does bite, the fix is not to drop the check — it is to load concurrently, or to ship the
corpus in the deployment package, since these are 38 small markdown files that change when a
policy changes rather than per-request data.

**Phase 5's other three open items are untouched:** n=8 per cell is underpowered, the
date-gate case has n=1, and the eval never exercised `narrow_by_verification` or the
two-attempt cap.

## Tests

24 new tests, all offline, 260 passing in total. The ones carrying the argument rather than
covering a line:

- `test_neighbours_with_no_shared_term_are_not_an_answer` — the Phase 5 rental question,
  verbatim, against a fake KB that returns a neighbour for everything.
- `test_a_question_the_corpus_shares_terms_with_still_answers` — the same fake KB, the same
  corpus, a different question, the opposite outcome. Together these prove the gate
  discriminates rather than blanket-refusing, which a single test cannot.
- `test_an_uncorroborated_neighbour_is_never_cited` — the half that reads as evidence.
- `test_the_keyword_arm_is_not_asked_to_corroborate_itself` — enforced by making
  `_corroborated` raise.
- `test_a_paraphrase_cannot_route_around_the_gate` — the exact two strings from the smoke run.
- `test_a_model_supplied_caller_text_is_dropped_not_honoured` — the hole reopened through an
  argument.
- `test_no_caller_text_is_indistinguishable_from_never_passing_one` — so the tool never grows
  a third state for "bound, but empty".
- `test_a_genuine_validation_error_is_not_retried` — the message match stays narrow, so a
  schema mistake is not relabelled as infrastructure.
- `test_it_does_not_spend_the_turn_budget_waiting` — the fail-fast decision as an assertion
  instead of a comment. The fake is handed four consecutive resume errors and the test demands
  exactly one call, and `time.sleep` is monkeypatched to *raise* rather than to no-op, so
  reintroducing a wait fails the suite instead of passing quietly.
