"""Customer records destined for Aurora/RDS Postgres.

Injected defects:
  DUPLICATE_IDENTITY  - one human, two customer_ids, reachable by different keys
  PHONE_FORMAT_DRIFT  - four formats in one column, so phone lookup misses
  MISSING_EMAIL       - null contact channel
"""

import random
from datetime import timedelta

from seed import config
from seed.ledger import Ledger

NICKNAMES = {
    "Robert": "Bob", "Katherine": "Kate", "William": "Bill", "Elizabeth": "Liz",
    "Michael": "Mike", "Jennifer": "Jen", "Christopher": "Chris", "Patricia": "Pat",
}

PHONE_FORMATS = [
    lambda a, b, c: f"+1{a}{b}{c}",
    lambda a, b, c: f"({a}) {b}-{c}",
    lambda a, b, c: f"{a}-{b}-{c}",
    lambda a, b, c: f"{a}.{b}.{c}",
]


def _phone_parts(rng: random.Random) -> tuple[str, str, str]:
    return (
        str(rng.randint(200, 989)),
        str(rng.randint(200, 989)),
        f"{rng.randint(0, 9999):04d}",
    )


def generate(fake, rng: random.Random, ledger: Ledger) -> list[dict]:
    customers: list[dict] = []
    next_id = 1000

    for _ in range(config.NUM_CUSTOMERS):
        first = fake.first_name()
        last = fake.last_name()
        parts = _phone_parts(rng)
        fmt = rng.choice(PHONE_FORMATS)
        customer_id = f"CUST-{next_id}"
        next_id += 1

        created = config.REFERENCE_DATE - timedelta(days=rng.randint(30, 1400))
        email = f"{first.lower()}.{last.lower()}@{fake.free_email_domain()}"

        record = {
            "customer_id": customer_id,
            "first_name": first,
            "last_name": last,
            "email": email,
            "phone": fmt(*parts),
            "street": fake.street_address(),
            "city": fake.city(),
            "state": fake.state_abbr(),
            "postal_code": fake.postcode(),
            "tier": rng.choices(["standard", "trailhead", "summit"], [70, 22, 8])[0],
            "created_at": created.isoformat(),
        }

        # Phone format drift: anything not the canonical E.164 form is a defect.
        if fmt is not PHONE_FORMATS[0]:
            ledger.add(
                "PHONE_FORMAT_DRIFT", "rds", customer_id,
                f"phone stored as {record['phone']!r}, not E.164",
                "phone-based identity resolution at the start of every call",
            )

        # Missing email.
        if rng.random() < config.RATE_MISSING_EMAIL:
            record["email"] = None
            ledger.add(
                "MISSING_EMAIL", "rds", customer_id,
                "email is null",
                "email verification and post-contact transcript delivery",
            )

        customers.append(record)

        # Duplicate identity: same human, second row, different key shape.
        if rng.random() < config.RATE_DUPLICATE_IDENTITY:
            dup_id = f"CUST-{next_id}"
            next_id += 1
            dup_first = NICKNAMES.get(first, first)
            dup = dict(record)
            dup.update(
                {
                    "customer_id": dup_id,
                    "first_name": dup_first,
                    # Different format for the same digits, and a different domain.
                    "phone": rng.choice(PHONE_FORMATS[1:])(*parts),
                    "email": f"{dup_first.lower()}{last.lower()}@{fake.free_email_domain()}",
                    "created_at": (created + timedelta(days=rng.randint(60, 600))).isoformat(),
                    "tier": "standard",
                }
            )
            customers.append(dup)
            ledger.add(
                "DUPLICATE_IDENTITY", "rds", dup_id,
                f"duplicate of {customer_id} ({dup_first} vs {first}, same phone digits)",
                "agent sees partial history and mis-states loyalty tier and entitlements",
            )

    return customers
