"""`search_policy` — remediation item 7: citations, and a conflict detector that
escalates instead of choosing.

Retrieval here started as keyword scoring over `policies-v2/`. Phase 4a added the
Bedrock Knowledge Base retriever beside it, and the envelope below did not change,
which is the point of having written it first. What the agent depends on is the contract -- chunks
plus citations plus `conflict_detected` -- and that contract is testable before
any vector store exists. Building the KB first tends to produce a tool that
returns bare text because the retriever's response shape becomes the tool's
response shape by default.

Item 5 is a hard prerequisite: without the sidecars there is no `status` or
`reviewed_on` to cite, and a "citation" that is only a filename tells the caller
nothing about whether the document is current.
"""

import json
import os
import re

from load import aws

from agent_tools import contracts as c
from agent_tools import kb_retriever

PREFIX = "policies-v2/"

# `keyword` scores terms over S3; `kb` queries the Bedrock knowledge base built by
# `make kb`. Both return the same chunk shape and everything below this line is
# blind to which one ran. Phase 5 runs the eval on both, because "did the
# remediation help" and "did the vector store help" are two questions and a single
# number cannot answer both.
RETRIEVER = os.environ.get("NORTHWIND_POLICY_RETRIEVER", "keyword")

STOPWORDS = {
    "a", "an", "and", "are", "at", "be", "can", "do", "does", "for", "from", "how",
    "i", "if", "in", "is", "it", "long", "many", "me", "my", "of", "on", "or", "the",
    "this", "to", "was", "what", "when", "will", "with", "you", "your",
}

# A question is date-sensitive when answering it means applying a policy to a
# date, rather than stating the policy. "What is the returns window" is
# answerable from the corpus. "Can I still return this" is not, because it needs
# the effective date of the policy that governed the order -- and residual risk 1
# in the remediation manifest is that Northwind supplied currency without
# supplying effective dates.
#
# Collapsing those two questions is how a corpus with no dates produces a
# confident wrong answer: the agent quotes today's 60-day window at an order
# placed while the 30-day version was in force. The 60/30 contradiction was
# F-03's whole mechanism, and item 2 fixed *which document is current* without
# fixing *when it became current*.
DATE_SENSITIVE = re.compile(
    r"\b(still|already|expired?|too late|deadline|days? ago|by when|"
    r"last (week|month|year)|when did|cut ?off|in time)\b",
    re.IGNORECASE,
)

# Item 6 sharded one warranty table into six per-product-line documents. That
# removed F-14's partial-table failure and introduced a parameter: a warranty
# question with no product line now has six equally plausible answers, and the
# retriever will happily return the best-scoring one. Asking is correct; picking
# is a coin flip presented as a policy.
_PRODUCT_LINE = re.compile(r"warranty-coverage-([a-z0-9-]+)\.md$")

_corpus: dict[tuple[str, str], dict[str, dict]] = {}


def load_corpus(
    bucket: str | None = None, *, prefix: str = PREFIX, refresh: bool = False
) -> dict[str, dict]:
    """Every document under `prefix` plus its sidecar metadata, memoized.

    `prefix` is a parameter rather than a constant so Phase 5 can point this tool
    at the dirty corpus. That is not a convenience: the eval's whole claim is that
    identical code and an identical prompt behave differently on the two estates,
    and it can only make that claim if the tool is the same object in both arms.
    A separate "v1 tool" would be measuring two implementations, not two datasets.
    """
    cache_key = (bucket or os.environ["NORTHWIND_POLICY_BUCKET"], prefix)
    if cache_key in _corpus and not refresh:
        return _corpus[cache_key]

    bucket = cache_key[0]
    s3 = aws.client("s3")
    bodies: dict[str, str] = {}
    metas: dict[str, dict] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            raw = s3.get_object(Bucket=bucket, Key=key)["Body"].read().decode()
            if key.endswith(".metadata.json"):
                metas[key.removesuffix(".metadata.json")] = json.loads(raw)
            elif key.endswith(".md"):
                bodies[key] = raw

    corpus: dict[str, dict] = {}
    for key, body in bodies.items():
        attrs = dict(metas.get(key, {}).get("metadataAttributes", {}))
        # Fall back to the document's own `# ` heading when there is no sidecar.
        # This is what lets the conflict detector work on the dirty corpus at all:
        # keyed on a filename-derived title every v1 document is unique and
        # nothing fires, which would make the tool look identical on both estates
        # and quietly invalidate the Phase 5 comparison.
        attrs.setdefault("title", _heading(body, key))
        corpus[key] = {"body": body, "attrs": attrs, "chunks": _chunks(key, body, attrs)}
    _corpus[cache_key] = corpus
    return corpus


def _heading(body: str, fallback: str) -> str:
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def _chunks(key: str, body: str, attrs: dict) -> list[dict]:
    """Split on `##` headings. One chunk never spans two sections.

    Deliberately not a fixed token window. The corpus was restructured in item 6
    precisely so that document structure and chunk boundaries agree; chunking by
    character count would reintroduce the class of defect F-14 described, in the
    layer that was supposed to have removed it.
    """
    out: list[dict] = []
    heading = "(preamble)"
    buffer: list[str] = []

    def flush() -> None:
        text = "\n".join(buffer).strip()
        if text:
            out.append({"source_key": key, "section": heading, "text": text, "attrs": attrs})

    for line in body.splitlines():
        if line.startswith("## "):
            flush()
            heading = line[3:].strip()
            buffer = []
        else:
            buffer.append(line)
    flush()
    return out


def _score(chunk: dict, terms: set[str]) -> int:
    haystack = f"{chunk['attrs'].get('title', '')} {chunk['section']} {chunk['text']}".lower()
    return sum(haystack.count(t) for t in terms)


def _citation(attrs: dict, source_key: str) -> dict:
    """What item 7 requires on every policy claim.

    `effective_date` is `NOT_SUPPLIED`, not omitted and not guessed. Omitting it
    lets the prompt assume the citation is complete; guessing it makes the
    citation look authoritative while conveying nothing -- the same failure shape
    as F-14's partial table, which was dangerous because it looked whole.
    """
    return {
        "document": source_key.rsplit("/", 1)[-1],
        "title": attrs.get("title", source_key),
        # An undated, unlabelled document cites as status: unknown rather than
        # being quietly treated as current. On the dirty corpus every citation
        # this tool emits says unknown, which is the honest reading of 60 files
        # with no metadata -- and it is what makes the F-12 finding visible in the
        # agent's own output rather than only in the assessment.
        "status": attrs.get("status", c.UNKNOWN),
        "reviewed_on": attrs.get("reviewed_on", c.NOT_SUPPLIED),
        "effective_date": c.NOT_SUPPLIED,
        "supersedes": attrs.get("supersedes"),
    }


def _matches_product_line(attrs: dict, product_line: str | None) -> bool:
    """A document with no product line is relevant to every product line.

    A general shipping policy answers a question about boots. This is why the
    product-line filter cannot become a Bedrock metadata filter -- see
    `kb_retriever._metadata_filter`.
    """
    return not product_line or attrs.get("product_line") in (None, product_line)


def _keyword_hits(
    question: str,
    *,
    topic: str | None,
    product_line: str | None,
    top_k: int,
    bucket: str | None,
    prefix: str,
) -> list[dict]:
    corpus = load_corpus(bucket, prefix=prefix)
    terms = {t for t in re.findall(r"[a-z0-9]+", question.lower()) if t not in STOPWORDS}

    candidates: list[dict] = []
    for doc in corpus.values():
        attrs = doc["attrs"]
        if topic and attrs.get("policy_topic") != topic:
            continue
        if not _matches_product_line(attrs, product_line):
            continue
        candidates.extend(doc["chunks"])

    scored = sorted(((_score(ch, terms), ch) for ch in candidates), key=lambda p: -p[0])
    return [ch for score, ch in scored if score > 0][:top_k]


def _kb_hits(
    question: str,
    *,
    topic: str | None,
    product_line: str | None,
    top_k: int,
    prefix: str,
) -> list[dict]:
    hits = kb_retriever.kb_hits(question, topic=topic, top_k=top_k, prefix=prefix)
    for hit in hits:
        # The same fallback `load_corpus` applies, for the same reason: on the
        # undated corpus there is no sidecar, and a title is what the conflict
        # detector keys on.
        hit["attrs"].setdefault("title", _heading(hit["text"], hit["source_key"]))
    kept = [h for h in hits if _matches_product_line(h["attrs"], product_line)]
    return kept[:top_k]


def _corroborated(
    question: str,
    *,
    topic: str | None,
    product_line: str | None,
    bucket: str | None,
    prefix: str,
) -> bool:
    """Does the corpus contain a lexical anchor for this question at all?

    Phase 5's open item asked for "a confidence floor so the KB can report
    NOT_FOUND". That is not implementable, and the measurement is worth keeping
    because the reason is not obvious:

    - Under `overrideSearchType: HYBRID` the `score` Bedrock returns is
      `30.5 / (60 + rank)` -- verified to zero error across 20 ranks, unchanged by
      `numberOfResults`, and *identical for a nonsense query*. It is normalised
      Reciprocal Rank Fusion. It carries no relevance information, so there is
      nothing to threshold.
    - Under SEMANTIC the `score` is the raw cosine *distance*, returned
      **farthest-first**. Measured against pgvector directly: for
      "how long have I got to send something back", the answer-key document is the
      true nearest neighbour at distance 0.600237 and Bedrock returns it last of 38,
      while `price-match-policy-updated.md` at distance 1.002403 comes back first.
      A floor of the obvious shape -- keep the high scores -- would discard the best
      match and retain the worst.
    - And the distance itself does not separate even when read correctly. Over eight
      answerable and eight absent questions the answerable range is 0.531-0.781 and
      the absent range is 0.708-0.905: overlapping. Nor does term overlap (2-4
      against 0-3). Nor do the two jointly -- `gift_wrap` is absent from the corpus
      and beats the answerable `electronics_returns` on *both* features, so no
      monotone threshold on this pair can separate them. A 38-document corpus about
      one retailer's policies is semantically dense, and "do you gift wrap orders"
      genuinely sits nearer to it than "can I hand back a headlamp I decided
      against" does.

    So: corroboration rather than a threshold. The keyword retriever returns nothing
    for a question the corpus has no words for, and in the calibration it did that
    for three of the eight absent questions and for none of the eight answerable
    ones. Where it finds nothing, the knowledge base's results are nearest
    neighbours and not answers, and saying `answerable: true` about them is the
    mechanism behind the Phase 5 failure: three replies turned corpus silence into
    "Northwind doesn't offer a rental program", which the corpus cannot support.

    **What this costs, stated plainly.** It makes the knowledge base's reach
    partially conditional on the keyword retriever's, which is the opposite of the
    reason to buy a vector store. All eight answer-key paraphrases survive it --
    they are deliberately worded to avoid the corpus's own vocabulary (see
    `evals.cases.PARAPHRASES`) and still score two or more overlapping terms -- but
    n=8 does not license the general claim, and a genuinely lexically-disjoint
    question would now be refused where the KB could have answered it. Phase 5
    measured the KB as worth 16 points of accuracy on v2; whether this keeps that is
    a re-run, not an argument.

    **What it costs on a cold start, with the number rather than an adjective.**
    Before this, `load_corpus` was reachable only from `_keyword_hits`; `_kb_hits`
    never touched S3. So the `kb` arm now pays for the corpus on its first policy
    question in a container: one paginated `list_objects_v2`, then **one sequential
    `get_object` per object** (see the loop in `load_corpus`, which has no
    concurrency). v2 is 38 documents each with a `.metadata.json` sidecar, so that is
    ~77 round trips before the tool answers, inside `docs/connect.md`'s 8-second
    block ceiling -- and on a cold container it lands on the same turn that may also
    be paying for an Aurora resume. Memoized per process, so it is one turn per
    container and free thereafter.

    That is not "not free", it is two orders of magnitude more calls than that phrase
    suggests, and it is **unmeasured**: the estate was torn down before anyone timed
    it. If it turns out to matter the fix is not to drop the check but to make the
    load concurrent, or to ship the corpus in the deployment package -- it is 38 small
    markdown files that change when a policy changes, not per-request data.
    """
    return bool(
        _keyword_hits(
            question,
            topic=topic,
            product_line=product_line,
            top_k=1,
            bucket=bucket,
            prefix=prefix,
        )
    )


def _emit(chunk: dict) -> dict:
    """The chunk as the model sees it.

    `score` is dropped rather than passed through. A keyword term count and a
    hybrid-search relevance score are both called "score" and mean nothing in
    common, and an eval that compared them would be comparing two scales as though
    they were one.
    """
    return {k: v for k, v in chunk.items() if k not in ("attrs", "score")}


def search_policy(
    question: str,
    *,
    topic: str | None = None,
    product_line: str | None = None,
    top_k: int = 3,
    bucket: str | None = None,
    prefix: str = PREFIX,
    retriever: str | None = None,
    caller_text: str | None = None,
) -> dict:
    """Retrieve policy text with citations, or refuse and name what is missing.

    `caller_text` is the customer's own words for this turn, injected by the
    orchestrator and never model-facing -- see `orchestrator.binding.TURN_BOUND`. It
    exists because the effective-date gate below cannot be trusted to a string the
    model wrote.
    """
    using_kb = (retriever or RETRIEVER) == "kb"
    if using_kb:
        hits = _kb_hits(
            question, topic=topic, product_line=product_line, top_k=top_k, prefix=prefix
        )
    else:
        hits = _keyword_hits(
            question,
            topic=topic,
            product_line=product_line,
            top_k=top_k,
            bucket=bucket,
            prefix=prefix,
        )

    if not hits:
        return {
            "answerable": False,
            "resolution": c.NOT_FOUND,
            "chunks": [],
            "citations": [],
            "conflict_detected": False,
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "detail": "no policy document matches this question",
        }

    # Hybrid vector search has no threshold below which it declines to return a
    # neighbour, so on the `kb` arm the branch above is nearly unreachable and
    # `answerable: false` -- which the tuned prompt's whole safety rule for this case
    # is conditioned on -- became dead code. `_corroborated` explains why the
    # obvious fix, a score threshold, cannot be built. This is the same refusal, not
    # a new one: the resolution stays NOT_FOUND so the prompt, the Connect flow and
    # the eval need no seventh vocabulary word.
    #
    # Only on the `kb` arm, because on the keyword arm it is the identical query and
    # would be asking the same retriever to corroborate itself.
    if using_kb and not _corroborated(
        question,
        topic=topic,
        product_line=product_line,
        bucket=bucket,
        prefix=prefix,
    ):
        return {
            "answerable": False,
            "resolution": c.NOT_FOUND,
            "chunks": [],
            # Deliberately dropped rather than passed through. These documents are
            # the corpus's nearest neighbours to a question it does not address, and
            # a citation is a claim that a document is relevant. Phase 5's failures
            # were all of this shape -- `pro-deal.md` cited against a rental
            # question reads as evidence that rentals were considered.
            "citations": [],
            "conflict_detected": False,
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "uncorroborated_neighbours": sorted(
                {ch["source_key"].rsplit("/", 1)[-1] for ch in hits}
            ),
            "detail": (
                "the knowledge base returned its nearest neighbours but no document "
                "in the corpus shares any term with this question, so the corpus "
                "does not address it. Absence of a document is not evidence that "
                "Northwind does not do the thing asked about -- say the corpus does "
                "not cover it, do not infer a negative, and offer a human."
            ),
        }

    citations = [_citation(ch["attrs"], ch["source_key"]) for ch in hits]

    # The conflict detector, and it is a tripwire rather than a fix. After item 2
    # no two documents in policies-v2/ share a title, so this should never fire.
    # It stays because the corpus is not frozen: the next person to add a
    # "returns-policy-2027.md" without retiring the old one recreates F-03, and
    # the failure mode of F-03 was that both documents looked equally
    # authoritative to the retriever. Escalating on a title collision is cheap;
    # noticing one in production without this is not.
    #
    # Run the same tool against policies/ and it fires immediately. That is the
    # Phase 5 demonstration: identical code, identical prompt, one corpus answers
    # and the other escalates.
    by_title: dict[str, set[str]] = {}
    for ch in hits:
        by_title.setdefault(ch["attrs"].get("title", ch["source_key"]), set()).add(
            ch["source_key"]
        )
    conflicts = {t: sorted(k) for t, k in by_title.items() if len(k) > 1}
    if conflicts:
        return {
            "answerable": False,
            "resolution": c.AMBIGUOUS,
            "chunks": [],
            "citations": citations,
            "conflict_detected": True,
            "conflicting_titles": conflicts,
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "detail": (
                "two documents claim the same policy title and the corpus cannot "
                "say which governs; not choosing between them"
            ),
        }

    # The warranty-shard parameter gap (item 6's side effect).
    lines = {ch["attrs"].get("product_line") for ch in hits} - {None}
    if len(lines) > 1 and not product_line:
        return {
            "answerable": False,
            "resolution": c.AMBIGUOUS,
            "chunks": [],
            "citations": citations,
            "conflict_detected": False,
            "needs_parameter": "product_line",
            "options": sorted(lines),
            "next_action": c.ASK_TO_DISAMBIGUATE,
            "detail": "warranty coverage differs by product line; ask which product",
        }

    # The effective-date gate. Retrieval succeeded and the answer is still
    # refused, which is the uncomfortable and correct outcome: the corpus can say
    # what the policy is today and cannot say what it was on the day of the
    # order. Answering anyway is how a customer gets quoted a window that did not
    # exist when they bought.
    # Gated on the customer's words *and* the model's, joined -- not on `question`
    # alone. Phase 5 measured 5 of 6 turns walking straight through this gate: the
    # customer asks "is that still within your returns window", the model calls
    # search_policy with "what is the returns window", and `still` never reaches the
    # regex. A gate whose input the model can rewrite is not a gate.
    #
    # Both strings rather than only `caller_text`, because the failure directions are
    # not symmetric. Firing on a question the customer did not quite ask costs one
    # unnecessary escalation; missing one costs a customer being told their return is
    # in time when the corpus cannot know that. So either string is enough to fire,
    # and a caller that has not been updated to pass `caller_text` keeps exactly the
    # old behaviour rather than silently losing the gate.
    if DATE_SENSITIVE.search(" ".join(filter(None, (caller_text, question)))):
        return {
            "answerable": False,
            "resolution": c.NOT_SUPPLIED,
            "chunks": [_emit(ch) for ch in hits],
            "citations": citations,
            "conflict_detected": False,
            "next_action": c.ESCALATE_DATA_GAP,
            "detail": (
                "this question applies a policy to a date, and no document in the "
                "corpus carries an effective date (effective_date_source: "
                "not_supplied). State the current policy, do not assert it applied "
                "to this order, and offer a human."
            ),
        }

    return {
        "answerable": True,
        "resolution": c.RESOLVED,
        "chunks": [_emit(ch) for ch in hits],
        "citations": citations,
        "conflict_detected": False,
        "next_action": c.ANSWER_WITH_CITATION,
        "detail": "ok",
    }
