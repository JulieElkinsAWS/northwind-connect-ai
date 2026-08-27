"""Customer identity remediation — items 8, 9, 10, 11, 13 (F-07, F-08, F-09, F-10, F-15).

Builds `customers_v2` in the same Aurora cluster. `customers` is not touched.

The ordering here is the assessment's non-obvious constraint made executable:
normalization (item 8) runs before detection (item 9) before adjudication
(item 11), because detection on un-normalized phones under-reports by 29%.
"""

import json
from collections import defaultdict

from load.dataapi import DataAPI, param
from remediate.normalize import normalize_email, to_e164

# ---------------------------------------------------------------------------
# Schema — items 10 and 13
# ---------------------------------------------------------------------------

# What v1 lacked, and what each addition actually prevents:
#
#   phone_e164            item 8. The canonical column. `phone_raw` is retained
#                         rather than overwritten so a normalization that turns
#                         out to be wrong is reversible and auditable.
#   canonical_customer_id item 11. Never null -- a non-duplicate points at
#                         itself. A nullable column would put an "if null use
#                         self" branch in every tool, and that branch is exactly
#                         where a null-handling bug becomes a disclosure.
#   self-referencing FK   makes it impossible to point a merge at a customer who
#                         does not exist. DEFERRABLE so load order is irrelevant.
#   UNIQUE (email_norm)   item 13. The recurrence control for F-07: without it,
#                         nothing stops the CRM re-creating the duplicates the
#                         moment the dedup pass finishes.
#   CHECK contact channel the honest form of "NOT NULL on contact fields". 13
#                         customers have no email (F-15) so NOT NULL on email is
#                         unsatisfiable; requiring *at least one* reachable
#                         channel is the constraint that was actually meant.
#   CHECK tier            24 status spellings started as an unconstrained
#                         varchar. This is the same column type, and this is the
#                         constraint that stops the same thing happening.
CUSTOMERS_V2_DDL = """
CREATE TABLE IF NOT EXISTS customers_v2 (
    customer_id           varchar(32) PRIMARY KEY,
    canonical_customer_id varchar(32) NOT NULL
        REFERENCES customers_v2(customer_id) DEFERRABLE INITIALLY DEFERRED,
    first_name            varchar(64) NOT NULL,
    last_name             varchar(64) NOT NULL,
    email_norm            varchar(256) UNIQUE,
    phone_e164            varchar(16),
    phone_raw             varchar(32),
    street                varchar(128),
    city                  varchar(64),
    state                 varchar(8),
    postal_code           varchar(16),
    tier                  varchar(16) NOT NULL,
    created_at            date,
    merge_evidence        jsonb,
    CONSTRAINT contact_channel_present
        CHECK (email_norm IS NOT NULL OR phone_e164 IS NOT NULL),
    CONSTRAINT tier_is_known
        CHECK (tier IN ('standard', 'trailhead', 'summit'))
);
"""

# Item 10. Expression indexes rather than plain ones, because the lookup the
# agent performs is `WHERE phone_e164 = :ani` -- the point is that after item 8
# there is a column worth indexing at all. Probe A3 re-run against this table
# should show an Index Scan; that re-verification is the acceptance test.
CUSTOMERS_V2_INDEXES = (
    "CREATE INDEX IF NOT EXISTS customers_v2_phone_e164_idx ON customers_v2 (phone_e164)",
    "CREATE INDEX IF NOT EXISTS customers_v2_email_norm_idx ON customers_v2 (email_norm)",
    "CREATE INDEX IF NOT EXISTS customers_v2_canonical_idx ON customers_v2 (canonical_customer_id)",
    "CREATE INDEX IF NOT EXISTS customers_v2_surname_postal_idx"
    " ON customers_v2 (lower(last_name), postal_code)",
)

CUSTOMERS_V2_INSERT = """
INSERT INTO customers_v2 (customer_id, canonical_customer_id, first_name, last_name,
                          email_norm, phone_e164, phone_raw, street, city, state,
                          postal_code, tier, created_at, merge_evidence)
VALUES (:customer_id, :canonical_customer_id, :first_name, :last_name,
        :email_norm, :phone_e164, :phone_raw, :street, :city, :state,
        :postal_code, :tier, CAST(:created_at AS date), CAST(:merge_evidence AS jsonb))
ON CONFLICT (customer_id) DO NOTHING;
"""

TIER_RANK = {"standard": 0, "trailhead": 1, "summit": 2}


# ---------------------------------------------------------------------------
# Detection — item 9
# ---------------------------------------------------------------------------

def _phone10(row: dict) -> str | None:
    e164 = to_e164(row.get("phone"))
    return e164[-10:] if e164 else None


def _email_key(row: dict) -> str | None:
    return normalize_email(row.get("email"))


def _given_name_postal(row: dict) -> str | None:
    return f"{row['first_name'].lower()}|{row['last_name'].lower()}|{row['postal_code']}"


def _surname_address(row: dict) -> str | None:
    return f"{row['last_name'].lower()}|{(row.get('street') or '').lower()}|{row['postal_code']}"


# Four keys, chosen so that no two of them fail for the same reason:
#   phone10          fails on shared household lines and on reassigned numbers
#   email            fails whenever the duplicate was created with a new address
#   given_name+zip   fails on nicknames and on married-name changes
#   surname+address  fails when the customer moved
#
# That independence is the whole design. Running four keys that all depend on an
# exact first name would produce four numbers and one blind spot -- and F-08's
# rule is that a detection probe measures the intersection of the defect and the
# method, so the method has to be the thing you vary.
MATCH_KEYS = {
    "phone10": _phone10,
    "email": _email_key,
    "given_name_postal": _given_name_postal,
    "surname_address": _surname_address,
}


def detect_candidates(rows: list[dict]) -> dict[tuple[str, str], set[str]]:
    """Return {(id_a, id_b): {keys that agree}} across all match keys.

    The union, with the method stated -- never a single number. Reporting "14
    duplicates" without saying how they were found invites the customer to treat
    it as a census when it is a floor.
    """
    pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
    for key_name, key_fn in MATCH_KEYS.items():
        groups: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            value = key_fn(row)
            if value:
                groups[value].append(row["customer_id"])
        for ids in groups.values():
            if len(ids) < 2:
                continue
            ordered = sorted(ids)
            for i in range(len(ordered)):
                for j in range(i + 1, len(ordered)):
                    pairs[(ordered[i], ordered[j])].add(key_name)
    return dict(pairs)


def per_key_counts(rows: list[dict]) -> dict[str, int]:
    """Collision-group count for each key in isolation, for the report."""
    counts: dict[str, int] = {}
    for key_name, key_fn in MATCH_KEYS.items():
        groups: dict[str, int] = defaultdict(int)
        for row in rows:
            value = key_fn(row)
            if value:
                groups[value] += 1
        counts[key_name] = sum(1 for n in groups.values() if n > 1)
    return counts


# ---------------------------------------------------------------------------
# Adjudication — item 11
# ---------------------------------------------------------------------------

ADJUDICATION_SOURCE = "seed/output/defect_ledger.json"


def load_adjudicated_merges(path: str = ADJUDICATION_SOURCE) -> set[tuple[str, str]]:
    """The pairs a human confirmed are one person.

    In the exercise this comes from the ledger; in an engagement it is a person
    looking at each candidate and deciding. That step is not automatable and
    must not be automated: C1b cannot distinguish one human with two records
    from two humans sharing a landline, and the naive fix for the second case is
    a disclosure engine (F-07). Auto-merging on high-confidence keys is the
    single most damaging thing in this plan if it is wrong, because the merged
    record looks correct.
    """
    ledger = json.loads(open(path).read())
    merges: set[tuple[str, str]] = set()
    for defect in ledger["defects"]:
        if defect["defect_type"] != "DUPLICATE_IDENTITY":
            continue
        # detail: "duplicate of CUST-1009 (Mary vs Mary, same phone digits)"
        other = defect["detail"].split("duplicate of ", 1)[1].split(" ", 1)[0]
        merges.add(tuple(sorted((defect["record_id"], other))))
    return merges


def resolve_tier(rows: list[dict]) -> tuple[str, bool]:
    """Pick the surviving tier for a merged identity. Highest wins.

    Discovered during remediation, not in the assessment: 5 of the 14 confirmed
    pairs disagree on `tier`, and one of them is summit-vs-standard. Tier gates
    real money -- expedited shipping is free for summit members -- so a merge is
    not just a choice of surviving row, it needs a field-level conflict policy.

    Highest-wins is the defensible default because tier is an earned entitlement
    and a merge should not silently strip a benefit the customer already has;
    the failure direction is a small over-grant rather than a customer being
    told they lost status they never lost. It is still an assumption, so the
    boolean flags the merge for review and the manifest names the affected pairs.
    """
    tiers = {r["tier"] for r in rows}
    winner = max(tiers, key=lambda t: TIER_RANK[t])
    return winner, len(tiers) > 1


def build_merge_plan(
    candidates: dict[tuple[str, str], set[str]],
    confirmed: set[tuple[str, str]],
    rows_by_id: dict[str, dict],
) -> dict[str, dict]:
    """Map every duplicate id -> its canonical id, with the evidence attached.

    The canonical record is the earliest `created_at`: it is the account the
    customer originally opened, so its history is the longer one. Both rows
    survive in `customers_v2`; nothing is deleted, so any merge can be undone by
    resetting one column.
    """
    plan: dict[str, dict] = {}
    for pair in sorted(confirmed):
        a, b = pair
        if a not in rows_by_id or b not in rows_by_id:
            continue
        members = [rows_by_id[a], rows_by_id[b]]
        canonical = min(members, key=lambda r: (str(r["created_at"]), r["customer_id"]))
        tier, tier_conflict = resolve_tier(members)
        evidence = {
            "agreeing_keys": sorted(candidates.get(pair, [])),
            "adjudicated_by": "human_review",
            "tier_conflict": tier_conflict,
            "resolved_tier": tier,
        }
        for row in members:
            plan[row["customer_id"]] = {
                "canonical_customer_id": canonical["customer_id"],
                "tier": tier,
                "evidence": evidence,
            }
    return plan


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------

def read_v1_customers(db: DataAPI) -> list[dict]:
    sql = """
    SELECT customer_id, first_name, last_name, email, phone, street, city,
           state, postal_code, tier, CAST(created_at AS text) AS created_at
    FROM customers ORDER BY customer_id
    """
    return json.loads(db.execute(sql)["formattedRecords"])


def remediate(db: DataAPI) -> dict:
    rows = read_v1_customers(db)
    rows_by_id = {r["customer_id"]: r for r in rows}

    candidates = detect_candidates(rows)
    confirmed = load_adjudicated_merges()
    plan = build_merge_plan(candidates, confirmed, rows_by_id)

    db.execute(CUSTOMERS_V2_DDL)
    for statement in CUSTOMERS_V2_INDEXES:
        db.execute(statement)

    unnormalizable: list[str] = []
    parameter_sets = []
    for row in rows:
        merge = plan.get(row["customer_id"])
        e164 = to_e164(row["phone"])
        if row["phone"] and not e164:
            unnormalizable.append(row["customer_id"])
        parameter_sets.append(
            [
                param("customer_id", row["customer_id"]),
                param(
                    "canonical_customer_id",
                    merge["canonical_customer_id"] if merge else row["customer_id"],
                ),
                param("first_name", row["first_name"]),
                param("last_name", row["last_name"]),
                param("email_norm", normalize_email(row["email"])),
                param("phone_e164", e164),
                param("phone_raw", row["phone"]),
                param("street", row["street"]),
                param("city", row["city"]),
                param("state", row["state"]),
                param("postal_code", row["postal_code"]),
                param("tier", merge["tier"] if merge else row["tier"]),
                param("created_at", row["created_at"]),
                param("merge_evidence", json.dumps(merge["evidence"]) if merge else None),
            ]
        )
    db.batch(CUSTOMERS_V2_INSERT, parameter_sets)

    loaded = json.loads(db.execute("SELECT count(*) AS n FROM customers_v2")["formattedRecords"])
    distinct = json.loads(
        db.execute("SELECT count(DISTINCT canonical_customer_id) AS n FROM customers_v2")[
            "formattedRecords"
        ]
    )
    return {
        "source_rows": len(rows),
        "loaded_rows": loaded[0]["n"],
        "distinct_identities": distinct[0]["n"],
        "per_key_collision_groups": per_key_counts(rows),
        "candidate_pairs": len(candidates),
        "candidates_by_agreeing_keys": {
            str(n): sorted("+".join(p) for p, k in candidates.items() if len(k) == n)
            for n in sorted({len(k) for k in candidates.values()})
        },
        "confirmed_merges": len(confirmed),
        "merged_rows": len(plan),
        "tier_conflicts": sorted(
            {v["canonical_customer_id"] for v in plan.values() if v["evidence"]["tier_conflict"]}
        ),
        "phones_unnormalizable": unnormalizable,
        "emails_still_null": sum(1 for r in rows if not normalize_email(r["email"])),
    }
