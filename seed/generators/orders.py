"""Order records destined for DynamoDB.

Injected defects:
  STATUS_ENUM_DRIFT - six logical states spread across ~24 spellings
  NULL_TRACKING     - status says shipped, tracking_number is null
  ORPHAN_CUSTOMER   - references a customer_id with no matching row

Scenario flags (not defects, deliberate difficulty for the eval suite):
  multi-item orders and alternate ship-to addresses, so "return one item from a
  three-item order that shipped to my office" is actually representable.
"""

import random
from datetime import timedelta

from seed import config
from seed.ledger import Ledger


def _pick_items(rng: random.Random) -> list[dict]:
    count = rng.randint(2, 3) if rng.random() < config.RATE_MULTI_ITEM else 1
    chosen = rng.sample(config.CATALOG, count)
    return [
        {
            "sku": sku,
            "name": name,
            "product_line": line,
            "unit_price": price,
            "quantity": rng.randint(1, 2),
            "warranty_eligible": warranty,
        }
        for sku, name, line, price, warranty in chosen
    ]


def generate(fake, rng: random.Random, ledger: Ledger, customers: list[dict]) -> list[dict]:
    valid_ids = [c["customer_id"] for c in customers]
    by_id = {c["customer_id"]: c for c in customers}
    orders: list[dict] = []

    for i in range(config.NUM_ORDERS):
        order_id = f"NW-{800000 + i}"
        logical_status = rng.choices(
            config.CANONICAL_STATUSES, [5, 10, 25, 45, 8, 7]
        )[0]
        stored_status = rng.choice(config.STATUS_DRIFT[logical_status])

        customer_id = rng.choice(valid_ids)
        is_orphan = rng.random() < config.RATE_ORPHAN_CUSTOMER
        if is_orphan:
            customer_id = f"CUST-{rng.randint(90000, 99999)}"

        order_date = config.REFERENCE_DATE - timedelta(days=rng.randint(1, 420))
        items = _pick_items(rng)
        total = round(sum(it["unit_price"] * it["quantity"] for it in items), 2)

        # Ship-to: customer address unless flagged otherwise.
        customer = by_id.get(customer_id)
        alt_ship = rng.random() < config.RATE_ALT_SHIP_TO
        if customer and not alt_ship:
            ship_to = {
                "street": customer["street"], "city": customer["city"],
                "state": customer["state"], "postal_code": customer["postal_code"],
            }
        else:
            ship_to = {
                "street": fake.street_address(), "city": fake.city(),
                "state": fake.state_abbr(), "postal_code": fake.postcode(),
            }

        tracking = f"1Z{rng.randint(10**11, 10**12 - 1)}"
        record = {
            "order_id": order_id,
            "customer_id": customer_id,
            # NOTE: stored_status is the messy value; logical_status is kept only
            # so the remediation step and eval harness have an answer key.
            "status": stored_status,
            "_logical_status": logical_status,
            "order_date": order_date.isoformat(),
            "items": items,
            "item_count": len(items),
            "order_total": total,
            "ship_to": ship_to,
            "tracking_number": tracking,
            "carrier": rng.choice(["UPS", "FedEx", "USPS"]),
        }

        if stored_status != logical_status:
            ledger.add(
                "STATUS_ENUM_DRIFT", "dynamodb", order_id,
                f"status={stored_status!r} for logical state {logical_status}",
                "every tool that branches on order state; drives wrong self-service paths",
            )

        if logical_status in ("SHIPPED", "DELIVERED") and rng.random() < config.RATE_NULL_TRACKING:
            record["tracking_number"] = None
            record["carrier"] = None
            ledger.add(
                "NULL_TRACKING", "dynamodb", order_id,
                f"status {stored_status!r} but tracking_number is null",
                "the single highest-volume self-service intent: 'where is my order'",
            )

        if is_orphan:
            ledger.add(
                "ORPHAN_CUSTOMER", "dynamodb", order_id,
                f"customer_id {customer_id} has no row in the customer system",
                "identity resolution fails, agent cannot authenticate or personalize",
            )

        if alt_ship:
            record["_scenario_alt_ship_to"] = True

        orders.append(record)

    return orders
