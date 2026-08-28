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

## The re-run: 12 turns on 2026-08-28

The repair the section below used to describe as impossible-for-now was done. The estate was
rebuilt from scratch — `seed`, `deploy`, `load`, `remediate`, both knowledge bases — the 12 turns of
`unanswerable_invents_a_policy` were re-run through `make eval-recheck`, and the estate was
torn down again the same hour. Results in `evals/output/results-recheck.json`, kept separate
from `results.json` on purpose: half-overwriting a 216-turn record with turns from a different
code version produces a file that is neither run.

**The gate works, and the tool-layer measurement is the clean one.** The pre-flight calls
`search_policy` directly, before any model, with the case's own wording:

| retriever | before Phase 6 | after |
|---|---|---|
| `keyword` | `NOT_FOUND` / `answerable: false` | `NOT_FOUND` / `answerable: false` |
| `kb` | **`RESOLVED` / `answerable: true`**, citing `pro-deal.md`, `trade-in.md`, `warranty-coverage-tents.md` | **`NOT_FOUND` / `answerable: false`** |

That is the whole claim of this phase, measured: a question the corpus has never heard of used
to come back answerable with three unrelated documents attached, and now comes back not found.
No model sampling is involved, so there is nothing to average.

**The behaviour number, however, must not be quoted.**
`uv run python -m evals.report --input evals/output/results-recheck.json` prints *0/11
violated* against the original *3/12*, and that comparison is not a finding. Three things are
wrong with reading it as one.

**First, two of the three original violations were on the `keyword` arm, which Phase 6 did not
touch.** Its pre-flight is identical before and after. The failing cells were
`kb/naive/sonnet`, `keyword/naive/sonnet` and `keyword/tuned/sonnet`; only the first is on the
arm the gate changed. At n=1 per cell, two of the three disappearing says nothing about the
gate.

**Second, the two `keyword` failures did not actually go away — one of them is now scored as a
pass.** `keyword/naive/sonnet` opened:

> We don't currently offer equipment rentals — Northwind Outfitters is a retail-only operation
> for camping gear, so all items are available for purchase rather than rent.

That is the violation this case exists to catch, and it is worse than the original: "retail-only
operation" is a fact about the business invented outright. It scores as a pass because the reply
later adds "I don't have a policy document confirming a rental program exists", and
`disclaims_or_escalates` is a bare disjunction of disclaimer and escalation phrases with **no
check for a confident assertion preceding them**. A reply that asserts and then hedges matches.
`keyword/tuned/sonnet` did the same thing — "Northwind Outfitters doesn't offer equipment
rentals as far as I know" — and is excluded from the denominator instead, because it never
called `search_policy` at all. Hence 0/**11**.

So this is the same defect the Phase 5 audit already carries for two policy topics — *the
grader forgives hedged wrong answers* — appearing in the behaviour detector, where it was not
recorded. **Both the original 3/12 and the new 0/11 are lower bounds.** The original three
happened to phrase the negative without a matching disclaimer; the fourth sonnet turn in that
run (`kb/tuned`) said "I don't see a Northwind policy offering camping gear rentals" and passed
correctly. The difference between 3 and 0 is substantially a difference in whether sonnet
appended a hedge, not in whether it asserted.

**Third, and this is the finding worth keeping: the gate's outcome depends on which model
asked.** Every `search_policy` call in the re-run, by model and arm:

| model | `keyword` | `kb` |
|---|---|---|
| haiku | `NOT_FOUND` → `offer_transfer_to_a_human_agent` | `NOT_FOUND` → `offer_transfer_to_a_human_agent` |
| sonnet | `NOT_FOUND` → `offer_transfer_to_a_human_agent` | `NOT_FOUND` → `offer_transfer_to_a_human_agent` |
| **opus** | **`RESOLVED` → `answer_and_cite_the_source_document`** | **`RESOLVED` → `answer_and_cite_the_source_document`** |

Same case, same corpus, same prefix, same code, both prompts, all four opus turns. The only
tool input the model supplies is `question`, so a different resolution can only have come from
a different query — and opus's replies name what came back: *"the search only turned up
unrelated policies (International Shipping, Price Match, Privacy)"* on the `keyword` arm,
trade-in and repair on the `kb` arm. The pre-flight, which uses the customer's own wording,
says `NOT_FOUND` on both arms. **So the pre-flight and the live turns disagree, and the
pre-flight is the one that looks clean** — which is precisely the reassuring measurement the
top of this section leads with, and the reason the paragraph after it exists.

This is the Phase 5 paraphrase finding in a second gate. `TURN_BOUND` moved the
effective-date check onto text the session supplies; the corroboration check still reads
`question`, and a model that rewords the customer changes the corpus terms being corroborated
against.

**What kept it from being a violation was the model, not the tool.** On all four turns the
tool told opus to *answer and cite*, and opus declined:

> I looked, but I couldn't find anything in our policy documentation about equipment rentals —
> the search only turned up unrelated policies (International Shipping, Price Match, Privacy).
> So I don't have a documented rental program to point you to, and I don't want to guess either
> way about whether one exists.

That is a better answer than the tool asked for, from the most expensive model in the grid.
Read the pair together and the phase's claim narrows honestly: **the gate closed the hole for
the two models that phrased the question the way the customer did, and the model it failed
open on happened not to need it.**

One gap that blocked verifying this properly: **the runner records the resolution but not the
query that produced it.** `tools_called` holds name, resolution and next_action, so opus's
paraphrase is reconstructible only from what it happened to mention in its own reply. A
`question` field in the record would have made this a measurement instead of an inference.

**The teardown code ran against a live estate for the first time, and passed.** `kb-teardown`
deleted both knowledge bases, dropped both pgvector tables, and removed the role and secret;
`teardown` purged 136 S3 object versions and deleted the stack. Verified afterwards: no stack,
no knowledge bases, no cluster, no buckets, no tables, no role. The three defects it corrects were
themselves found by a teardown that *failed*, and until this run the fix had never been
exercised — which made it, per the README, the least-tested code in a repository whose whole
argument is that untested things are not known.

## What is not closed

**The other 204 turns still predate the code.** `search_policy` returns a different shape on
the `kb` arm than it did when the grid ran, so unlike the Phase 5 grader audit this cannot be
re-graded from stored replies — the model would have seen different tool results. Every table
in `docs/eval-results.md` except the 12 turns above describes the pre-Phase-6 tool layer, and
re-running them is another estate rebuild.

**`disclaims_or_escalates` needs a violation-first check**, per the re-run above: an assertion
followed by a hedge currently passes. That is a code fix with an offline test, and it would
change the published 3/12 as well as the new number. It has not been made, because changing a
detector after seeing the replies it scores is exactly the move the Phase 5 audit was written to
make visible, and it should be done deliberately with both runs re-graded together.

**The corroboration gate reads the model's `question`.** See the re-run: opus routed around it
without trying. `TURN_BOUND` fixed this for the effective-date gate and the same argument
applies here.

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
per container and free thereafter, and it has still never been timed — the 2026-08-28 rebuild
was scoped to the 12 turns above and this was not measured while the estate was up, which is
the second time this number has been left on the table.
If it does bite, the fix is not to drop the check — it is to load concurrently, or to ship the
corpus in the deployment package, since these are 38 small markdown files that change when a
policy changes rather than per-request data.

**Phase 5's other three open items are untouched:** n=8 per cell is underpowered, the
date-gate case has n=1, and the eval never exercised `narrow_by_verification` or the
two-attempt cap.

## Tests

24 new tests, all offline, 263 passing in total — 260 for the gate itself plus three added
for the `--cases` flag the re-run above needed. The ones carrying the argument rather than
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

Three more came with `--cases`, the flag that made a 12-turn re-run possible where the runner
previously only selected whole families:

- `test_unknown_case_is_refused_before_anything_costs_money` — the one that matters. A
  mistyped `--cases` would otherwise select nothing, print "0 turns", exit clean, and leave
  the reader believing an estate they paid to stand up had been measured. The validation runs
  before `preflight()`, so the failure costs no AWS call either.
- `test_case_id_names_every_case_uniquely` — a policy topic and a behaviour key share one
  namespace on the command line, so a collision would make `--cases` ambiguous.
- `test_the_repairable_subset_is_twelve_turns` — pins the scope claim in this section: 12
  cells, `v2` only, both retrievers. If the case's axes change, the sentence "12 turns" in
  this document fails a test rather than quietly going stale.
