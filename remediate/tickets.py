"""Ticket remediation — items 17, 18 (F-06), and what item 21 cannot do yet (F-17).

Reads `northwind-tickets` and writes `northwind-tickets-v2`. The v1 table is not
touched.

This module closes F-06 and deliberately does not close F-17. The reason is in
`OUTCOME_FIELDS` below and it is the most important thing in this file.
"""

from collections import Counter

from load import aws
from remediate.normalize import redact_pii

# Item 21's schema, present and empty.
#
# F-17 is an S1 and it is not fixed here. The structured outcome fields cannot be
# populated because item 20 -- Northwind defining its own resolution taxonomy and
# concession policy -- is a customer decision, and inventing a taxonomy would
# produce a `policy_exception` flag whose meaning we made up. An agent filtering
# on a flag that means nothing is worse off than one that knows the field is
# missing, because the filter appears to work.
#
# So the fields exist, every one is null, and `outcome_source` says why. That
# gives the tool layer something explicit to fail closed on today, and gives the
# item 22 backfill somewhere to land when the taxonomy exists. Recording the
# absence is the fix that is available; the fix that is needed is on someone
# else's desk. Phase 5's eval will show F-17 open in both arms -- which is the
# finding, not a gap in the remediation.
OUTCOME_FIELDS = {
    "resolution_code": None,
    "concession_granted": None,
    "concession_amount": None,
    "policy_exception": None,
    "authorized_by": None,
    "outcome_source": "not_extracted",
}


def read_tickets(table_name: str) -> list[dict]:
    table = aws.resource("dynamodb").Table(table_name)
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def remediate_ticket(ticket: dict) -> tuple[dict, list[str]]:
    note, found = redact_pii(ticket.get("resolution_note"))
    out = dict(ticket)
    out["resolution_note"] = note
    out["pii_redacted"] = bool(found)
    # Types only, never values. A note carrying "[REDACTED:CARD]" tells the next
    # human what happened without the report or the index holding the number.
    out["pii_types"] = sorted(set(found))
    out.update(OUTCOME_FIELDS)
    return out, found


def remediate(source_table: str, dest_table: str) -> dict:
    tickets = read_tickets(source_table)
    table = aws.resource("dynamodb").Table(dest_table)

    types: Counter[str] = Counter()
    redacted_ids: list[str] = []

    with table.batch_writer(overwrite_by_pkeys=["ticket_id"]) as batch:
        for ticket in tickets:
            fixed, found = remediate_ticket(ticket)
            if found:
                redacted_ids.append(fixed["ticket_id"])
                types.update(found)
            batch.put_item(Item=fixed)

    return {
        "source_items": len(tickets),
        "tickets_redacted": len(redacted_ids),
        "redacted_ticket_ids": sorted(redacted_ids),
        "placeholders_by_type": dict(sorted(types.items())),
        "outcome_fields_populated": 0,
        "outcome_fields_blocked_on": "remediation item 20 (customer taxonomy decision)",
    }
