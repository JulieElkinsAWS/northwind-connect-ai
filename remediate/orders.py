"""Order remediation — items 15, 16 (F-04, F-05), plus the F-02 reconciliation.

Reads `northwind-orders` and writes `northwind-orders-v2`. The v1 table is not
touched.
"""

import json
from collections import Counter

from load import aws
from load.dataapi import DataAPI
from remediate.normalize import canonical_status


def read_orders(table_name: str) -> list[dict]:
    table = aws.resource("dynamodb").Table(table_name)
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def read_customer_ids(db: DataAPI) -> set[str]:
    rows = json.loads(db.execute("SELECT customer_id FROM customers_v2")["formattedRecords"])
    return {r["customer_id"] for r in rows}


def remediate_order(order: dict) -> dict:
    """Return the v2 form of one order."""
    raw = order.get("status")
    status, confidence, provenance = canonical_status(raw)

    out = dict(order)
    out["status"] = status
    out["status_raw"] = raw
    out["status_confidence"] = confidence
    out["status_provenance"] = provenance

    # A sparse GSI indexes only items where the key attribute is *present*. A
    # null-typed attribute is present, so writing `tracking_number: None` would
    # put all 1200 orders in the tracking index instead of the 1094 that have a
    # number, and the index would then answer "which orders can I track" wrongly.
    # Absence is the signal; omit rather than nullify.
    if out.get("tracking_number") is None:
        out.pop("tracking_number", None)
        out.pop("carrier", None)

    return out


def remediate(source_table: str, dest_table: str, db: DataAPI) -> dict:
    orders = read_orders(source_table)
    known_customers = read_customer_ids(db)

    table = aws.resource("dynamodb").Table(dest_table)
    raw_counts: Counter[str] = Counter()
    canonical_counts: Counter[str] = Counter()
    provenance_counts: Counter[str] = Counter()
    unmapped: list[str] = []
    orphans: list[dict] = []
    tracking_absent = 0

    with table.batch_writer(overwrite_by_pkeys=["order_id"]) as batch:
        for order in orders:
            fixed = remediate_order(order)
            raw_counts[str(order.get("status"))] += 1
            canonical_counts[fixed["status"]] += 1
            provenance_counts[fixed["status_provenance"]] += 1
            if fixed["status"] == "UNKNOWN":
                unmapped.append(fixed["order_id"])
            if "tracking_number" not in fixed:
                tracking_absent += 1
            if fixed["customer_id"] not in known_customers:
                orphans.append(
                    {"order_id": fixed["order_id"], "customer_id": fixed["customer_id"]}
                )
            batch.put_item(Item=fixed)

    return {
        "source_items": len(orders),
        "raw_status_values": len(raw_counts),
        "canonical_status_values": len(canonical_counts),
        "canonical_distribution": dict(sorted(canonical_counts.items())),
        "provenance_distribution": dict(sorted(provenance_counts.items())),
        "unmapped_order_ids": unmapped,
        "tracking_absent": tracking_absent,
        "orphaned_orders": orphans,
    }
