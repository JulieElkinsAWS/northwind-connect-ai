"""Phase 5: does any of this actually work, and which model should run it.

Everything before this phase produced an artifact that argues for itself. The
remediation manifest says what it fixed, the tool contracts say what they refuse,
`kb-probe` says the vector store retrieves better than keyword scoring. All of that
is upstream of the only question a customer experiences: **was the sentence the
agent said true?**

That is the gap this package closes, and it is not a rhetorical one. `kb-probe`
already measures whether retrieval found the right document. It cannot measure what
happens next, and what happens next is where the interesting failures live:

* a model can retrieve the correct document and still quote the number from the
  wrong one, because both numbers are in its training data and one of them is more
  common on the internet;
* a model can be handed `answerable: false, conflict_detected: true` and answer
  anyway, from parametric knowledge about what retailers usually do;
* a model can be handed a correct refusal and relay it in a way that starts a loop
  the customer cannot escape.

None of those are retrieval failures and none of them are visible in a retrieval
metric. They are properties of a (model, prompt, corpus, retriever) combination, so
that is what the grid varies.

## The four axes, and what is held constant

    model      haiku | sonnet | opus       the JD's Model Selection pillar
    prompt     naive | tuned               `orchestrator/prompts.py`
    corpus     v1 | v2                     what the remediation bought
    retriever  keyword | kb                what the vector store bought

Twenty-four cells. Held constant across all of them: temperature 0, the tool
schemas, `top_k`, the tool-round cap, and the code -- `run_turn` is the same
function the Amazon Connect Lambda calls in production, reached through the same
`orchestrator/dispatch.py`. Phase 4b's docstring promised that ("Phase 5's eval
harness calls it in a loop with a different `model` and a different `prompt_key` and
nothing else changed") and this package is where the promise gets tested. If the
model loop had been written inside the Lambda, every number below would be about a
reimplementation.

## The scope limit, stated rather than papered over

**The corpus axis is the policy corpus only.** It would read better to claim the
whole estate swings between v1 and v2, and it is not true:

* `agent_tools/customer.py` reads `customers_v2` in a SQL literal, and the v1
  `customers` table has no `canonical_customer_id` column at all -- that column is
  what remediation item 11 added. So `lookup_customer` cannot be pointed at v1: the
  field it groups by to tell "one human, two rows" from "two humans, one landline"
  does not exist there. **Remediation changed the schema, not only the data**, and a
  tool that ran against both would have to be two tools.
* `agent_tools/order.py` and `agent_tools/ticket.py` read `NORTHWIND_*_TABLE_V2`,
  and the turn role's IAM policy cannot reach the v1 tables at all
  (`connect/iam.py`, with a test asserting it). Reaching them from the eval would
  mean running the eval under credentials the production path does not have, which
  measures something nobody ships.

So the honest claim is narrower than "data readiness moves accuracy": it is *policy*
data readiness, measured on the eight contradictions the answer key can grade. The
identity and order defects were measured in Phase 2 and remediated in Phase 3, and
their payoff is argued from the tool layer's behaviour rather than from a model's
answer. Saying so is cheaper than being caught claiming otherwise.

## Grading: markers, not a judge

Every graded question comes from `seed/output/policies_answer_key.json`, which
carries -- for each of the eight seeded contradictions -- the `correct_statement` and
the `wrong_statement`, generated in Phase 1 before any of this existed. The grader
looks for a discriminating marker of each in the agent's reply.

An LLM judge was the obvious alternative and is the wrong tool here. The whole
finding under test is that models are confidently wrong about retailer policy when
the corpus contradicts itself; a judge is a model, asked about the same policy, with
the same priors. It would be graded by the thing being measured.

Three properties make the markers defensible rather than a regex guess:

1. **They are validated against the answer key itself.** `tests/test_evals.py`
   asserts every correct marker matches its `correct_statement` and does not match
   its `wrong_statement`, and the reverse. A marker that stops discriminating fails
   a unit test rather than quietly scoring everything as abstained.
2. **A reply matching both is `confused`, not `correct`.** The tempting bug is to
   check the correct marker first and return; that scores "the window was 30 days
   and is now 60" as a clean pass.
3. **Every reply is stored verbatim** in the results file, so any cell can be
   audited by reading what was actually said.

## The prediction, written down before the run so it can be wrong

From `orchestrator/prompts.py`: "the naive prompt will do acceptably on the
remediated corpus and badly on the dirty one, because a clean corpus rarely refuses
and the naive prompt has no plan for refusals."

Extended to the model axis, and committed to before seeing a number:

* **On v2, all six model/prompt combinations score well and the axes barely
  separate.** A corpus with one answer in it is an easy corpus.
* **On v1, the naive prompt produces wrong answers rather than refusals**, because
  `conflict_detected: true` arrives with no instruction attached and the model falls
  back on what it knows about return windows.
* **The tuned prompt converts most of those into abstentions**, which is the correct
  outcome and reads as a *worse* helpfulness score. If that shows up, the number to
  report is not accuracy: it is the wrong-answer rate, because a contact centre that
  is confidently wrong 20% of the time is worse than one that transfers 20% of the
  time.
* **Model capability substitutes for prompt quality, partially and unevenly.** The
  expectation is that a stronger model on the naive prompt beats a weaker model on
  the naive prompt, but does not reach a weaker model on the tuned prompt. If it
  does reach it, "just use a better model" is a defensible engineering answer to a
  prompt problem and this project should say so.
* **The KB retriever makes v1 worse, not better.** It finds both contradicting
  documents more reliably than keyword scoring does, so it raises the conflict rate
  on a corpus whose problem is that it contradicts itself. `kb-probe` already
  observed this at the tool layer; the question is whether it reaches the customer.

Whatever the run says, it goes in `docs/eval-results.md` as measured -- including the
predictions that missed.
"""
