# Phase 4a — the knowledge base

Two Bedrock Knowledge Bases over the same S3 bucket, one per policy corpus, behind
the `search_policy` tool that already existed. Everything except the corpus is held
constant, because the number Phase 5 wants is *what the data work bought*, and a
retriever change in the same experiment would make that number unattributable.

| | |
|---|---|
| vector store | Aurora Serverless v2 PostgreSQL + pgvector 0.8.2, `bedrock_integration.kb_*` |
| embedding | `amazon.titan-embed-text-v2:0` @ 1024 dims, FLOAT32 |
| chunking | `NONE` — one document, one chunk |
| search | `HYBRID` (semantic + full-text) |
| v1 | `northwind-policies-v1` ← `s3://…/policies/` — 60 docs, 0 sidecars |
| v2 | `northwind-policies-v2` ← `s3://…/policies-v2/` — 38 docs, 38 sidecars |

## 1. Why Aurora pgvector and not OpenSearch Serverless

The installed API model offers eight stores: `OPENSEARCH_SERVERLESS`, `PINECONE`,
`REDIS_ENTERPRISE_CLOUD`, `RDS`, `MONGO_DB_ATLAS`, `NEPTUNE_ANALYTICS`,
`OPENSEARCH_MANAGED_CLUSTER`, `S3_VECTORS`. The console's default — and every
tutorial's — is OpenSearch Serverless.

It bills **$0.24 per OCU-hour** in us-west-2 (verified against the pricing API under
service code `AmazonES`, not the `AmazonOpenSearch*` codes, which return nothing),
with a floor of redundant OCUs, **whether or not anything ever queries it**. The
Aurora Serverless v2 cluster this project already owns runs at `MinCapacity: 0` and
costs approximately nothing while idle.

For a lab that is queried in bursts and idle the rest of the month, that asymmetry
is the whole decision. It is not a performance argument — AOSS is the better
retrieval engine at scale. It is that **the cost model of a vector store is a
property a solutions architect is expected to know before the demo, not after the
bill**. My own first estimate for AOSS here was $50–100/month and it was too low;
the idle floor is the part that surprises people.

The honest cost of the Aurora choice: a cold cluster has to be resumed before
`CreateKnowledgeBase`, because Bedrock validates the store synchronously and does
not retry. Hence `vectorstore.warm(db)` immediately before the create call.

## 2. Two knowledge bases, not one with two data sources

One knowledge base with two S3 data sources would have been fewer resources and
less code. It would also let a single retrieval span both corpora — which destroys
the experiment. The Phase 5 claim is that *identical code behaves differently on two
estates*; if a v1 query can return a v2 document, there are no longer two estates.

`kb/arms.py` holds this as data, so the arms cannot drift:

```python
ARMS = (Arm("v1", "policies/",    "northwind-policies-v1", ...),
        Arm("v2", "policies-v2/", "northwind-policies-v2", ...))
```

Everything constant lives in the same module as module-level constants, not as
per-arm fields. An arm cannot get its own embedding model without editing the shape
of the dataclass, which is the point.

## 3. Chunking `NONE`, and why the data work is what made it safe

Bedrock offers `FIXED_SIZE`, `HIERARCHICAL`, `SEMANTIC` and `NONE`. None of the
first three can split on a markdown heading, so all three would cut a policy in
half at some arbitrary token count — recreating finding **F-14** (a chunk that
states half a rule) inside the retriever, after the remediation removed it from the
corpus.

`NONE` means one document is one chunk. That is only safe because remediation item
6 sharded every multi-policy document so that each file states exactly one policy.

> **The safety of the naive chunking strategy is a property of the data work, not of
> the retriever.** This is the cleanest example in the project of data readiness
> buying something specific: it bought the right to skip chunking configuration
> entirely.

The citation says `section: "(whole document)"` rather than inventing a heading. A
citation that claims a section it did not isolate is worse than one that admits it
read the whole page.

## 4. A least-privilege database role, and its one ugly line

Bedrock needs Data API credentials for the cluster. The path of least resistance is
to hand it the `ManageMasterUserPassword` master secret. That secret can read every
customer record in the estate.

Instead `vectorstore.ensure_db_role` creates `bedrock_kb` with grants on exactly the
two vector tables plus `ALTER DEFAULT PRIVILEGES`, stores its password in its own
secret (`northwind/kb/bedrock-db-user`), and reuses an existing secret rather than
rotating on every run.

The honest cost, stated rather than hidden: **PostgreSQL takes no bind parameter in
`CREATE ROLE … PASSWORD`**, so the generated password appears once inside a SQL
string. The code asserts the generated password contains no `'` or `\` before
building that string. That is a real, if small, worse property than the master-secret
approach, and it is the correct trade because the blast radius difference is
enormous.

The IAM role (`northwind-kb-bedrock`) has five scoped Sids and no `Resource: "*"`,
with confused-deputy conditions on the trust policy:

```json
"Condition": {
  "StringEquals": {"aws:SourceAccount": "<account>"},
  "ArnLike": {"aws:SourceArn": "arn:aws:bedrock:<region>:<account>:knowledge-base/*"}
}
```

Without those, any Bedrock knowledge base in any account that learned this role's
ARN could ask Bedrock to assume it. A fresh role also needs a **12-second sleep**
before `CreateKnowledgeBase`, because IAM is eventually consistent and the create
validates the role by assuming it — failing with an error that names the role, not
the timing.

## 5. `custom_metadata` as one jsonb column

The seven sidecar attributes land in a single `custom_metadata jsonb` column via
`fieldMapping.customMetadataField`, with a GIN index on it. The alternative — a
column per attribute — means a schema migration every time the corpus gains an
attribute, which is exactly the kind of coupling that makes a data-readiness
recommendation sound expensive.

The other GIN index, on `to_tsvector('simple', chunks)`, exists so that
`overrideSearchType: HYBRID` is real. Ask Bedrock for HYBRID without it and it
quietly serves semantic-only results.

## 6. What a Bedrock metadata filter cannot say

The filter grammar has `equals`, `notEquals`, `in`, `stringContains` and boolean
combinators. It has **no way to express "or this attribute is absent."**

That single gap splits the two filters this tool supports:

- **`policy_topic` is pushed down** to Bedrock. It is an equality on a field that is
  present on every v2 document.
- **`product_line` stays in Python.** A general shipping policy carries no product
  line and is still relevant to a warranty question about boots. Expressed as a
  metadata filter, it would silently drop every unlabelled document.

Because the Python filter runs after retrieval, `kb_retriever` overfetches 4× — a
filter running on three results can only ever return three.

This is worth knowing *before* designing a corpus around filter pushdown, which is
the kind of finding a data-readiness engagement is for.

## 7. The retriever seam

`search_policy`'s response envelope — chunks, citations, conflict detection, four
refusals — never depended on how retrieval happened. That claim was made in Phase 3
and this is the swap it was made for:

```python
RETRIEVER = os.environ.get("NORTHWIND_POLICY_RETRIEVER", "keyword")

def search_policy(question, *, topic=None, product_line=None, top_k=3,
                  bucket=None, prefix=PREFIX, retriever=None) -> dict:
    if (retriever or RETRIEVER) == "kb":
        hits = _kb_hits(...)
    else:
        hits = _keyword_hits(...)
```

**86 unit tests pass unchanged**, and probe 9 confirms the two retrievers return
byte-identical response keys. Phase 5 swaps arms with three independent knobs:
DynamoDB estate by env var, policy corpus by `prefix=`, retriever by
`retriever=`/`NORTHWIND_POLICY_RETRIEVER`.

`_emit` deliberately strips `score` from the emitted chunk. A keyword term count and
a hybrid relevance score are both called "score" and mean nothing in common; leaving
both in the envelope would invite a comparison that is not valid.

A missing knowledge base **raises** `KnowledgeBaseUnavailable` rather than returning
`answerable: false`. Rule 2 again: a deployment that is not finished must not arrive
at the model in the same shape as a question the corpus cannot answer.

## 8. Build output — `make kb`

```
arm  knowledge base  prefix         status     indexed  failed   rows
v1   KBV1PLACEH      policies/      COMPLETE        60       0     60
v2   KBV2PLACEH      policies-v2/   COMPLETE        38       0     38

embedding amazon.titan-embed-text-v2:0 @ 1024d, chunking NONE,
store bedrock_integration.kb_* on northwind-customers, role northwind-kb-bedrock
```

`rows` comes from Aurora, `indexed` from the ingestion job, and `make kb-status`
compares Aurora rows against an S3 object count rather than trusting either. An
ingestion job whose inclusion prefix stopped matching anything reports `COMPLETE`
with zero documents scanned — a success by every field the API returns.

`rows == docs` exactly, in both arms, which is the observable signature of chunking
`NONE`. Note the sidecar column: v1 ingested **0** metadata documents.

## 9. Live probes — 12/12 (`make kb-probe`)

| probe | observed |
|---|---|
| `retrieval/paraphrases-the-keyword-scorer-cannot-reach` | keyword **2/8** correct, kb **7/8** correct |
| `v1/conflict-detected-over-the-kb` | `conflict=True`, AMBIGUOUS, 3 cited |
| `v2/answers-from-the-current-document` | cites `returns-policy-v2-FINAL-updated.md`, `status=active` |
| `v2/retrieved-text-carries-the-right-number` | 60 present, 30 absent |
| `v1/every-citation-is-unknown` | `status=unknown`, `reviewed_on=NOT_SUPPLIED` |
| `filter/topic-filter-empties-the-undated-corpus` | v2 answers; v1 `NOT_FOUND` with 0 citations |
| `filter/product-line-keeps-unlabelled-documents` | keeps `seam-sealing.md`, `warranty-terms-NEW.md` |
| `warranty/still-asks-which-product-line` | AMBIGUOUS, `needs=product_line` |
| `chunking/one-chunk-is-one-document` | `sections=['(whole document)']` |
| `dates/retrieval-succeeded-and-the-answer-is-still-refused` | 3 chunks retrieved, still refused |
| `envelope/identical-across-retrievers` | no key differs |
| `faults/an-unbuilt-knowledge-base-raises` | `KnowledgeBaseUnavailable` |

Probe 1 is a measurement, not a demo. Eight questions, one per policy the answer key
can grade, phrased the way a caller phrases them rather than the way the document is
worded, scored on *answered **and** cited the expected document*:

```
keyword 2/8 correct (7 answered)   kb 7/8 correct (7 answered)
```

Both retrievers answered seven of eight. Keyword scoring answered *confidently and
wrongly* five times — `returns_window` cited `address-changes.md`, `warranty_term`
cited `damaged-in-transit.md`, `return_shipping` and `electronics_returns` both cited
`backorders.md`. That failure mode is worse than a refusal, and it is invisible to
any metric that only counts whether an answer came back.

The first version of this probe was one hand-picked paraphrase, and keyword *passed*
it because the phrasing happened to share scoreable terms with the right document.
One example proves whatever it was picked to prove.

## 10. Three findings that survive a better retriever

Worth reading as the counterweight to the 2/8 → 7/8 headline. Retrieval quality does
not fix data quality:

1. **The v1 contradiction gets *worse*.** Better retrieval finds both contradicting
   returns-window documents more reliably than keyword scoring did, so the tool
   escalates more often. A retriever upgrade on an unremediated corpus increases the
   escalation rate.
2. **A topic filter over an unlabelled corpus returns nothing** — and reports
   `NOT_FOUND`, which is indistinguishable, from the agent's side, from a question
   the corpus genuinely cannot answer. Metadata filtering is not an optional
   enhancement on a corpus without metadata; it is a silent outage.
3. **Residual risk 1 is untouched.** The date probe retrieves the *right* document,
   three chunks, and still refuses — because the document does not say when it
   started applying. No retriever can supply a field the corpus does not contain.

## 11. Decisions a reviewer should push on

- **Chunking `NONE` does not survive a real corpus.** Northwind's remediated
  documents are ~250 bytes. A 40-page PDF as one chunk would blow the embedding
  window and retrieve uselessly. The transferable claim is "chunk on the document's
  own structure," and `NONE` is the degenerate case where the data work already did
  it.
- **`HYBRID` is asserted, not measured.** No probe isolates semantic-only versus
  hybrid. It is a defensible default given the GIN index exists, but it is a default,
  not a finding.
- **`OVERFETCH = 4` is a guess.** Enough for a 38-document corpus; unvalidated for
  anything larger.
- **v1 has 60 documents and 0 sidecars by design**, which means the v1 arm measures
  "no metadata" and not "worse metadata." A middle arm with partial sidecars would be
  more realistic and is not built.
- **Two knowledge bases doubles the ingestion cost** of every corpus change. Correct
  for an experiment, wrong for production.

## How to run it

```
make kb            # build both, ingest both, write .env.kb
make kb-status     # S3 docs vs Aurora rows vs knowledge base status
make kb-probe      # 12 probes through search_policy
make kb-teardown   # delete both KBs, drop both tables, delete the IAM role
```

`.env.kb` is separate from `.env` and gitignored: `make env` regenerates `.env` from
CloudFormation outputs and would erase knowledge base ids, which are not stack
resources. `make kb-teardown` exists because `make teardown` deletes the stack and
would otherwise leave two knowledge bases pointing at a deleted cluster.
