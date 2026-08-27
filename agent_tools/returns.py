"""`request_return_authorization` — remediation item 1, in code.

Item 1 is "route all concessions and credits to a human; the agent grants
nothing", costed at one day and listed first because it is the cheapest control
in the plan. It is easy to read that as a conservative product choice. It is not
a choice here -- it is forced by two of the findings.

To grant a return the agent would have to decide eligibility, which means
applying the returns window to the order's ship date. The corpus carries no
effective dates (`effective_date_source: not_supplied`), so the window that
governed *this* order is unknown; and 106 shipped orders have no tracking, so for
those the delivery date the window runs from is unknown too. An agent that grants
a return is therefore asserting two facts nobody has. This tool records a request
and says who decides.

That is the useful shape of the finding for a customer conversation: the scope
limit is not caution, it is the data gap expressed as a scope limit. Close item
20 and supply effective dates and the same tool can grant. Until then, "the agent
grants nothing" is the only honest contract, and it costs one day.
"""

import os
import time

from load import aws
from load.dataapi import DataAPI

from agent_tools import contracts as c
from agent_tools import idempotency
from agent_tools.order import get_order_status

TOOL = "request_return_authorization"


def request_return_authorization(
    *,
    customer_id: str,
    order_id: str,
    reason: str,
    identity_resolved: bool = False,
    db: DataAPI | None = None,
) -> dict:
    """Queue a return for human decision. Never grants, never quotes a refund."""
    db = db or DataAPI()

    if not identity_resolved:
        return {
            "granted": False,
            "queued": False,
            "resolution": c.NO_SELECTOR,
            "next_action": c.ASK_FOR_SELECTOR,
            "detail": "a write tool requires a resolved identity (item 3 gate)",
        }

    # Authorize through the read tool rather than re-implementing ownership here.
    # Two copies of an authorization rule drift, and the copy inside the write
    # path is the one where drift costs money.
    order = get_order_status(order_id, customer_id=customer_id, db=db)
    if not order["authorized"]:
        return {
            "granted": False,
            "queued": False,
            "resolution": order["resolution"],
            "next_action": order["next_action"],
            "detail": order["detail"],
        }

    key = idempotency.derive_key(
        TOOL, {"customer_id": customer_id, "order_id": order_id, "reason": reason}
    )
    state, prior = idempotency.claim(
        key, TOOL, {"customer_id": customer_id, "order_id": order_id, "reason": reason}
    )

    if state == "DUPLICATE":
        return {
            "granted": False,
            "queued": True,
            "duplicate_suppressed": True,
            "request_id": key,
            "resolution": c.RESOLVED,
            "next_action": c.PROCEED,
            "detail": "this return request was already queued; not queuing a second one",
        }
    if state == "INCOMPLETE":
        return {
            "granted": False,
            "queued": False,
            "resolution": c.UNKNOWN,
            "request_id": key,
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "detail": (
                "a previous attempt at this exact request did not complete and its "
                "effect is unknown; not retrying, transfer to a human"
            ),
        }

    record = {
        "request_id": key,
        "customer_id": customer_id,
        "order_id": order_id,
        "order_status": order["order"]["status"],
        "reason": reason,
        "requested_at": int(time.time()),
        "decision": "PENDING_HUMAN_REVIEW",
        # Named so the reviewer sees which facts the agent could not establish,
        # rather than re-deriving that from the raw data.
        "agent_could_not_determine": [
            "eligibility: the returns window has no effective date in the corpus",
            "delivery_date: unavailable"
            if order["order"]["tracking_status"] == c.UNAVAILABLE
            else "delivery_date: derivable from tracking",
        ],
    }
    aws.resource("dynamodb").Table(os.environ["NORTHWIND_AGENT_ACTIONS_TABLE"]).put_item(
        Item={
            "idempotency_key": f"review#{key}",
            "expires_at": int(time.time()) + idempotency.TTL_DAYS * 86400,
            **record,
        }
    )
    idempotency.record_result(key, record)

    return {
        "granted": False,
        "queued": True,
        "request_id": key,
        "resolution": c.RESOLVED,
        "next_action": c.PROCEED,
        # The script the agent is allowed to say. No refund amount, no timeframe,
        # no "you should receive" -- each of those is a commitment the agent has no
        # basis for, and a commitment stated by an agent is one the customer heard.
        "say": (
            "I have logged your return request and a member of our returns team "
            "will review it and contact you. I am not able to approve it myself."
        ),
        "detail": "queued for human review; no concession granted, no amount quoted",
    }
