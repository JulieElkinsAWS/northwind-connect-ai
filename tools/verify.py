"""Re-run the Phase 2 probes against both estates and diff them. `make verify`

This is the acceptance test for Phase 3, and it is deliberately structured to be
able to fail. Each check reports the same measurement on v1 and v2 plus an
expectation; a check whose expectation is "unchanged" is as important as one that
moves, because those are the findings remediation cannot close and they are the
ones a status report is most likely to quietly imply were handled.

Run after `make remediate`.
"""

import json
import os
import re
from dataclasses import dataclass

from load import aws
from load.dataapi import DataAPI


@dataclass
class Check:
    probe: str
    finding: str
    before: str
    after: str
    expected: str
    passed: bool
    note: str = ""


def _sql(db: DataAPI, statement: str) -> list[dict]:
    return json.loads(db.execute(statement)["formattedRecords"])


def _scan_all(table_name: str) -> list[dict]:
    table = aws.resource("dynamodb").Table(table_name)
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _plan(db: DataAPI, statement: str) -> str:
    rows = _sql(db, f"EXPLAIN {statement}")
    text = " ".join(str(v) for row in rows for v in row.values())
    match = re.search(r"(Seq Scan|Index Scan|Bitmap Heap Scan|Index Only Scan)", text)
    return match.group(1) if match else text[:60]


def check_phone_lookup_cost(db: DataAPI) -> Check:
    """Probe A3 / F-09. The acceptance test for remediation item 10."""
    before = _plan(db, "SELECT * FROM customers WHERE phone = '(738) 354-9311'")
    after = _plan(db, "SELECT * FROM customers_v2 WHERE phone_e164 = '+17383549311'")
    return Check(
        "A3", "F-09 no index on caller lookup", before, after,
        "Seq Scan -> Index Scan", before == "Seq Scan" and "Index Scan" in after,
        "At 414 rows both are fast. The plan is the finding, not the timing.",
    )


def check_phone_format(db: DataAPI) -> Check:
    """Probe B4b / F-10. The number that set the severity."""
    q = (
        "SELECT round(100.0 * count(*) FILTER (WHERE {col} NOT LIKE '+1%') / count(*), 1) AS pct"
        " FROM {table}"
    )
    before = _sql(db, q.format(col="phone", table="customers"))[0]["pct"]
    after = _sql(db, q.format(col="phone_e164", table="customers_v2"))[0]["pct"]
    return Check(
        "B4b", "F-10 phone format drift", f"{before}% not E.164", f"{after}% not E.164",
        "74.2% -> 0%", float(after) == 0.0,
        "phone_raw retains the original, so a wrong normalization is reversible.",
    )


def check_contact_completeness(db: DataAPI) -> Check:
    """Probe B5 / F-15. Expected to be UNCHANGED."""
    before = _sql(db, "SELECT count(*) - count(email) AS n FROM customers")[0]["n"]
    after = _sql(db, "SELECT count(*) - count(email_norm) AS n FROM customers_v2")[0]["n"]
    return Check(
        "B5", "F-15 null email", f"{before} null", f"{after} null",
        "unchanged - not fixable in data", int(before) == int(after),
        "An email cannot be invented. Item 12 is capture-in-conversation, and "
        "email is an authentication factor, so these 13 are excluded from an "
        "authenticated-only pilot rather than served by it.",
    )


def check_duplicate_identities(db: DataAPI) -> Check:
    """Probes C1/C1b / F-07, F-08. Resolution, not deletion."""
    before = _sql(
        db,
        "SELECT count(*) AS n FROM (SELECT right(regexp_replace(phone,'[^0-9]','','g'),10)"
        " FROM customers GROUP BY 1 HAVING count(*) > 1) t",
    )[0]["n"]
    after = _sql(
        db,
        "SELECT count(*) AS n FROM (SELECT phone_e164 FROM customers_v2"
        " WHERE customer_id = canonical_customer_id GROUP BY 1 HAVING count(*) > 1) t",
    )[0]["n"]
    rows = _sql(db, "SELECT count(*) AS total, count(DISTINCT canonical_customer_id) AS ids"
                    " FROM customers_v2")[0]
    return Check(
        "C1b", "F-07 duplicate humans", f"{before} colliding groups",
        f"{after} colliding canonical identities", "14 -> 0", int(after) == 0,
        f"{rows['total']} rows resolve to {rows['ids']} identities. Both source "
        "rows survive, so every merge is reversible by resetting one column.",
    )


def check_orphans(db: DataAPI, orders_v2: str) -> Check:
    """Probe C2 / F-02. Expected to be UNCHANGED."""
    known = {r["customer_id"] for r in _sql(db, "SELECT customer_id FROM customers_v2")}
    orphans = {o["customer_id"] for o in _scan_all(orders_v2) if o["customer_id"] not in known}
    return Check(
        "C2", "F-02 orphaned customers", "28 orders", f"{len(orphans)} orders",
        "unchanged - not fixable in data", len(orphans) == 28,
        "Inventing the missing customers would be worse than leaving them "
        "orphaned. The fix is the identity gate in the tool layer, which must "
        "fail closed on any unresolvable id -- not on a precomputed flag, which "
        "goes stale the moment the OMS reconciles one of these.",
    )


def check_status_enum(orders_v1: str, orders_v2: str) -> Check:
    """Probe B1 / F-04, F-05."""
    before = len({str(o.get("status")) for o in _scan_all(orders_v1)})
    v2 = _scan_all(orders_v2)
    after = len({str(o.get("status")) for o in v2})
    unknown = sum(1 for o in v2 if o.get("status") == "UNKNOWN")
    archaeology = sum(1 for o in v2 if o.get("status_provenance") == "archaeology")
    return Check(
        "B1", "F-04/F-05 status enum drift", f"{before} distinct values",
        f"{after} distinct values", "24 -> 6", after == 6 and unknown == 0,
        f"{archaeology} of {len(v2)} orders ({100 * archaeology // len(v2)}%) are "
        "correct only because item 14 was done. status_raw and status_provenance "
        "are retained so that dependency stays visible instead of disappearing "
        "into a clean-looking column.",
    )


def check_tracking(orders_v2: str) -> Check:
    """Probe B3 / F-01. Expected to be UNCHANGED in substance."""
    v2 = _scan_all(orders_v2)
    shipped = [o for o in v2 if o.get("status") in ("SHIPPED", "DELIVERED")]
    missing = [o for o in shipped if "tracking_number" not in o]
    nulls = [o for o in shipped if o.get("tracking_number") is None and "tracking_number" in o]
    return Check(
        "B3", "F-01 shipped orders without tracking", "106 null",
        f"{len(missing)} absent, {len(nulls)} null",
        "still missing, but absent rather than null", len(nulls) == 0,
        "The number does not exist, so no data fix is possible. Absence rather "
        "than null is what makes the sparse tracking GSI index the 1094 orders "
        "that can be tracked instead of all 1200.",
    )


def check_pii(tickets_v1: str, tickets_v2: str) -> Check:
    """Probe E3 / F-06."""
    from remediate.normalize import redact_pii

    before = sum(1 for t in _scan_all(tickets_v1) if redact_pii(t.get("resolution_note"))[1])
    v2 = _scan_all(tickets_v2)
    after = sum(1 for t in _scan_all(tickets_v2) if redact_pii(t.get("resolution_note"))[1])
    flagged = sum(1 for t in v2 if t.get("pii_redacted"))
    return Check(
        "E3", "F-06 PII in free text", f"{before} notes", f"{after} notes",
        "12 -> 0 in the store", after == 0,
        f"{flagged} notes carry a typed placeholder and pii_types. This closes "
        "the store only: of the nine sinks the assessment identified, four are "
        "purgeable and the rest need items 19 and 21. Detection is pattern-based, "
        "so 12/12 on this corpus is a statement about this corpus.",
    )


def check_outcome_structure(tickets_v2: str) -> Check:
    """Probes E1/E2 / F-17. Expected to be OPEN, on purpose."""
    v2 = _scan_all(tickets_v2)
    has_fields = sum(1 for t in v2 if "policy_exception" in t)
    populated = sum(1 for t in v2 if t.get("policy_exception") is not None)
    return Check(
        "E2", "F-17 prose-only outcomes", "no outcome fields",
        f"{has_fields} tickets have the schema, {populated} populated",
        "schema present, values blocked", has_fields == len(v2) and populated == 0,
        "The S1 in this assessment that engineering cannot close. Item 20 is "
        "Northwind defining its own concession policy; a taxonomy we invented "
        "would give the agent a policy_exception filter that appears to work. "
        "Phase 5 will show this open in both arms.",
    )


def check_policy_metadata(bucket: str) -> Check:
    """Probe D1 / F-12."""
    s3 = aws.client("s3")
    v1 = s3.list_objects_v2(Bucket=bucket, Prefix="policies/").get("Contents", [])
    v1_meta = s3.head_object(Bucket=bucket, Key="policies/returns-policy-final.md").get("Metadata")
    keys = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="policies-v2/"):
        keys.extend(o["Key"] for o in page.get("Contents", []))
    docs = [k for k in keys if k.endswith(".md")]
    sidecars = [k for k in keys if k.endswith(".metadata.json")]
    return Check(
        "D1", "F-12 no chunk metadata", f"{len(v1)} docs, metadata {v1_meta}",
        f"{len(docs)} docs, {len(sidecars)} sidecars",
        "0 filterable attributes -> every doc filterable",
        len(docs) == len(sidecars) == 38 and v1_meta == {},
        "Until this existed no retrieval-time filter could be written, which "
        "also meant the tool could not take a filter parameter -- the finding "
        "was never only about retrieval quality.",
    )


def check_policy_contradiction(bucket: str) -> Check:
    """Probes D3/D4 / F-03, F-13. The pilot's critical path."""
    s3 = aws.client("s3")

    def titles(prefix: str) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                if not obj["Key"].endswith(".md"):
                    continue
                body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read().decode()
                for line in body.splitlines():
                    if line.startswith("# "):
                        groups.setdefault(line[2:].strip(), []).append(obj["Key"])
                        break
        return groups

    before = {t: k for t, k in titles("policies/").items() if len(k) > 1}
    after = {t: k for t, k in titles("policies-v2/").items() if len(k) > 1}
    returns = [
        s3.get_object(Bucket=bucket, Key=k)["Body"].read().decode()
        for t, k in titles("policies-v2/").items()
        if t == "Returns Window"
        for k in k
    ]
    window = [re.search(r"within (\d+) days", d) for d in returns]
    windows = sorted({m.group(1) for m in window if m})
    return Check(
        "D3/D4", "F-03 contradictory undated policies",
        f"{len(before)} titles held by >1 doc", f"{len(after)} titles held by >1 doc",
        "10 -> 0, and one answer to the returns question", len(after) == 0 and windows == ["60"],
        f"Returns window now resolves to {windows[0]} days from a single "
        "document. 6 identical groups were merged and 8 disagreeing pairs were "
        "retired -- opposite treatments, and diffing first is what tells them "
        "apart. The corpus cannot show which is current, so this needed the "
        "policy owner: it is the pilot's only external dependency.",
    )


def check_table_heavy(bucket: str) -> Check:
    """Probe D5 / F-14."""
    s3 = aws.client("s3")

    def tabled(prefix: str) -> list[str]:
        out = []
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                if obj["Key"].endswith(".md"):
                    body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read().decode()
                    if any(line.startswith("|") for line in body.splitlines()):
                        out.append(obj["Key"])
        return out

    before, after = tabled("policies/"), tabled("policies-v2/")
    return Check(
        "D5", "F-14 layout-dependent content", f"{len(before)} table docs",
        f"{len(after)} table docs", "1 -> 0, replaced by 6 per-line docs", len(after) == 0,
        "Table-aware chunking would also have worked. Sharding is stronger "
        "because it removes the artifact instead of relying on a chunker "
        "continuing to handle it, and a partial table is worse than no table: "
        "a header plus rows 1-3 looks complete.",
    )


def main() -> None:
    db = DataAPI()
    bucket = os.environ["NORTHWIND_POLICY_BUCKET"]
    orders_v1 = os.environ["NORTHWIND_ORDERS_TABLE"]
    orders_v2 = os.environ["NORTHWIND_ORDERS_TABLE_V2"]
    tickets_v1 = os.environ["NORTHWIND_TICKETS_TABLE"]
    tickets_v2 = os.environ["NORTHWIND_TICKETS_TABLE_V2"]

    checks = [
        check_policy_contradiction(bucket),
        check_policy_metadata(bucket),
        check_table_heavy(bucket),
        check_status_enum(orders_v1, orders_v2),
        check_duplicate_identities(db),
        check_phone_format(db),
        check_phone_lookup_cost(db),
        check_pii(tickets_v1, tickets_v2),
        check_tracking(orders_v2),
        check_contact_completeness(db),
        check_orphans(db, orders_v2),
        check_outcome_structure(tickets_v2),
    ]

    print(f"\n{'probe':<8} {'finding':<40} {'before':<26} {'after':<34} result")
    print("-" * 130)
    for c in checks:
        mark = "ok " if c.passed else "FAIL"
        print(f"{c.probe:<8} {c.finding:<40} {c.before:<26} {c.after:<34} {mark}")

    failed = [c for c in checks if not c.passed]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks met expectation")
    for c in checks:
        print(f"\n[{c.probe}] {c.finding}\n  expected: {c.expected}\n  {c.note}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
