"""Policy corpus remediation — items 2, 5, 6, 29 (F-03, F-12, F-13, F-14).

Reads the dirty corpus from `policies/` in the live bucket and writes a clean
one to `policies-v2/`. The dirty prefix is never modified.

Two inputs come from outside the data: the currency adjudication and the table
restructure. Both stand in for a customer decision we are not entitled to make
by inspection -- see `CURRENCY_ADJUDICATION_SOURCE`.
"""

import hashlib
import json
from collections import defaultdict

from load import aws

SRC_PREFIX = "policies/"
DST_PREFIX = "policies-v2/"

# Remediation item 2's input. In the exercise this is a generated answer key; in
# an engagement it is the artifact of the policy owner sitting down with 60
# documents and saying which one governs. It is a *decision*, not a
# measurement -- nothing in the corpus can produce it, which is exactly why
# item 2 is the pilot's only external dependency and its critical path.
CURRENCY_ADJUDICATION_SOURCE = "seed/output/policies_answer_key.json"

# Item 6. The warranty matrix is one markdown table, and F-14's mechanism is
# that a chunker splitting it hands the model a header plus the first three rows
# -- an artifact that looks complete and is not. Sharding by product line means
# no chunk can ever contain a partial table, because there is no table.
WARRANTY_SHARD_TEMPLATE = """# {product_line_title} Warranty Coverage

## Covered defects

{covered}

## Excluded

{excluded}

## Claim path

{claim_path}

## Notes

Claims outside the covered list are assessed case by case by the warranty desk.
This document covers {product_line} only. Other product lines have their own
coverage document; do not generalize this one to them.
"""

TOPICS = {
    "returns": ("returns", "return-shipping", "sizing-exchanges", "order-cancellation"),
    "warranty": ("warranty", "repair-services", "seam-sealing", "recalls", "care-instructions"),
    "shipping": ("shipping", "backorders", "damaged-in-transit", "missing-package", "international"),
    "pricing": ("price-match", "clearance", "gift-cards", "restocking-fee", "pro-deal", "trade-in"),
    "fit": ("fit-guide",),
    "account": ("membership-tiers", "address-changes", "privacy", "group-orders"),
}


def _topic(key: str) -> str:
    stem = key.rsplit("/", 1)[-1]
    for topic, markers in TOPICS.items():
        if any(m in stem for m in markers):
            return topic
    return "general"


def _title(body: str, fallback: str) -> str:
    for line in body.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def read_corpus(bucket: str) -> dict[str, str]:
    """Pull every object under the dirty prefix. Keyed by filename."""
    s3 = aws.client("s3")
    docs: dict[str, str] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=SRC_PREFIX):
        for obj in page.get("Contents", []):
            name = obj["Key"].removeprefix(SRC_PREFIX)
            if name.endswith(".md"):
                body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read().decode()
                docs[name] = body
    return docs


def load_adjudication(path: str = CURRENCY_ADJUDICATION_SOURCE) -> dict[str, dict]:
    """Return {filename: {"status", "counterpart"}} from the owner's decision."""
    raw = json.loads(open(path).read())
    decisions: dict[str, dict] = {}
    for topic, entry in raw.items():
        decisions[entry["current_doc"]] = {
            "status": "active",
            "counterpart": entry["superseded_doc"],
            "topic_key": topic,
        }
        decisions[entry["superseded_doc"]] = {
            "status": "superseded",
            "counterpart": entry["current_doc"],
            "topic_key": topic,
        }
    return decisions


def find_identical_groups(docs: dict[str, str]) -> dict[str, list[str]]:
    """Group filenames by content hash, keeping only groups with >1 member.

    Item 29 requires diffing each near-duplicate group *before* consolidating,
    and this is where that gate lives. A group whose members hash identically is
    a safe merge. A group whose members differ is not a duplicate at all -- it is
    an F-03 contradiction wearing a duplicate's clothes, and merging it would
    destroy the evidence that the two documents disagree. This function can only
    ever return the safe case.
    """
    by_hash: dict[str, list[str]] = defaultdict(list)
    for name, body in docs.items():
        by_hash[hashlib.sha256(body.encode()).hexdigest()].append(name)
    return {h: sorted(names) for h, names in by_hash.items() if len(names) > 1}


def parse_warranty_matrix(body: str) -> list[dict[str, str]]:
    """Extract the matrix rows. Fails loudly rather than silently under-reading.

    A restructure that quietly drops a row produces six well-formed documents
    covering five product lines, and the missing one only surfaces when a
    customer asks about it. So the row count is asserted by the caller.
    """
    rows: list[dict[str, str]] = []
    for line in body.splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) != 4 or cells[0].lower() in ("product line", "") or set(cells[0]) <= {"-"}:
            continue
        rows.append(
            {
                "product_line": cells[0],
                "covered": cells[1],
                "excluded": cells[2],
                "claim_path": cells[3],
            }
        )
    return rows


def shard_warranty_matrix(body: str) -> dict[str, str]:
    """Item 6: one prose document per product line, no table anywhere."""
    rows = parse_warranty_matrix(body)
    if len(rows) != 6:
        raise SystemExit(
            f"warranty matrix parsed to {len(rows)} rows, expected 6. "
            "Refusing to shard a table this code no longer understands."
        )
    out: dict[str, str] = {}
    for row in rows:
        line = row["product_line"]
        out[f"warranty-coverage-{line}.md"] = WARRANTY_SHARD_TEMPLATE.format(
            product_line=line,
            product_line_title=line.title(),
            covered="\n".join(f"- {c.strip()}" for c in row["covered"].split(",")),
            excluded="\n".join(f"- {c.strip()}" for c in row["excluded"].split(",")),
            claim_path=row["claim_path"],
        )
    return out


def build_metadata(
    *,
    title: str,
    topic: str,
    source_key: str,
    reviewed_on: str,
    supersedes: str | None = None,
    product_line: str | None = None,
) -> dict:
    """Item 5's schema, in Bedrock Knowledge Base sidecar format.

    Every attribute here is one a retrieval-time filter or a citation needs. The
    two that are easy to get wrong:

    `status` -- always "active" in this prefix, which looks redundant. It is not:
    the filter has to exist and be exercised *before* the first document is
    retired, because adding a filterable attribute to an ingested corpus means a
    full re-ingest. Item 5 blocks items 7, 23 and 29 for this reason.

    `effective_date_source` -- deliberately records an absence. The policy owner
    told us which document is current; they did not tell us when it took effect,
    and those are different facts. Stamping a plausible date would make the
    citation in item 7 look authoritative while conveying nothing, which is the
    same failure shape as the F-14 partial table. See the residual risk in the
    remediation manifest: this is the one Wave 0 item that is not fully closed.
    """
    attrs: dict[str, object] = {
        "title": title,
        "policy_topic": topic,
        "status": "active",
        "reviewed_on": reviewed_on,
        "effective_date_source": "not_supplied",
        "source_key": source_key,
    }
    if supersedes:
        attrs["supersedes"] = supersedes
    if product_line:
        attrs["product_line"] = product_line
    return {"metadataAttributes": attrs}


def remediate(bucket: str, reviewed_on: str) -> dict:
    """Write the clean corpus and its sidecars. Returns a report."""
    s3 = aws.client("s3")
    docs = read_corpus(bucket)
    decisions = load_adjudication()
    identical = find_identical_groups(docs)

    retired = {n for n, d in decisions.items() if d["status"] == "superseded"}

    # Of each identical group, keep the alphabetically first name purely for
    # determinism -- the members are byte-equal, so there is nothing to choose
    # between them, and a stable rule makes the run reproducible. The one thing
    # the rule must not do is elect a keeper that item 2 is about to retire: that
    # would drop the group's duplicates in favour of a document which is then
    # itself excluded, and the content would vanish from the corpus with both
    # steps reporting success.
    dropped_as_duplicate: dict[str, str] = {}
    for names in identical.values():
        eligible = [n for n in names if n not in retired] or names
        keeper = eligible[0]
        for name in names:
            if name != keeper and name not in retired:
                dropped_as_duplicate[name] = keeper

    written: list[str] = []
    for name, body in sorted(docs.items()):
        if name in retired or name in dropped_as_duplicate:
            continue
        if name == "warranty-coverage-matrix.md":
            continue  # handled below, as shards

        decision = decisions.get(name, {})
        meta = build_metadata(
            title=_title(body, name),
            topic=_topic(name),
            source_key=f"{SRC_PREFIX}{name}",
            reviewed_on=reviewed_on,
            supersedes=decision.get("counterpart") if decision.get("status") == "active" else None,
        )
        _put(s3, bucket, name, body, meta)
        written.append(name)

    for name, body in sorted(shard_warranty_matrix(docs["warranty-coverage-matrix.md"]).items()):
        product_line = name.removeprefix("warranty-coverage-").removesuffix(".md")
        meta = build_metadata(
            title=_title(body, name),
            topic="warranty",
            source_key=f"{SRC_PREFIX}warranty-coverage-matrix.md",
            reviewed_on=reviewed_on,
            product_line=product_line,
        )
        _put(s3, bucket, name, body, meta)
        written.append(name)

    return {
        "source_docs": len(docs),
        "retired_superseded": sorted(retired),
        "consolidated_duplicates": dropped_as_duplicate,
        "identical_groups": len(identical),
        "warranty_shards": 6,
        "written": len(written),
        "sidecars": len(written),
    }


def _put(s3, bucket: str, name: str, body: str, meta: dict) -> None:
    key = f"{DST_PREFIX}{name}"
    s3.put_object(Bucket=bucket, Key=key, Body=body.encode(), ContentType="text/markdown")
    # Bedrock Knowledge Bases looks for "<key>.metadata.json" beside the object.
    s3.put_object(
        Bucket=bucket,
        Key=f"{key}.metadata.json",
        Body=json.dumps(meta, indent=2).encode(),
        ContentType="application/json",
    )
