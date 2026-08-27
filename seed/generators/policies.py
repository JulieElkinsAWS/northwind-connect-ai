"""Policy documents for the knowledge base — the RAG failure surface.

Injected defects:
  NO_EFFECTIVE_DATE   - no doc states when it took effect
  CONTRADICTION       - superseded and current versions both live in the bucket
  NO_CHUNK_METADATA   - nothing to filter on, so retrieval cannot prefer current
  UNHELPFUL_FILENAME  - "final", "v2-FINAL", "updated" carry the only version hint
  TABLE_HEAVY         - layout-dependent content that chunks and extracts badly

The contradiction pairs are the centerpiece. Retrieval will happily return the
2024 answer with high similarity, the model will state it confidently, and the
customer will be told the wrong return window. No prompt fixes this. Only
metadata plus retiring the stale doc fixes it.
"""

import random

from seed import config
from seed.ledger import Ledger

# (topic, current_text, superseded_text, current_filename, superseded_filename)
CONTRADICTION_PAIRS = [
    (
        "returns_window",
        "Customers may return unused items within 60 days of delivery for a full refund.",
        "Customers may return unused items within 30 days of delivery for a full refund.",
        "returns-policy-v2-FINAL-updated.md",
        "returns-policy-final.md",
    ),
    (
        "restocking_fee",
        "No restocking fee applies to any return.",
        "A 15% restocking fee applies to returns of tents and sleep systems.",
        "restocking-fee-current.md",
        "restocking-fee.md",
    ),
    (
        "warranty_term",
        "All Northwind hardgoods carry a limited lifetime warranty against manufacturing defects.",
        "Northwind hardgoods carry a 3-year limited warranty against manufacturing defects.",
        "warranty-terms-NEW.md",
        "warranty-terms.md",
    ),
    (
        "return_shipping",
        "Northwind provides a prepaid return label at no cost for all domestic returns.",
        "Customers are responsible for return shipping unless the item arrived damaged.",
        "return-shipping-2.md",
        "return-shipping.md",
    ),
    (
        "price_match",
        "Northwind does not price match third-party retailers.",
        "Northwind will match any advertised price from an authorized retailer within 14 days of purchase.",
        "price-match-policy-updated.md",
        "price-match-policy.md",
    ),
    (
        "electronics_returns",
        "Electronics may be returned within 60 days like any other item.",
        "Electronics are final sale once the package seal is broken.",
        "electronics-returns-rev.md",
        "electronics-returns.md",
    ),
    (
        "expedited_shipping",
        "Expedited shipping is free for Summit tier members on all orders.",
        "Expedited shipping is $24.95 for all customers regardless of membership tier.",
        "shipping-expedited-FINAL2.md",
        "shipping-expedited.md",
    ),
    (
        "warranty_proof",
        "Proof of purchase is not required for warranty claims on registered products.",
        "A dated receipt is required for all warranty claims without exception.",
        "warranty-proof-of-purchase-v3.md",
        "warranty-proof-of-purchase.md",
    ),
]

FILLER_TOPICS = [
    ("gift-cards", "Gift cards do not expire and cannot be redeemed for cash."),
    ("order-cancellation", "Orders may be cancelled before the fulfillment center picks the order."),
    ("backorders", "Backordered items ship as inventory arrives; no partial-shipment fee applies."),
    ("international-shipping", "Northwind ships to Canada and Mexico. Duties are collected at checkout."),
    ("address-changes", "Shipping addresses can be changed until the label is generated."),
    ("damaged-in-transit", "Report transit damage within 7 days with photographs of the packaging."),
    ("missing-package", "Packages marked delivered but not received require a 48-hour hold before a claim."),
    ("membership-tiers", "Trailhead and Summit tiers are earned on trailing twelve-month spend."),
    ("repair-services", "Northwind repairs zippers, seams, and buckles at its Portland facility."),
    ("trade-in", "Used Northwind gear may be traded in for store credit at graded value."),
    ("pro-deal", "Certified outdoor professionals receive a standing discount on personal-use gear."),
    ("privacy", "Northwind does not sell customer contact information to third parties."),
    ("recalls", "Active recalls are posted publicly and affected customers are notified by email."),
    ("care-instructions", "Waterproof breathable shells should be washed with a technical detergent."),
    ("seam-sealing", "Factory seam tape is warranted against delamination under normal use."),
    ("sizing-exchanges", "One free size exchange is provided per apparel or footwear order."),
    ("group-orders", "Orders of twelve or more identical units route to the group sales desk."),
    ("clearance", "Clearance items are eligible for return but not for price adjustment."),
]

TABLE_DOC = """# Warranty Coverage by Product Line

| Product Line | Covered Defects | Excluded | Claim Path |
|---|---|---|---|
| tents | seam separation, pole fracture, zipper failure | UV degradation, rodent damage | RMA portal |
| packs | buckle failure, stitching, frame crack | abrasion from airline handling | RMA portal |
| sleep | baffle migration, zipper failure | compression loss over time | RMA portal |
| apparel | delamination, seam tape lift | odor, pilling, normal wear | retail or RMA |
| footwear | midsole separation, eyelet pull-out | outsole tread wear | retail only |
| electronics | battery defect, water ingress below rating | screen scratches, lost accessories | advance replacement |

Claims outside the covered column are assessed case by case by the warranty desk.
"""


def _doc_body(title: str, statement: str) -> str:
    """Deliberately unhelpful: a title, a rule, and no date or version anywhere."""
    return (
        f"# {title}\n\n"
        f"## Policy\n\n{statement}\n\n"
        "## Notes\n\n"
        "Exceptions require supervisor approval. Agents should confirm the customer's "
        "order details before quoting this policy.\n"
    )


def generate(rng: random.Random, ledger: Ledger) -> tuple[dict[str, str], dict]:
    """Return {filename: content} plus an answer key of current vs superseded."""
    docs: dict[str, str] = {}
    answer_key: dict[str, dict] = {}

    for topic, current, superseded, cur_name, old_name in CONTRADICTION_PAIRS:
        title = topic.replace("_", " ").title()
        docs[cur_name] = _doc_body(title, current)
        docs[old_name] = _doc_body(title, superseded)

        answer_key[topic] = {
            "current_doc": cur_name,
            "superseded_doc": old_name,
            "correct_statement": current,
            "wrong_statement": superseded,
        }

        ledger.add(
            "CONTRADICTION", "s3", cur_name,
            f"conflicts with {old_name} on {topic}; neither doc is dated",
            "RAG returns the superseded rule with equal confidence; agent misquotes policy",
        )
        for name in (cur_name, old_name):
            ledger.add(
                "NO_EFFECTIVE_DATE", "s3", name,
                "document body contains no effective date or version marker",
                "no way to rank current over stale at retrieval time",
            )
            ledger.add(
                "UNHELPFUL_FILENAME", "s3", name,
                f"version signalled only by filename {name!r}",
                "filename heuristics are not available to the retriever",
            )

    docs["warranty-coverage-matrix.md"] = TABLE_DOC
    ledger.add(
        "TABLE_HEAVY", "s3", "warranty-coverage-matrix.md",
        "coverage rules live in a 6-column table",
        "naive chunking splits rows from headers; agent attributes the wrong exclusions",
    )

    for slug, statement in FILLER_TOPICS:
        name = f"{slug}.md"
        docs[name] = _doc_body(slug.replace("-", " ").title(), statement)
        ledger.add(
            "NO_EFFECTIVE_DATE", "s3", name,
            "document body contains no effective date or version marker",
            "no way to rank current over stale at retrieval time",
        )

    # Pad to the configured count with per-product-line variants.
    n = 0
    while len(docs) < config.NUM_POLICY_DOCS:
        line = config.PRODUCT_LINES[n % len(config.PRODUCT_LINES)]
        name = f"fit-guide-{line}-{n}.md"
        docs[name] = _doc_body(
            f"{line.title()} Fit and Selection Guide",
            f"Sizing for {line} runs true to spec. Consult the size chart before ordering.",
        )
        ledger.add(
            "NO_EFFECTIVE_DATE", "s3", name,
            "document body contains no effective date or version marker",
            "no way to rank current over stale at retrieval time",
        )
        n += 1

    # One ledger entry for the systemic gap: there is no metadata anywhere.
    ledger.add(
        "NO_CHUNK_METADATA", "s3", "(bucket-wide)",
        f"{len(docs)} documents, zero metadata sidecars",
        "Bedrock KB cannot filter by effective_date, product_line, or policy_version",
    )

    return docs, answer_key
