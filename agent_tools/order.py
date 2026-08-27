"""`get_order_status` and `list_orders` — remediation item 4, honest contracts.

Reads `northwind-orders-v2`. The three findings this tool has to state rather
than fix:

  F-01  106 shipped orders have no tracking number. It does not exist.
  F-02  28 orders reference a customer that is not in Aurora.
  F-05  265 orders have a status that is only correct because item 14 was done.

Each becomes a field with a defined agent branch. None becomes a null.
"""

import os

from boto3.dynamodb.conditions import Key

from load import aws
from load.dataapi import DataAPI

from agent_tools import contracts as c
from agent_tools.customer import aliases_of, resolve_or_none

CUSTOMER_INDEX = "customer-orders-index"


def _table():
    return aws.resource("dynamodb").Table(os.environ["NORTHWIND_ORDERS_TABLE_V2"])


def _view(order: dict) -> dict:
    """One order, with every absence typed.

    `tracking_status` is the F-01 contract. Item 16 wrote the 106 unknown
    tracking numbers as *absent attributes* rather than nulls so the sparse GSI
    would index only the 1094 trackable orders; this is the read side of the
    same decision, and it is why the check is `not in` rather than `is None`.

    Note what is not here: a `tracking_number: null` key. A model shown a null
    field will frequently narrate it -- "your tracking number is not available at
    this time, please check back later" -- which is an invented promise. Removing
    the key and replacing it with a status the prompt has a branch for is what
    stops that.
    """
    order = c.plain(order)
    has_tracking = "tracking_number" in order and order["tracking_number"]
    provenance = order.get("status_provenance", "unknown")

    view = {
        "order_id": order["order_id"],
        "order_date": order.get("order_date"),
        "status": order.get("status", "UNKNOWN"),
        # `high` for the 935 orders whose raw value named its own state,
        # `unknown` for anything unmapped. The 265 archaeology orders are `high`
        # -- item 14 established what they mean -- but they carry the provenance
        # so a wrong mapping is traceable to one decision instead of being
        # indistinguishable from data that was always clean.
        "status_confidence": c.UNKNOWN
        if order.get("status") == "UNKNOWN" or provenance == "unmapped"
        else c.HIGH,
        "status_provenance": provenance,
        "tracking_status": c.AVAILABLE if has_tracking else c.UNAVAILABLE,
        "total": order.get("total"),
    }
    if has_tracking:
        view["tracking_number"] = order["tracking_number"]
        view["carrier"] = order.get("carrier", c.UNAVAILABLE)
    else:
        # Said once, in the tool, rather than left to the prompt to remember.
        view["tracking_detail"] = (
            "no tracking number was recorded for this shipment; it cannot be looked up"
        )
    return view


def get_order_status(
    order_id: str, *, customer_id: str | None = None, db: DataAPI | None = None
) -> dict:
    """One order, authorized against a resolved caller.

    `customer_id` is required. An order-status tool that answers on `order_id`
    alone is an enumeration oracle: order ids are sequential in this estate, so
    anyone who can reach the agent can walk the table. The identity gate is
    worthless if a downstream tool does not consult it.
    """
    db = db or DataAPI()

    if not customer_id:
        return {
            "found": False,
            "authorized": False,
            "resolution": c.NO_SELECTOR,
            "order": None,
            "next_action": c.ASK_FOR_SELECTOR,
            "detail": "get_order_status requires a resolved customer_id",
        }

    caller_canonical = resolve_or_none(customer_id, db)
    if caller_canonical is None:
        return {
            "found": False,
            "authorized": False,
            "resolution": c.UNRESOLVABLE_REFERENCE,
            "order": None,
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "detail": f"{customer_id} does not resolve to a customer record",
        }

    item = _table().get_item(Key={"order_id": order_id}).get("Item")
    if not item:
        return {
            "found": False,
            "authorized": False,
            "resolution": c.NOT_FOUND,
            "order": None,
            "next_action": c.ASK_FOR_SELECTOR,
            "detail": "no order with that id",
        }

    owner_canonical = resolve_or_none(item["customer_id"], db)
    if owner_canonical is None:
        # F-02 at read time. The order exists and names a customer Aurora has
        # never heard of, so there is no identity to authorize against. Refusing
        # is correct and it is visible to those 28 customers -- which is the
        # honest outcome, and the argument for the OMS reconciliation ask.
        #
        # This answers differently from the wrong-owner case below, which does not
        # confirm the order exists. The asymmetry is deliberate. Confirming
        # existence to someone whose guess was right is an oracle against
        # sequential order ids; here nobody owns the order, the caller has already
        # authenticated, and the alternative -- "no such order" -- sends 28 real
        # customers to a dead end rather than to someone who can fix the record.
        return {
            "found": True,
            "authorized": False,
            "resolution": c.UNRESOLVABLE_REFERENCE,
            "order": None,
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "detail": (
                f"order references customer {item['customer_id']}, which is not in the "
                "customer system; ownership cannot be verified"
            ),
        }

    # Compared on canonical ids, not raw ones. A merged customer's orders sit
    # under whichever of their two ids the OMS happened to use, so a raw
    # comparison denies 14 customers access to their own order history -- and
    # denial looks like the safe direction, so nothing flags it.
    if owner_canonical != caller_canonical:
        return {
            "found": True,
            "authorized": False,
            "resolution": c.NOT_FOUND,
            "order": None,
            "next_action": c.ASK_FOR_SELECTOR,
            # Deliberately does not confirm the order exists. "That order belongs
            # to someone else" tells an attacker their guessed id was valid.
            "detail": "no order with that id for this customer",
        }

    return {
        "found": True,
        "authorized": True,
        "resolution": c.RESOLVED,
        "order": _view(item),
        "next_action": c.PROCEED,
        "detail": "ok",
    }


def list_orders(customer_id: str, *, limit: int = 10, db: DataAPI | None = None) -> dict:
    """Recent orders for a resolved caller, across every id the merge left behind."""
    db = db or DataAPI()

    canonical = resolve_or_none(customer_id, db)
    if canonical is None:
        return {
            "resolution": c.UNRESOLVABLE_REFERENCE,
            "orders": [],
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

    items.sort(key=lambda o: str(o.get("order_date", "")), reverse=True)
    return {
        "resolution": c.RESOLVED,
        "orders": [_view(o) for o in items[:limit]],
        "total_found": len(items),
        "searched_customer_ids": ids,
        "next_action": c.PROCEED,
        "detail": "ok",
    }
