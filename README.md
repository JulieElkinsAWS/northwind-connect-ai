# Production AI Engineering Bridge Lab

A working reference implementation of a customer-service AI agent on AWS — Amazon
Connect in front, Amazon Bedrock behind, a fail-closed tool layer in between — built on
a **deliberately broken** synthetic data estate so that the data problems are the point
rather than an inconvenience.

It exists to answer one question end to end: *what actually has to be true about a
company's data before you can put a model in front of its customers?* Every phase is
written up with what it found, including the parts that contradicted the design.

Everything here is synthetic. There is no real customer data in this repository or in
the account it deploys to.

---

## The finding that justifies the whole thing

Phase 5 crossed four axes — model × prompt × corpus × retriever — into 24 cells and ran
216 turns against live Bedrock, grading against a held-back answer key.

**The wrong-answer rate was 0% in all 24 cells. What prevented every wrong answer was
the tool layer, not the prompt and not the model.** On the dirty corpus, 82 of 91
abstentions are a model relaying `search_policy`'s refusal — the contradictory corpus
never reached the model as an answer, so the model never had the chance to pick the
wrong number out of it.

The corresponding accuracy numbers say where the leverage is:

| axis | change | accuracy |
|---|---|---|
| **corpus** (dirty → remediated) | data readiness | **5% → 77%** |
| retriever (keyword → KB) | tool configuration | 33% → 49% |
| model (haiku → opus) | model selection | 27% → 52% |
| prompt (naive → tuned) | prompt configuration | 43% → 40% |

Cleaning the corpus was worth more than the model, the prompt and the retriever
combined. The prompt axis did nothing measurable. Four of the five predictions recorded
*before* the run — in [`evals/__init__.py`](evals/__init__.py) — missed, and
[`docs/eval-results.md`](docs/eval-results.md) scores them as they landed.

Three further findings that only running the grid could produce:

- **A latent production outage.** Sonnet and Opus reject `temperature` *and* `topP` on
  Converse; only `maxTokens` is accepted. The turn loop hard-coded `temperature` and the
  model id is a single environment variable, so a model swap would have thrown
  `ValidationException` on every customer turn. 144 of 216 turns failed on the first run
  and that is how it was found.
- **A retriever that silently disarms a prompt rule.** The knowledge base practically
  never returns `NOT_FOUND`, and the prompt's safety rule for unanswerable questions is
  conditioned on `answerable: false`. Dead code. Phase 6 then found the reason is worse
  than a missing floor: under HYBRID the score a floor would test is
  [a function of rank, not relevance](docs/retrieval-confidence.md) — and under SEMANTIC
  it is a distance sorted backwards, which Phase 6 got wrong first time and corrected.
- **A grader that was wrong 26 times out of 216.** Every correction moved in the models'
  favour. The audit is written up in full, because an eval that is not audited is a
  random number generator with a methodology section.

---

## What's in here

```
seed/          Generates the broken "before" estate and a defect ledger (the answer key)
infra/         CloudFormation: Aurora Postgres, six DynamoDB tables, S3.
               COMPLIANCE.md triages the 17 cfn-guard findings.
load/          Loads seed data into live AWS, stripping answer-key fields on the way
remediate/     Builds the clean v2 estate from the dirty one. Never writes to v1.
agent_tools/   The tool layer: contracts, fail-closed paths, no bare nulls
kb/            Two Bedrock Knowledge Bases on Aurora pgvector, one per corpus version
mcp_server/    The same tools over MCP, with identity bound out of the schema
orchestrator/  The shared turn loop the Connect Lambda and the eval both call
connect/       Contact centre: instance, Lex bot, contact flow, three Lambdas
lambdas/       The three handlers: chat_start, agent_turn, lex_transcribe
evals/         The 24-cell grid, the marker-based grader, the report
tools/         Probes — one per layer, each driving the real thing, not a mock
tests/         263 unit tests, no AWS calls
docs/          One write-up per phase — read these
```

### The write-ups

Read in this order. Each one says what the phase found, not just what it built.

| doc | phase | what it covers |
|---|---|---|
| [`profiling-worksheet.md`](docs/profiling-worksheet.md) | 2 | The queries used to profile the estate blind |
| [`profiling-results.md`](docs/profiling-results.md) | 2 | What they returned |
| [`data-readiness-assessment.md`](docs/data-readiness-assessment.md) | 2 | 17 findings, and a three-week pilot scoped so the severe ones cannot fire |
| [`remediation-manifest.md`](docs/remediation-manifest.md) | 3 | What was fixed, and §4: what remediation *cannot* fix |
| [`tool-contracts.md`](docs/tool-contracts.md) | 3.3 | What the tool layer does about §4 |
| [`mcp-server.md`](docs/mcp-server.md) | 3.4 | Exposing the tools without exposing the identity |
| [`knowledge-base.md`](docs/knowledge-base.md) | 3.5 / 4a | Two knowledge bases, one per corpus |
| [`connect.md`](docs/connect.md) | 4b | `StartChatContact` as the trust boundary |
| [`eval-results.md`](docs/eval-results.md) | 5 | The 216 turns, the grader audit, the predictions scored |
| [`retrieval-confidence.md`](docs/retrieval-confidence.md) | 6 | Why the fix Phase 5 recommended cannot be built |
| [`tool-layer-gates.md`](docs/tool-layer-gates.md) | 6 | What replaced the floor: a lexical corroboration gate |

One more that is a design and not a write-up, labelled as such in its own first line:
[`a2a-design.md`](docs/a2a-design.md) — Phase 4c, argued before any of it is built.

---

## Three design rules that carried the project

**1. The data estate is broken on purpose, and the answer key is held back.**
`seed/` plants specific defects — contradictory policy documents with overlapping
effective dates, duplicate customers, unparseable phone formats — and records each one
in `seed/output/defect_ledger.json`. The Phase 2 assessment was written *without*
opening the ledger, then scored against it. Answer-key fields are `_`-prefixed and
`load/main.py` strips them before anything reaches AWS.

**2. Fail closed, at the tool layer, not in the prompt.**
No bare nulls — a model shown `tracking_number: null` will invent a promise about a
number that will never exist. Every tool returns an explicit status and a `next_action`.
A tool that returns no content is a constraint; a prompt instruction is a request. Phase
5 measured the difference and the constraint won.

**3. Identity is bound out of the schema, not asked for.**
`customer_id` is never a model-facing parameter. The model cannot ask for a field it has
no way to receive, which is a loop with no exit — and in the eval, all six replies
handled a missing selector correctly, including on the naive prompt.

---

## Which JD pillars this exercises

Built against the AWS **Applied AI Solutions Architect** role (AI Velocity Team, Amazon
Connect AI focus), so the axes are deliberately the ones that role is asked about:

| pillar | where it lives | measured in Phase 5 |
|---|---|---|
| Model Selection | `orchestrator/turn.py` | haiku / sonnet-5 / opus-5, plus the `temperature` outage |
| Prompt Configuration | `orchestrator/prompts.py` | naive vs tuned — no measurable difference |
| Tool Configuration | `agent_tools/`, `mcp_server/`, `kb/` | keyword vs Bedrock KB retrieval |
| Customer Data Readiness | `seed/`, `load/`, `docs/` | the dominant axis, by an order of magnitude |

---

## Running it

Requires Python 3.13, [`uv`](https://docs.astral.sh/uv/), and AWS credentials for an
account you don't mind creating billable resources in.

```bash
make help          # every target, with what it does
make test          # 263 unit tests, no AWS calls, no credentials needed
```

The tests are the honest entry point — they run offline and cover the normalizers, the
tool contracts, the prompts, the store, the Connect flow and the whole eval grader.

To stand the estate up for real, in order:

```bash
make whoami        # confirm which account and region you are about to deploy into
make seed          # generate the broken estate locally
make deploy        # CloudFormation: Aurora, DynamoDB, S3
make env           # write .env from the stack outputs
make load          # load seed data (answer keys stripped)
make remediate     # build the clean v2 estate; never writes to v1
make probe         # 21 probes against the live tool layer
make kb            # two Bedrock knowledge bases on Aurora pgvector
make connect       # contact centre: instance, Lex bot, flow, Lambdas
make eval          # the 24-cell grid against live Bedrock
make eval-report   # re-render the tables from the stored results, no Bedrock calls
```

**This costs real money.** Aurora Serverless, two Knowledge Bases, a Connect instance
and 216 Bedrock turns. `make teardown`, `make kb-teardown` and `make connect-teardown`
exist for a reason — run them when you're done. Region is set in the `Makefile`
(`AWS_REGION ?= us-west-2`) and deliberately never in `~/.aws/config`.

Two things about winding it down that are easy to get wrong:

- **Run `make kb-teardown` *before* `make teardown`.** The pgvector tables live inside
  the Aurora cluster, so deleting the stack first orphans both knowledge bases with no
  vector store left to clean up.
- **`make connect-teardown` deliberately leaves the Connect instance standing** — it says
  so — and the instance is what holds any claimed phone number. A claimed number bills
  monthly whether anyone calls it or not, so check `aws connect list-phone-numbers-v2`
  and release what you find before deleting the instance.

**Do not trust `make cost` immediately after a run.** Cost Explorer settles 24–48 hours
behind, so the table right after `make eval` shows a fraction of what the grid actually
cost, and it is account-wide rather than project-scoped. A small number there means "ask
again in two days", not "that was cheap".

`.env`, `.env.kb` and `.env.connect` are generated from stack outputs and are gitignored:
every value in them names a resource in one specific account, so a committed copy is a
file that is wrong for everybody except the person who generated it.

### If you're reading the code, not running it

- Start with [`docs/eval-results.md`](docs/eval-results.md) — it is the phase that tested
  every claim the earlier ones make.
- `agent_tools/__init__.py` states the three tool-layer rules so nobody has to infer them.
- `evals/output/results.json` and `results-recheck.json` are committed on purpose. They are
  the only generated files here that `make seed` cannot reproduce: they are what three
  specific models said on two specific days, and they are the evidence behind every number
  in the write-ups. The recheck file is 12 of those turns, re-run after Phase 6 changed the
  tool layer under them.

---

## Notes for readers

**Account and resource identifiers are placeholders.** `111122223333` throughout is the
AWS documentation placeholder. The VPC and subnet IDs in the `Makefile`, the
knowledge-base IDs in `docs/knowledge-base.md` and the contact-flow ID in
`tests/test_flow.py` are all substituted too. Anywhere you see one it named a real
resource in a private dev account, so you will need to supply your own — `VPC_ID` and
`SUBNETS` are `?=` defaults precisely so you can override them from the environment.

**The PII in the seed data is invalid by construction** — the `4111-1111-1111-1111`
industry test card, a never-valid SSN, and fake phone numbers and addresses. Nothing in
this repository describes a real person. The tooling that scans for PII reports the
*pattern and the count*, never the matched value.

**Known gaps, carried openly.** No tests yet for `kb/` or `connect/instance.py`; the
eval's n=8 per cell is underpowered for the model axis; and two of the eight graded
topics report their wrong-answer rate as a lower bound because the grader forgives hedged
wrong answers — the 12-turn re-run found the *behaviour* detector has the same flaw, so
its numbers are lower bounds too. Phase 4c (A2A) is designed but not built — see
[`docs/a2a-design.md`](docs/a2a-design.md), which is explicit that it reports no
measurements.

**The Phase 5 accuracy tables describe a tool layer Phase 6 replaced** — scoped at the top
of [`docs/eval-results.md`](docs/eval-results.md). 12 of the 216 turns have been re-run
against a rebuilt estate and written up
([`docs/tool-layer-gates.md`](docs/tool-layer-gates.md#the-re-run-12-turns-on-2026-08-28),
raw records in
[`evals/output/results-recheck.json`](evals/output/results-recheck.json)); the other 204
still predate the change and are labelled as such.

That re-run is worth reading for what it found rather than for the number it produced. The
gate works at the tool layer — a question the corpus has never heard of went from
`RESOLVED` with three unrelated citations to `NOT_FOUND`. It also **does not explain the
behaviour improvement it appears to deliver**: two of the three original violations were on
the retriever arm Phase 6 never touched, one of them recurs and is now scored as a pass
because `evals/detect.py` forgives an invented negative followed by a hedge, and the gate's
outcome turned out to depend on which model paraphrased the question. The detector has
deliberately not been patched yet — changing a grader after reading the replies it scores is
the move this project's grader audit exists to make visible.

---

## Status

Phases 1 through 6 complete. **The AWS estate has been torn down** — this was built to
be built and understood, not to be operated, and leaving an Aurora cluster and two
knowledge bases running to prove they once existed is not a good reason to pay for them.

It was also rebuilt once, on 2026-08-28, for the 12-turn re-run above, and that produced a
second result worth stating: **the teardown fix ran against a live estate for the first time
and worked.** The three defects it corrects were found by a teardown that failed, and until
then the code you would rely on to stop paying was the least exercised code here. It deleted
both knowledge bases and their pgvector tables, purged 136 noncurrent S3 object versions that
`s3 rm --recursive` would have left behind, and took the stack down; verified afterwards
with no stack, no knowledge bases, no cluster, no buckets, no tables and no role left
standing.

So nothing here is live. What survives is the part that was worth keeping: the code, the
eleven write-ups, and the two results files — `evals/output/results.json`, the verbatim
replies from 216 turns against three real models on 2026-08-26, and
`results-recheck.json`, 12 of them re-run on 2026-08-28. Every number in
[`docs/eval-results.md`](docs/eval-results.md) is reproducible from the first with
`make eval-report`, and the re-run's from the second with `--input`; neither calls an AWS
API. Standing it back up is `make deploy` through
`make kb`; the seed data is deterministic, so you get the same broken estate I did.

The last measurement taken before teardown was the most useful one.
[`docs/retrieval-confidence.md`](docs/retrieval-confidence.md) is Phase 6: it went to
check the retrieval-score distribution a confidence floor would be calibrated against,
and **found that the fix Phase 5 recommended cannot be built.** HYBRID's score is
`30.5/(60+rank)` — Reciprocal Rank Fusion, position and nothing else — so the top hit is
exactly 0.5 for every query in both arms, whether the corpus answers the question or has
never heard of it. SEMANTIC's score does vary, but the answerable and unanswerable
populations overlap, so there is no cut point: the silent range straddles the answerable
one on both arms.

That document also **carries a correction to its own central claim**, which is the more
useful thing to read it for. Its first version said Titan's semantic scores are
*anti-correlated* with answerability. They are not. The `score` field under
`overrideSearchType: SEMANTIC` holds a cosine **distance** and Bedrock returns those
results **farthest-first**, so the whole result list was being read from the wrong end.
The embeddings, the index and the ranking were all fine. The conclusion survived; the
mechanism did not, and the correction is in place rather than edited away.

The Phase 5 recommendation is left standing in place with a pointer to the refutation,
for the same reason the original grades stay in `results.json`: a project that quietly
edits its wrong recommendations isn't showing its work.

Still undone: getting the corroboration gate off the model-supplied question the way the
effective-date gate already is — `TURN_BOUND` fixed one and the re-run showed the other being
paraphrased around; giving the behaviour detector a violation-first check and re-grading both
runs together; re-running the other 204 turns; and Phase 4c (A2A), which is
[designed](docs/a2a-design.md) and not built.

---

*A personal learning project. Not an AWS product, not affiliated with or endorsed by
Amazon Web Services, and not reviewed by anyone. The opinions and the mistakes are mine.*
