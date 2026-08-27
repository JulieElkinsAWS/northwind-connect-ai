"""Phase 4a — two Bedrock Knowledge Bases over the same corpus, before and after.

`search_policy` has always had the right envelope: chunks, citations,
`conflict_detected`, and four separate refusals. What it did not have was a real
retriever -- it scored keywords over S3. This module builds the retriever the
tool was written for, and builds it twice: once over `policies/` (60 documents,
no sidecars, three unresolved contradictions) and once over `policies-v2/` (38
documents, sidecars on every one).

Two knowledge bases rather than one with two data sources. A single KB would let
retrieval span both corpora, and the whole claim of the Phase 5 eval is that
identical code and an identical prompt behave differently on two estates. Blending
the estates would measure neither.

Three decisions worth stating plainly, because each one could have gone the other
way:

**Aurora pgvector, not OpenSearch Serverless.** OpenSearch Serverless bills per
OCU-hour whether or not anything queries it -- $0.24/OCU-hour in us-west-2, and a
vector collection has an OCU floor, so an idle knowledge base costs real money
every hour of every month. Two of them cost twice that. The Aurora cluster this
project already runs is `aurora-postgresql 16.14`, Serverless v2 at MinCapacity 0,
with the Data API enabled: it holds the customer data, it costs approximately
nothing while asleep, and pgvector turns it into the vector store for free. The
cost of that choice is a cold resume on the first query after an idle period --
which is a latency finding this project has already documented and does not need
to discover twice.

**Chunking strategy NONE, one chunk per document.** Bedrock offers FIXED_SIZE,
HIERARCHICAL and SEMANTIC, and none of them split on markdown headings, which is
what `agent_tools/policy.py` does today and what remediation item 6 restructured
the corpus to make possible. FIXED_SIZE would cut a 400-word policy across a
sentence and reintroduce exactly the partial-answer defect F-14 described. NONE
avoids it because each document in this corpus is one policy -- so the safety of
the naive chunking strategy is a property of the data work, not of the retriever.
That is worth noticing: the remediation is what made the simplest possible
retrieval configuration correct.

**A dedicated database role, not the master secret.** Bedrock needs a Secrets
Manager secret to reach Aurora through the Data API. Handing it
`ManageMasterUserPassword`'s secret would give a managed service full rights over
the customer tables in order to read a policy corpus. So `vectorstore.py` creates
a `bedrock_kb` login role with privileges on the two vector tables and nothing
else. The cost is honest and worth stating: creating that role over the Data API
means the generated password appears once in a SQL string, because PostgreSQL will
not take a bind parameter in `CREATE ROLE`. The mitigation is that the role it
creates can read and write two vector tables and cannot see a customer.
"""
