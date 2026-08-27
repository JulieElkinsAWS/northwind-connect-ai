"""`get_ticket_history` — gated, and narrower than it looks like it should be.

Reads `northwind-tickets-v2`. Never `northwind-tickets`: v1 still holds the 12
unredacted notes, so a tool pointed at it would undo remediation item 17 at query
time, and it would do so invisibly because the response would look identical for
the other 288 tickets.

This is where F-06 and F-17 meet. The notes are the only record of what was
decided, and there is no structured field saying whether a decision was policy or
an exception (item 20 is Northwind's to make). So a note reading "approved the RMA
as a one-time courtesy" is, to a model, indistinguishable from a policy citation
-- and it is the more persuasive of the two, because it is specific and it is
about this customer.
"""

import os

from boto3.dynamodb.conditions import Key

from load import aws
from load.dataapi import DataAPI

from agent_tools import contracts as c
from agent_tools.customer import aliases_of, resolve_or_none

CUSTOMER_INDEX = "customer-tickets-index"

# The item 21 fields exist on all 300 tickets and every one is null. Returning
# them as nulls would invite the model to reason over them -- "policy_exception is
# not true, so this was standard" is a conclusion the data does not support, and
# it is the conclusion a null most naturally suggests. They are dropped from the
# payload and replaced by one honest boolean.
BLOCKED_OUTCOME_FIELDS = (
    "resolution_code",
    "concession_granted",
    "concession_amount",
    "policy_exception",
    "authorized_by",
)


def _table():
    return aws.resource("dynamodb").Table(os.environ["NORTHWIND_TICKETS_TABLE_V2"])


def _view(ticket: dict, *, include_notes: bool) -> dict:
    ticket = c.plain(ticket)
    view = {
        "ticket_id": ticket["ticket_id"],
        "created_at": ticket.get("created_at"),
        "category": ticket.get("category"),
        "order_id": ticket.get("order_id"),
        # F-17, stated once per ticket. `outcome_source: not_extracted` is
        # carried through from remediation so the reason survives the trip.
        "outcome_available": False,
        "outcome_blocked_on": ticket.get("outcome_source", "not_extracted"),
        "pii_redacted": bool(ticket.get("pii_redacted")),
        "pii_types": ticket.get("pii_types", []),
    }
    if include_notes:
        view["resolution_note"] = ticket.get("resolution_note")
        view["note_is_not_an_authorization"] = True
    return view


def get_ticket_history(
    customer_id: str,
    *,
    identity_resolved: bool = False,
    include_notes: bool = False,
    limit: int = 5,
    db: DataAPI | None = None,
) -> dict:
    """Prior contacts for a resolved caller.

    `identity_resolved` is an explicit argument rather than something this tool
    infers, so the orchestrator has to have run `lookup_customer` and pass the
    result forward. Inferring it here -- "the customer_id resolves, so identity
    must be resolved" -- would let a caller who failed authentication reach
    someone else's contact history by supplying a valid id, which is exactly the
    F-07 disclosure path with an extra step.

    `include_notes` defaults to False. The note text is the only place a prior
    concession is recorded and there is no field saying whether it was policy or
    an exception, so a model given the prose will read one agent's one-time
    courtesy as an available remedy and offer it again. Item 1 routes all
    concessions to a human; this default is what makes that control hold at the
    data layer instead of relying on the prompt to remember it. Turning it on is
    a deliberate act, visible in the trace.
    """
    db = db or DataAPI()

    if not identity_resolved:
        return {
            "resolution": c.NO_SELECTOR,
            "tickets": [],
            "next_action": c.ASK_FOR_SELECTOR,
            "detail": "ticket history requires a resolved identity (item 3 gate)",
        }

    canonical = resolve_or_none(customer_id, db)
    if canonical is None:
        return {
            "resolution": c.UNRESOLVABLE_REFERENCE,
            "tickets": [],
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "detail": f"{customer_id} does not resolve to a customer record",
        }

    table = _table()
    ids = aliases_of(canonical, db)
    items: list[dict] = []
    for alias in ids:
        resp = table.query(
            IndexName=CUSTOMER_INDEX,
            KeyConditionExpression=Key("customer_id").eq(alias),
            ScanIndexForward=False,
        )
        items.extend(resp.get("Items", []))

    items.sort(key=lambda t: str(t.get("created_at", "")), reverse=True)
    return {
        "resolution": c.RESOLVED,
        "tickets": [_view(t, include_notes=include_notes) for t in items[:limit]],
        "total_found": len(items),
        "searched_customer_ids": ids,
        "notes_included": include_notes,
        "outcome_fields_withheld": list(BLOCKED_OUTCOME_FIELDS),
        "next_action": c.PROCEED,
        "detail": (
            "prior contacts carry no structured outcome; do not treat a past "
            "resolution as precedent for this one"
        ),
    }
