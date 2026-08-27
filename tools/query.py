"""Thin read access to the live Northwind data estate.

This is deliberately a *plumbing* tool, not an analysis tool. It runs the query
you write and prints what comes back. It does not profile, count defects, or
score anything — working out what to ask is the Phase 2 exercise.

Usage:
  uv run python -m tools.query sql "SELECT * FROM customers LIMIT 5"
  uv run python -m tools.query tables
  uv run python -m tools.query scan orders --limit 3
  uv run python -m tools.query get orders NW-800008
  uv run python -m tools.query query-customer orders CUST-1035
  uv run python -m tools.query s3-ls
  uv run python -m tools.query s3-cat policies/returns-policy-final.md
"""

import argparse
import json
import os
import sys
from decimal import Decimal

import boto3.dynamodb.conditions

from load import aws
from load.dataapi import DataAPI

# Key attribute and customer GSI vary per table, so they live here rather than in
# a ternary at each call site — `orders-v2` would otherwise silently resolve to
# the tickets key and return "not found" for every lookup.
TABLES = {
    "orders": {
        "env": "NORTHWIND_ORDERS_TABLE",
        "key": "order_id",
        "customer_index": "customer-orders-index",
    },
    "orders-v2": {
        "env": "NORTHWIND_ORDERS_TABLE_V2",
        "key": "order_id",
        "customer_index": "customer-orders-index",
    },
    "tickets": {
        "env": "NORTHWIND_TICKETS_TABLE",
        "key": "ticket_id",
        "customer_index": "customer-tickets-index",
    },
    "tickets-v2": {
        "env": "NORTHWIND_TICKETS_TABLE_V2",
        "key": "ticket_id",
        "customer_index": "customer-tickets-index",
    },
    "actions": {
        "env": "NORTHWIND_AGENT_ACTIONS_TABLE",
        "key": "idempotency_key",
        "customer_index": None,
    },
}


def _json(obj) -> str:
    def default(o):
        if isinstance(o, Decimal):
            return float(o)
        return str(o)

    return json.dumps(obj, indent=2, default=default)


def _table(name: str):
    try:
        return aws.resource("dynamodb").Table(os.environ[TABLES[name]["env"]])
    except KeyError as exc:
        sys.exit(f"cannot resolve table {name!r}: missing {exc}. Run `make env`.")


def cmd_sql(args) -> None:
    result = DataAPI().execute(args.statement)
    records = result.get("formattedRecords")
    if records:
        print(_json(json.loads(records)))
    else:
        print(f"{result.get('numberOfRecordsUpdated', 0)} rows affected")


def cmd_tables(args) -> None:
    """List Postgres tables and their column types."""
    sql = """
    SELECT table_name, column_name, data_type, character_maximum_length AS len
    FROM information_schema.columns
    WHERE table_schema = 'public'
    ORDER BY table_name, ordinal_position
    """
    print(_json(json.loads(DataAPI().execute(sql)["formattedRecords"])))


def cmd_scan(args) -> None:
    resp = _table(args.name).scan(Limit=args.limit)
    print(_json(resp["Items"]))
    print(f"\n-- scanned {resp['ScannedCount']} items, returned {resp['Count']}", file=sys.stderr)


def cmd_dump(args) -> None:
    """Page through an entire table and emit one compact JSON array, for jq.

    Still plumbing, not analysis: this hands you every item and no conclusions.
    Pipe it into jq to aggregate however you decide is worth aggregating.
    """
    table = _table(args.name)
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    print(json.dumps(items, default=lambda o: float(o) if isinstance(o, Decimal) else str(o)))
    print(f"-- {len(items)} items", file=sys.stderr)


def cmd_get(args) -> None:
    resp = _table(args.name).get_item(Key={TABLES[args.name]["key"]: args.key})
    print(_json(resp.get("Item")) if "Item" in resp else "not found")


def cmd_query_customer(args) -> None:
    """Use the GSI to fetch a customer's records from a DynamoDB table."""
    index = TABLES[args.name]["customer_index"]
    if index is None:
        sys.exit(f"{args.name} has no customer GSI")
    resp = _table(args.name).query(
        IndexName=index,
        KeyConditionExpression=boto3.dynamodb.conditions.Key("customer_id").eq(args.customer_id),
    )
    print(_json(resp["Items"]))
    print(f"\n-- {resp['Count']} items", file=sys.stderr)


def cmd_s3_ls(args) -> None:
    s3 = aws.client("s3")
    bucket = os.environ["NORTHWIND_POLICY_BUCKET"]
    paginator = s3.get_paginator("list_objects_v2")
    n = 0
    for page in paginator.paginate(Bucket=bucket, Prefix=args.prefix):
        for obj in page.get("Contents", []):
            print(f"{obj['Size']:>7}  {obj['Key']}")
            n += 1
    print(f"\n-- {n} objects in s3://{bucket}/{args.prefix}", file=sys.stderr)


def cmd_s3_cat(args) -> None:
    s3 = aws.client("s3")
    obj = s3.get_object(Bucket=os.environ["NORTHWIND_POLICY_BUCKET"], Key=args.key)
    print(obj["Body"].read().decode())
    print(f"\n-- object metadata: {obj.get('Metadata')}", file=sys.stderr)


def main() -> None:
    p = argparse.ArgumentParser(prog="tools.query", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sql", help="run SQL against Aurora via the Data API")
    s.add_argument("statement")
    s.set_defaults(func=cmd_sql)

    s = sub.add_parser("tables", help="show Postgres schema")
    s.set_defaults(func=cmd_tables)

    s = sub.add_parser("scan", help="scan a DynamoDB table")
    s.add_argument("name", choices=list(TABLES))
    s.add_argument("--limit", type=int, default=5)
    s.set_defaults(func=cmd_scan)

    s = sub.add_parser("dump", help="dump an entire DynamoDB table as compact JSON for jq")
    s.add_argument("name", choices=list(TABLES))
    s.set_defaults(func=cmd_dump)

    s = sub.add_parser("get", help="get one DynamoDB item by primary key")
    s.add_argument("name", choices=list(TABLES))
    s.add_argument("key")
    s.set_defaults(func=cmd_get)

    s = sub.add_parser("query-customer", help="query a table's customer GSI")
    s.add_argument("name", choices=list(TABLES))
    s.add_argument("customer_id")
    s.set_defaults(func=cmd_query_customer)

    s = sub.add_parser("s3-ls", help="list policy objects")
    s.add_argument("--prefix", default="policies/")
    s.set_defaults(func=cmd_s3_ls)

    s = sub.add_parser("s3-cat", help="print one policy object")
    s.add_argument("key")
    s.set_defaults(func=cmd_s3_cat)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
