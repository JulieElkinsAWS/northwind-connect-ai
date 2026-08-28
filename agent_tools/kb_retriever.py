"""The Bedrock Knowledge Base retriever, shaped to fit the tool that already exists.

`search_policy` was written with a keyword retriever and an envelope -- chunks,
citations, conflict detection, four refusals -- that never depended on how
retrieval happened. This is the swap that claim was made for: nothing downstream
of `retrieve()` changes, and the tests that cover the envelope do not know which
retriever ran.

The mapping back is the whole job. A Bedrock retrieval result is text plus a flat
metadata dictionary; the tool wants `{source_key, section, text, attrs}` with
`attrs` holding the sidecar. Two details make that work:

- **Chunking NONE means one result is one document**, so `section` is the whole
  document rather than a `##` heading. The keyword retriever splits on headings.
  That is a real difference between the arms' *retrievers*, which is why it is
  recorded in the chunk rather than hidden: a citation that claims a section it did
  not isolate is worse than one that says it read the whole page.
- **`attrs` falls back to the document's own `# ` heading** when there is no
  sidecar. Every `policies/` document arrives with an empty sidecar, and without
  the fallback all 60 would share the empty title, the conflict detector would fire
  on every search, and the v1 arm would look broken rather than undated.
"""

import os

from botocore.exceptions import ClientError

from kb.arms import BY_KEY
from load import aws

# Semantic plus keyword. The GIN index on `to_tsvector(chunks)` in
# `kb/vectorstore.py` exists for this; ask for HYBRID without it and Bedrock
# quietly serves semantic-only results.
SEARCH_TYPE = "HYBRID"

# Retrieve wider than top_k because the product-line filter is applied after
# retrieval (see `_filter_locally`), and a filter that runs on three results can
# only ever return three.
OVERFETCH = 4
MAX_RESULTS = 100

PREFIX_TO_ARM = {arm.prefix: arm.key for arm in BY_KEY.values()}

BEDROCK_KEYS = ("x-amz-bedrock-kb-",)

# The substring RdsData puts in a ValidationException when the cluster is waking.
# A literal because there is nothing structured to match on.
RESUMING = "is resuming after being auto-paused"


class VectorStoreResuming(RuntimeError):
    """Aurora Serverless v2 was auto-paused and is waking up. Transient.

    Found the way these things are found: the first retrieval of the morning, against
    a cluster that had scaled to zero overnight, returned

        ValidationException: The vector database encountered an error while
        processing the request: The Aurora DB instance <id> is resuming after being
        auto-paused. Please wait a few seconds and try again.

    `kb_hits` only converted `ResourceNotFoundException` into a typed error, so this
    one propagated raw. In the eval that is a stack trace; in the Connect Lambda it is
    an unhandled exception on a live customer's first message of the day, and the
    first contact after any idle period is exactly when it fires. `kb/vectorstore.py`
    already anticipated the same condition for `CreateKnowledgeBase` -- `warm()` exists
    for it -- and retrieval was simply never given the equivalent.

    **Raised immediately. There is deliberately no in-process retry, and that is the
    whole design.** The first version of this waited 1.5 seconds and tried once more,
    which is the instinct and is wrong twice over. A resume takes tens of seconds --
    `load/dataapi.py` budgets 12 attempts at 5 seconds for the identical event on the
    identical cluster, and that 60 seconds was calibrated by watching it happen -- so a
    1.5-second wait converts a failure into a success only in the narrow case where the
    cluster was already almost ready. And a synchronous Connect flow Lambda gets 8
    seconds total (`docs/connect.md`, section 6), so the wait is spent from a budget
    that also has to cover a Converse call and possibly a second tool round. Pushing
    the turn into a timeout is strictly worse than failing fast, because Connect
    retries a timeout too and the customer waited the full 8 seconds to get nothing.

    What actually spans a resume window is one layer up: Connect retries a failing
    invocation **up to three times**, and `orchestrator.store.replayable` with
    `RETRY_WINDOW_SECONDS = 30` makes those retries idempotent rather than four
    charged answers to one customer message. That ladder is worth roughly thirty
    seconds of wall clock, which is the right order of magnitude for a resume. This
    exception's job is to fail fast and legibly so that ladder gets its turns -- not to
    absorb the outage itself.

    Distinct from `KnowledgeBaseUnavailable` because the operator response differs.
    That one means the deployment is unfinished and someone must run `make kb`. This
    means wait, and the waiting happens above this function. Returning the same type
    for both would send a human to look at a build that is fine.
    """


class KnowledgeBaseUnavailable(RuntimeError):
    """Raised, not returned. A missing knowledge base is an infrastructure fault.

    Rule 2, again: `answerable: false` means the corpus does not answer the
    question. A knowledge base that has not been built yet is not a corpus that
    does not answer -- it is a deployment that is not finished, and returning the
    same shape for both is how that goes unnoticed for a week.
    """


def knowledge_base_id(prefix: str) -> str:
    arm = PREFIX_TO_ARM.get(prefix)
    if arm is None:
        raise KnowledgeBaseUnavailable(
            f"no knowledge base arm is configured for prefix {prefix!r}; "
            f"known prefixes are {sorted(PREFIX_TO_ARM)}"
        )
    variable = f"NORTHWIND_KB_{arm.upper()}"
    kb_id = os.environ.get(variable)
    if not kb_id:
        raise KnowledgeBaseUnavailable(
            f"{variable} is not set -- run `make kb` to build the {arm} knowledge base"
        )
    return kb_id


def _metadata_filter(topic: str | None) -> dict | None:
    """Only `policy_topic`, and only because it is an equality on a present field.

    The `product_line` filter deliberately keeps documents that carry no product
    line at all -- a general shipping policy is relevant to a warranty question
    about boots. Bedrock's filter grammar has `equals`, `notEquals`, `in` and the
    boolean combinators, but no way to say "or this attribute is absent", so
    expressing that filter here would silently drop every unlabelled document.
    It stays in Python. That is not a workaround to tidy up later: it is the
    reason to know what a vector store's filter language cannot say before
    designing a corpus around it.
    """
    if not topic:
        return None
    return {"equals": {"key": "policy_topic", "value": topic}}


def _source_key(metadata: dict) -> str:
    uri = metadata.get("x-amz-bedrock-kb-source-uri", "")
    if uri.startswith("s3://"):
        return uri.split("/", 3)[-1]
    return uri


def _attrs(metadata: dict) -> dict:
    return {k: v for k, v in metadata.items() if not k.startswith(BEDROCK_KEYS)}


def kb_hits(
    question: str,
    *,
    topic: str | None = None,
    top_k: int = 3,
    prefix: str,
) -> list[dict]:
    """Retrieve from the arm that owns `prefix`, in the tool's chunk shape.

    `prefix` rather than a knowledge base id, so Phase 5 swaps arms with the same
    argument in both retrievers. The eval's claim is that identical code behaves
    differently on two estates; a second knob for the second retriever would make
    that two experiments.
    """
    client = aws.client("bedrock-agent-runtime")
    configuration = {
        "vectorSearchConfiguration": {
            "numberOfResults": min(max(top_k * OVERFETCH, 10), MAX_RESULTS),
            "overrideSearchType": SEARCH_TYPE,
        }
    }
    metadata_filter = _metadata_filter(topic)
    if metadata_filter:
        configuration["vectorSearchConfiguration"]["filter"] = metadata_filter

    kb_id = knowledge_base_id(prefix)
    # No retry, and no sleep. See `VectorStoreResuming`: an 8-second block cannot wait
    # out a resume that takes tens of seconds, so the only thing an in-process wait
    # buys is a slower failure. Classify and raise; Connect's retry ladder and
    # `replayable()` are what cover the window.
    try:
        response = client.retrieve(
            knowledgeBaseId=kb_id,
            retrievalQuery={"text": question},
            retrievalConfiguration=configuration,
        )
    except ClientError as exc:
        error = exc.response["Error"]
        if error["Code"] == "ResourceNotFoundException":
            raise KnowledgeBaseUnavailable(str(exc)) from exc
        # Matched on the message because the API gives no other handle: a paused
        # cluster and a genuinely malformed request arrive as the same
        # `ValidationException`. Narrow rather than broad -- a schema mistake must keep
        # failing as itself instead of being relabelled an infrastructure hiccup and
        # then retried by Connect three more times.
        if error["Code"] == "ValidationException" and RESUMING in error.get("Message", ""):
            raise VectorStoreResuming(
                "the vector store's Aurora cluster is resuming from auto-pause; "
                "this turn cannot be served and should be retried"
            ) from exc
        raise

    hits: list[dict] = []
    for result in response.get("retrievalResults", []):
        text = result.get("content", {}).get("text", "")
        metadata = result.get("metadata", {})
        hits.append(
            {
                "source_key": _source_key(metadata),
                # Named rather than faked. See the module docstring.
                "section": "(whole document)",
                "text": text,
                "attrs": _attrs(metadata),
                "score": result.get("score"),
            }
        )
    return hits
