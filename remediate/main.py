"""Run the whole remediation. `make remediate`

Reads the live dirty estate, writes the live clean estate, and prints a report
that is saved to docs/remediation-report.json.

Ordering is not cosmetic. Identity runs before orders because the orphan
reconciliation compares order.customer_id against customers_v2, and it runs
before policies for no reason other than Aurora's cold resume being the slowest
step -- getting it started first shortens the wall clock.
"""

import json
import os
from datetime import date
from pathlib import Path

from load.dataapi import DataAPI
from remediate import identity, orders, policies, tickets

REPORT_PATH = Path("docs/remediation-report.json")


def main() -> None:
    bucket = os.environ["NORTHWIND_POLICY_BUCKET"]
    reviewed_on = os.environ.get("NORTHWIND_REVIEWED_ON", date.today().isoformat())

    db = DataAPI()

    print("1/4  identity  -> customers_v2 (items 8, 9, 10, 11, 13)")
    identity_report = identity.remediate(db)
    print(
        f"     {identity_report['loaded_rows']} rows, "
        f"{identity_report['distinct_identities']} distinct identities, "
        f"{identity_report['merged_rows']} rows merged"
    )

    print("2/4  orders    -> northwind-orders-v2 (items 15, 16)")
    orders_report = orders.remediate(
        os.environ["NORTHWIND_ORDERS_TABLE"], os.environ["NORTHWIND_ORDERS_TABLE_V2"], db
    )
    print(
        f"     {orders_report['raw_status_values']} raw status values -> "
        f"{orders_report['canonical_status_values']} canonical"
    )

    print("3/4  tickets   -> northwind-tickets-v2 (items 17, 18)")
    tickets_report = tickets.remediate(
        os.environ["NORTHWIND_TICKETS_TABLE"], os.environ["NORTHWIND_TICKETS_TABLE_V2"]
    )
    print(f"     {tickets_report['tickets_redacted']} notes redacted")

    print("4/4  policies  -> policies-v2/ (items 2, 5, 6, 29)")
    policies_report = policies.remediate(bucket, reviewed_on)
    print(
        f"     {policies_report['source_docs']} docs in -> "
        f"{policies_report['written']} docs + {policies_report['sidecars']} sidecars out"
    )

    report = {
        "reviewed_on": reviewed_on,
        "identity": identity_report,
        "orders": orders_report,
        "tickets": tickets_report,
        "policies": policies_report,
    }
    REPORT_PATH.write_text(json.dumps(report, indent=2, default=str) + "\n")
    print(f"\nwrote {REPORT_PATH}")
    print("Next: re-run the worksheet probes against the v2 estate and diff the results.")


if __name__ == "__main__":
    main()
