"""Support tickets — the system everyone assumes is retrievable and isn't.

Injected defects:
  UNSTRUCTURED_RESOLUTION - the outcome exists only in prose, no status field
  PII_IN_FREETEXT         - agents pasted card/ID numbers into notes

The PII values are deliberately invalid: 4111-1111-1111-1111 is the industry
test card and 000-xx-xxxx is never a valid SSN. Nothing here is real.
"""

import random
from datetime import timedelta

from seed import config
from seed.ledger import Ledger

CATEGORIES = ["order_issue", "return", "warranty", "billing", "product_question"]

NOTE_TEMPLATES = [
    "Cx called re {topic}. Walked thru options, cx ok with {outcome}. No further action.",
    "cust upset about {topic} -- escalated to T2, they {outcome}. followed up via email, all set",
    "{topic}. Checked the acct, looks like a system thing. {outcome} as a one-time courtesy.",
    "Re: {topic}. Advised per policy. Cx {outcome}. Closing.",
    "left vm x2 re {topic}. cx called back, {outcome}. resolved",
]

TOPICS = {
    "order_issue": ["missing package", "wrong item shipped", "delayed delivery", "damaged box"],
    "return": ["wants to return one item", "return window question", "refund not received"],
    "warranty": ["zipper failure", "seam leak", "delamination", "battery won't hold charge"],
    "billing": ["double charge", "unexpected shipping fee", "promo code not applied"],
    "product_question": ["sizing", "temp rating", "compatibility", "care instructions"],
}

OUTCOMES = [
    "issued a full refund", "sent a replacement", "waived the restocking fee",
    "approved the RMA", "declined the claim", "issued a $40 credit",
    "extended the return window to 90 days", "shipped a warranty repair kit",
]

PII_SNIPPETS = [
    "cx read card over phone 4111-1111-1111-1111 exp 04/29",
    "verified w/ ssn 000-12-3456",
    "acct pw is trailmix2026 per cx",
]


def generate(fake, rng: random.Random, ledger: Ledger, orders: list[dict]) -> list[dict]:
    tickets: list[dict] = []

    for i in range(config.NUM_TICKETS):
        ticket_id = f"TKT-{50000 + i}"
        order = rng.choice(orders)
        category = rng.choice(CATEGORIES)
        topic = rng.choice(TOPICS[category])
        outcome = rng.choice(OUTCOMES)

        note = rng.choice(NOTE_TEMPLATES).format(topic=topic, outcome=outcome)

        if rng.random() < config.RATE_PII_IN_FREETEXT:
            note = f"{note} {rng.choice(PII_SNIPPETS)}"
            ledger.add(
                "PII_IN_FREETEXT", "ticketing", ticket_id,
                "resolution note contains card/credential-shaped text",
                "blocks using ticket history for RAG without redaction; audit exposure",
            )

        created = config.REFERENCE_DATE - timedelta(days=rng.randint(1, 400))
        tickets.append(
            {
                "ticket_id": ticket_id,
                "order_id": order["order_id"],
                "customer_id": order["customer_id"],
                "category": category,
                # No structured resolution field. On purpose.
                "resolution_note": note,
                "created_at": created.isoformat(),
                "agent_alias": fake.user_name(),
            }
        )

        ledger.add(
            "UNSTRUCTURED_RESOLUTION", "ticketing", ticket_id,
            "outcome is only in free text; no resolution_code or refund_amount field",
            "agent cannot answer 'what did you do for me last time' or detect repeat contacts",
        )

    return tickets
