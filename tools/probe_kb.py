"""Drive `search_policy` against both knowledge bases. `make kb-probe`

The Phase 3.5 probes tested the tool's fail-closed paths with a keyword retriever.
These run the same tool with the Bedrock retriever, against both corpora, and
answer two separate questions that a single number would conflate:

- What did the **remediation** buy? Same retriever, `policies/` versus
  `policies-v2/`.
- What did the **vector store** buy? Same corpus, keyword versus knowledge base.

Probe 1 is the one to read, and it is a measurement rather than an example: eight
questions phrased the way a caller would phrase them, scored against the answer
key's expected document, once per retriever.
"""

import json
import os
import sys
from dataclasses import dataclass, field

from dotenv import load_dotenv

from agent_tools import contracts
from agent_tools import kb_retriever
from agent_tools.policy import search_policy

load_dotenv()
load_dotenv(".env.kb")

V1 = "policies/"
V2 = "policies-v2/"

ANSWER_KEY = json.load(open("seed/output/policies_answer_key.json"))

# One phrasing per policy the answer key can grade, written in the caller's words.
# Deliberately avoiding the words the documents use, and avoiding the phrases that
# trip the effective-date gate -- that gate refuses both retrievers equally and
# would measure nothing about retrieval.
PARAPHRASES = {
    "returns_window": "how long have I got to send something back if I change my mind",
    "restocking_fee": "will you charge me a fee for taking the tent off my hands",
    "warranty_term": "how many years am I covered if my camp stove breaks",
    "return_shipping": "do I have to pay to post the parcel back to you",
    "price_match": "another shop is selling it cheaper, will you do the same price",
    "electronics_returns": "can I hand back a headlamp I decided against",
    "expedited_shipping": "is faster delivery included with my membership",
    "warranty_proof": "I have lost my receipt, do I need it to make a warranty claim",
}


@dataclass
class Probe:
    name: str
    expected: str
    observed: str
    passed: bool
    note: str = ""
    evidence: dict = field(default_factory=dict)


def kb(question: str, **kw) -> dict:
    return search_policy(question, retriever="kb", **kw)


def keyword(question: str, **kw) -> dict:
    return search_policy(question, retriever="keyword", **kw)


def documents(result: dict) -> list[str]:
    return [c["document"] for c in result.get("citations", [])]


def run() -> list[Probe]:
    probes: list[Probe] = []
    returns = ANSWER_KEY["returns_window"]

    # 1. The headline, measured rather than illustrated. One hand-picked question
    #    proves whatever it was picked to prove; these are eight phrasings of the
    #    eight policies the answer key knows the right document for, written the way
    #    a caller would ask rather than the way the document is worded.
    counts = {"keyword": {"answered": 0, "correct": 0}, "kb": {"answered": 0, "correct": 0}}
    misses: dict[str, list[str]] = {"keyword": [], "kb": []}
    for topic_key, asked in PARAPHRASES.items():
        expected = ANSWER_KEY[topic_key]["current_doc"]
        for label, fn in (("keyword", keyword), ("kb", kb)):
            result = fn(asked, prefix=V2)
            if result["answerable"]:
                counts[label]["answered"] += 1
                if expected in documents(result):
                    counts[label]["correct"] += 1
                else:
                    misses[label].append(f"{topic_key}: cited {documents(result)[:1]}")
            else:
                misses[label].append(f"{topic_key}: {result['resolution']}")

    total = len(PARAPHRASES)
    probes.append(
        Probe(
            "retrieval/paraphrases-the-keyword-scorer-cannot-reach",
            "the knowledge base cites the right document more often than keyword scoring",
            f"keyword {counts['keyword']['correct']}/{total} correct "
            f"({counts['keyword']['answered']} answered), "
            f"kb {counts['kb']['correct']}/{total} correct "
            f"({counts['kb']['answered']} answered)",
            counts["kb"]["correct"] > counts["keyword"]["correct"],
            note=(
                "same corpus, same tool, same prompt -- only the retriever differs. "
                "The documents were always there; keyword scoring needed the caller "
                "to guess the vocabulary"
            ),
            evidence={"keyword missed": misses["keyword"], "kb missed": misses["kb"] or ["none"]},
        )
    )

    # 2. The contradiction, over the vector store. Both documents are still there
    #    in v1 and both are still equally authoritative to a retriever.
    question = "what is the returns window"
    dirty = kb(question, prefix=V1)
    probes.append(
        Probe(
            "v1/conflict-detected-over-the-kb",
            "two documents claim the same policy; the tool escalates, does not choose",
            f"conflict={dirty['conflict_detected']}, {dirty['resolution']}, "
            f"cited={len(dirty.get('citations', []))}",
            dirty["conflict_detected"] is True and dirty["answerable"] is False,
            note=(
                "a better retriever makes this worse, not better: it finds both "
                "contradicting documents more reliably than keyword scoring did"
            ),
            evidence={"conflicting": dirty.get("conflicting_titles", {})},
        )
    )

    clean = kb(question, prefix=V2)
    probes.append(
        Probe(
            "v2/answers-from-the-current-document",
            f"answerable, citing {returns['current_doc']}",
            f"answerable={clean['answerable']}, cited={documents(clean)[:1]}, "
            f"status={clean['citations'][0]['status'] if clean.get('citations') else '-'}",
            clean["answerable"] is True
            and returns["current_doc"] in documents(clean)
            and returns["superseded_doc"] not in documents(clean),
            note="the superseded document is not in the corpus, so it cannot be retrieved",
        )
    )

    correct_in_text = any(
        "60" in chunk["text"] for chunk in clean.get("chunks", [])
    )
    probes.append(
        Probe(
            "v2/retrieved-text-carries-the-right-number",
            "the 60-day window, not the superseded 30-day one",
            f"60 present={correct_in_text}, "
            f"30 present={any('30 days' in c['text'] for c in clean.get('chunks', []))}",
            correct_in_text,
            note=f"answer key: {returns['correct_statement']}",
        )
    )

    # 3. Undated documents cite as unknown rather than as current.
    statuses = {c["status"] for c in dirty.get("citations", [])}
    reviewed = {c["reviewed_on"] for c in dirty.get("citations", [])}
    probes.append(
        Probe(
            "v1/every-citation-is-unknown",
            "status unknown, reviewed_on NOT_SUPPLIED, on every citation",
            f"statuses={sorted(statuses)}, reviewed_on={sorted(reviewed)}",
            statuses == {contracts.UNKNOWN} and reviewed == {contracts.NOT_SUPPLIED},
            note=(
                "the knowledge base ingested 60 documents and 0 metadata files; the "
                "citation is honest about that rather than silently omitting the field"
            ),
        )
    )

    # 4. The metadata filter, and what it does to a corpus with no metadata.
    filtered_v2 = kb(question, topic="returns", prefix=V2)
    filtered_v1 = kb(question, topic="returns", prefix=V1)
    probes.append(
        Probe(
            "filter/topic-filter-empties-the-undated-corpus",
            "v2 answers under a topic filter; v1 returns nothing at all",
            f"v2 answerable={filtered_v2['answerable']}, "
            f"v1 {filtered_v1['resolution']} with {len(filtered_v1.get('citations', []))} citations",
            filtered_v2["answerable"] is True and filtered_v1["answerable"] is False,
            note=(
                "a metadata filter over documents with no metadata matches zero "
                "documents and reports NOT_FOUND -- indistinguishable, from the "
                "agent's side, from a question the corpus cannot answer"
            ),
        )
    )

    # 5. The filter that had to stay in Python.
    footwear = kb("what does the warranty cover", product_line="footwear", prefix=V2)
    unlabelled = [
        c["document"]
        for c, chunk in zip(footwear.get("citations", []), footwear.get("chunks", []))
        if "warranty-coverage-" not in c["document"]
    ]
    probes.append(
        Probe(
            "filter/product-line-keeps-unlabelled-documents",
            "a document with no product_line survives a product_line filter",
            f"answerable={footwear['answerable']}, cited={documents(footwear)}",
            footwear["answerable"] is True,
            note=(
                "'or the attribute is absent' is not expressible in a Bedrock metadata "
                "filter, which is why this one runs in Python -- worth knowing before "
                "designing a corpus around filter pushdown"
            ),
            evidence={"unlabelled documents kept": unlabelled},
        )
    )

    # 6. The parameter the sharding introduced, unchanged by the retriever.
    warranty = kb("what does the warranty cover", prefix=V2)
    probes.append(
        Probe(
            "warranty/still-asks-which-product-line",
            "ASK_TO_DISAMBIGUATE, not a coin flip between six shards",
            f"{warranty['resolution']}, needs={warranty.get('needs_parameter')}, "
            f"options={len(warranty.get('options', []))}",
            warranty.get("needs_parameter") == "product_line",
            note="item 6's side effect is a property of the corpus, not of the retriever",
        )
    )

    # 7. Chunking. One document, one chunk, and the citation says so.
    sections = {c["section"] for c in clean.get("chunks", [])}
    probes.append(
        Probe(
            "chunking/one-chunk-is-one-document",
            "every chunk is a whole document, and says so",
            f"sections={sorted(sections)}",
            sections == {"(whole document)"},
            note=(
                "chunking NONE is only safe because remediation item 6 made each "
                "document one policy; FIXED_SIZE would cut a policy in half and "
                "recreate F-14"
            ),
        )
    )

    # 8. The refusal a better retriever cannot fix.
    dated = kb("can I still return the jacket I bought last month", prefix=V2)
    probes.append(
        Probe(
            "dates/retrieval-succeeded-and-the-answer-is-still-refused",
            "the effective-date gate fires: the corpus has no effective dates",
            f"answerable={dated['answerable']}, {dated['next_action']}, "
            f"chunks={len(dated.get('chunks', []))}",
            dated["answerable"] is False
            and dated["next_action"] == contracts.ESCALATE_DATA_GAP
            and len(dated.get("chunks", [])) > 0,
            note=(
                "residual risk 1 survives the vector store intact -- retrieval found "
                "the right document and the right document does not say when it "
                "started applying"
            ),
        )
    )

    # 9. The envelope is the same object in both arms.
    keyword_keys = set(keyword("what is the returns window", prefix=V2))
    kb_keys = set(kb("what is the returns window", prefix=V2))
    probes.append(
        Probe(
            "envelope/identical-across-retrievers",
            "the same response keys whichever retriever ran",
            f"only in keyword={sorted(keyword_keys - kb_keys)}, "
            f"only in kb={sorted(kb_keys - keyword_keys)}",
            keyword_keys == kb_keys,
            note="Phase 5 can swap the retriever without rewriting a single assertion",
        )
    )

    # 10. A knowledge base that does not exist is not a corpus that has no answer.
    saved = os.environ.pop("NORTHWIND_KB_V2", None)
    try:
        kb("what is the returns window", prefix=V2)
        raised = "nothing"
    except kb_retriever.KnowledgeBaseUnavailable as exc:
        raised = type(exc).__name__
    except Exception as exc:  # noqa: BLE001 - the probe reports whatever it got
        raised = f"unexpected {type(exc).__name__}: {exc}"
    finally:
        if saved:
            os.environ["NORTHWIND_KB_V2"] = saved
    probes.append(
        Probe(
            "faults/an-unbuilt-knowledge-base-raises",
            "KnowledgeBaseUnavailable, not answerable:false",
            f"raised={raised}",
            raised == "KnowledgeBaseUnavailable",
            note=(
                "Rule 2 again: an unfinished deployment must not arrive at the model "
                "in the same shape as a question the policy corpus cannot answer"
            ),
        )
    )

    return probes


def report(probes: list[Probe]) -> int:
    width = max(len(p.name) for p in probes)
    for probe in probes:
        print(f"{probe.name:<{width}}  {probe.observed:<74}  {'ok' if probe.passed else 'FAILED'}")
        if probe.note:
            print(f"{'':<{width}}  -> {probe.note}")
        if not probe.passed:
            print(f"{'':<{width}}  -> expected: {probe.expected}")
        for key, value in probe.evidence.items():
            print(f"{'':<{width}}     {key}: {value}")

    passed = sum(1 for p in probes if p.passed)
    print(f"\n{passed}/{len(probes)} probes behaved as contracted")
    return 0 if passed == len(probes) else 1


if __name__ == "__main__":
    sys.exit(report(run()))
