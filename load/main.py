"""Load the synthetic data landscape into the live AWS data estate.

Run:  make load

Loads customers into Aurora Postgres, orders and tickets into DynamoDB, and
policy docs into S3 — reproducing the mess exactly as generated.

CRITICAL: answer-key fields are stripped before anything leaves this machine.
Any key beginning with "_" (_logical_status, _scenario_alt_ship_to) stays local.
If the correct answer were loaded alongside the data, both the readiness
assessment and the Phase 5 evals would be worthless.
"""

import json
from decimal import Decimal
from pathlib import Path

from load import aws
from load.dataapi import DataAPI, param
from seed import config

ANSWER_KEY_PREFIX = "_"

# The schema is deliberately unhelpful, mirroring a real legacy CRM:
#   - no UNIQUE on email, so duplicate identities are permitted
#   - phone is free-form varchar, so four formats coexist
#   - no index on email or phone, so caller lookup is a sequential scan
#   - no canonical_customer_id, so duplicates cannot be collapsed
# Each of those is a finding. Do not "fix" this file; fix it in Phase 3.
CUSTOMER_DDL = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id  varchar(32) PRIMARY KEY,
    first_name   varchar(64),
    last_name    varchar(64),
    email        varchar(256),
    phone        varchar(32),
    street       varchar(128),
    city         varchar(64),
    state        varchar(8),
    postal_code  varchar(16),
    tier         varchar(16),
    created_at   date
);
"""

CUSTOMER_INSERT = """
INSERT INTO customers (customer_id, first_name, last_name, email, phone,
                       street, city, state, postal_code, tier, created_at)
VALUES (:customer_id, :first_name, :last_name, :email, :phone,
        :street, :city, :state, :postal_code, :tier, CAST(:created_at AS date))
ON CONFLICT (customer_id) DO NOTHING;
"""


def strip_answer_keys(record: dict) -> dict:
    return {k: v for k, v in record.items() if not k.startswith(ANSWER_KEY_PREFIX)}


def _read(name: str):
    path = Path(config.OUTPUT_DIR) / name
    if not path.exists():
        raise SystemExit(f"{path} missing — run `make seed` first")
    # parse_float=Decimal because DynamoDB rejects Python floats.
    return json.loads(path.read_text(), parse_float=Decimal)


def load_customers(db: DataAPI) -> int:
    customers = _read("customers.json")
    print(f"Aurora: creating schema and loading {len(customers)} customers...")
    db.execute(CUSTOMER_DDL)
    db.batch(
        CUSTOMER_INSERT,
        [[param(k, v) for k, v in strip_answer_keys(c).items()] for c in customers],
    )
    count = json.loads(db.execute("SELECT count(*) AS n FROM customers")["formattedRecords"])
    print(f"  customers table now holds {count[0]['n']} rows")
    return len(customers)


def load_dynamo(table_name: str, records: list[dict], key: str) -> int:
    table = aws.resource("dynamodb").Table(table_name)
    print(f"DynamoDB: loading {len(records)} items into {table_name}...")
    with table.batch_writer(overwrite_by_pkeys=[key]) as batch:
        for record in records:
            batch.put_item(Item=strip_answer_keys(record))
    print(f"  done ({table.item_count} reported, count lags by ~6h)")
    return len(records)


def load_policies(bucket: str) -> int:
    s3 = aws.client("s3")
    docs = sorted(Path(config.POLICY_DIR).glob("*.md"))
    print(f"S3: uploading {len(docs)} policy docs to s3://{bucket}/policies/...")
    for doc in docs:
        # No Metadata= argument. On purpose. This is the NO_CHUNK_METADATA defect
        # and it is what makes the contradiction pairs unresolvable in Phase 4.
        s3.put_object(
            Bucket=bucket,
            Key=f"policies/{doc.name}",
            Body=doc.read_bytes(),
            ContentType="text/markdown",
        )
    print(f"  uploaded {len(docs)} objects")
    return len(docs)


def main() -> None:
    import os

    bucket = os.environ["NORTHWIND_POLICY_BUCKET"]
    orders_table = os.environ["NORTHWIND_ORDERS_TABLE"]
    tickets_table = os.environ["NORTHWIND_TICKETS_TABLE"]

    db = DataAPI()
    load_customers(db)
    load_dynamo(orders_table, _read("orders.json"), "order_id")
    load_dynamo(tickets_table, _read("tickets.json"), "ticket_id")
    load_policies(bucket)

    print("\nData estate is live. Answer keys remain local in seed/output/.")
    print("Next: Phase 2 — profile these systems and write the assessment.")


if __name__ == "__main__":
    main()
