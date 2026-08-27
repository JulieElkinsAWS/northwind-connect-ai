"""`get_customer_360` — remediation item 25.

F-16's finding was that answering "what is going on with my order" takes four
model turns across three systems: resolve the caller, query orders by GSI, query
tickets by GSI, retrieve policy. Each turn is a latency hit on a live voice call
and each is a chance for the model to skip a step -- and the step it skips is
usually the identity gate, because the caller already said who they are.

So the fan-out moves server-side and becomes one model-visible call.

The rule that makes this safe rather than just faster: **the composite fails
closed as a whole.** If identity does not resolve, it returns candidates and
nothing else. Not an empty orders list, not a partial view -- no order or ticket
section at all. A response containing `identity_resolved: false` alongside three
orders is worse than two separate tools, because the data is right there and the
only thing stopping the model using it is the prompt.
"""

from concurrent.futures import ThreadPoolExecutor

from load.dataapi import DataAPI

from agent_tools import contracts as c
from agent_tools.customer import lookup_customer
from agent_tools.order import list_orders
from agent_tools.ticket import get_ticket_history


def get_customer_360(
    *,
    phone: str | None = None,
    email: str | None = None,
    customer_id: str | None = None,
    order_limit: int = 5,
    ticket_limit: int = 3,
    db: DataAPI | None = None,
) -> dict:
    """Identity, recent orders and prior contacts in one call."""
    db = db or DataAPI()

    identity = lookup_customer(phone=phone, email=email, customer_id=customer_id, db=db)
    if not identity["identity_resolved"]:
        # Everything the caller is entitled to at this point, and nothing more.
        return {
            "identity_resolved": False,
            "resolution": identity["resolution"],
            "candidates": identity["candidates"],
            "verify_with": identity.get("verify_with", []),
            "next_action": identity["next_action"],
            "detail": identity["detail"],
        }

    resolved_id = identity["customer"]["canonical_customer_id"]

    # Two Aurora round trips and two DynamoDB queries, run concurrently. Worth
    # doing because the Aurora cluster sits at MinCapacity 0 and its cold resume
    # is the dominant latency on the first contact of the day (probe F1) -- a
    # sequential fan-out pays that once and then pays four network round trips
    # on top. Each thread gets its own DataAPI: the boto3 client is thread-safe,
    # but sharing one is a detail worth being explicit about rather than assuming.
    with ThreadPoolExecutor(max_workers=2) as pool:
        orders_future = pool.submit(list_orders, resolved_id, limit=order_limit, db=DataAPI())
        tickets_future = pool.submit(
            get_ticket_history,
            resolved_id,
            identity_resolved=True,
            limit=ticket_limit,
            db=DataAPI(),
        )
        orders = orders_future.result()
        tickets = tickets_future.result()

    return {
        "identity_resolved": True,
        "resolution": c.RESOLVED,
        "customer": identity["customer"],
        "orders": orders["orders"],
        "orders_total": orders.get("total_found", 0),
        "tickets": tickets["tickets"],
        "tickets_total": tickets.get("total_found", 0),
        # Hoisted to the top level so the prompt has one place to look for what
        # this response cannot tell it. Buried inside per-order fields, these get
        # summarized away -- and the whole point of item 4 was that the model has
        # to branch on them.
        "known_gaps": _gaps(identity, orders, tickets),
        "next_action": c.PROCEED,
        "detail": "ok",
    }


def _gaps(identity: dict, orders: dict, tickets: dict) -> list[str]:
    """What this 360 view is missing, named explicitly.

    A composite tool's real risk is that it reads as complete. Four separate
    calls each returning their own `UNAVAILABLE` make the absences obvious; one
    aggregate response makes them look like the whole picture. This list is the
    counterweight.
    """
    gaps: list[str] = []
    if identity["customer"]["email_status"] == c.UNAVAILABLE:
        gaps.append("no email on file: cannot send confirmations or verify by email (F-15)")
    if identity["customer"]["tier_confidence"] == c.UNKNOWN:
        gaps.append(
            "tier was resolved from a conflicting duplicate merge; do not quote "
            "tier-dependent benefits without checking"
        )
    untracked = [o["order_id"] for o in orders["orders"] if o["tracking_status"] == c.UNAVAILABLE]
    if untracked:
        gaps.append(f"no tracking number exists for {', '.join(untracked)} (F-01)")
    if tickets["tickets"]:
        gaps.append(
            f"{len(tickets['tickets'])} prior contacts have no structured outcome; "
            "past resolutions are not precedent (F-17)"
        )
    return gaps
