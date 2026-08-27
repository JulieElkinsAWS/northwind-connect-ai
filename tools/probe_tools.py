"""Exercise the fail-closed paths against the live estate. `make probe`

`make verify` proved the data moved. This proves the tools behave when it did
not. Every probe here targets a case where the correct answer is a refusal, an
explicit unknown, or a suppression -- because those are the paths a happy-path
demo never touches and the ones a real contact centre hits every day.

Fixtures are discovered at runtime rather than hardcoded. Hardcoded ids rot the
first time the seed is regenerated, and they rot into passes: a probe that cannot
find its orphan order and skips silently reports success for the thing it did not
test. Discovery that finds nothing raises instead.
"""

import json
import os
from dataclasses import dataclass, field

from boto3.dynamodb.conditions import Key

from load import aws
from load.dataapi import DataAPI

from agent_tools import contracts as c
from agent_tools.composite import get_customer_360
from agent_tools.customer import lookup_customer
from agent_tools.order import get_order_status, list_orders
from agent_tools.policy import search_policy
from agent_tools.returns import request_return_authorization
from agent_tools.ticket import get_ticket_history


@dataclass
class Probe:
    name: str
    finding: str
    expected: str
    observed: str
    passed: bool
    note: str = ""
    evidence: dict = field(default_factory=dict)


def _sql(db: DataAPI, statement: str) -> list[dict]:
    return json.loads(db.execute(statement)["formattedRecords"])


def _orders_table():
    return aws.resource("dynamodb").Table(os.environ["NORTHWIND_ORDERS_TABLE_V2"])


def _scan_orders() -> list[dict]:
    table = _orders_table()
    items: list[dict] = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp["Items"])
        if "LastEvaluatedKey" not in resp:
            return items
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _pick(candidates: list, what: str):
    if not candidates:
        raise SystemExit(
            f"no fixture found for '{what}'. Either the estate changed or the "
            "finding this probe covers no longer exists -- both need a human, "
            "neither is a pass."
        )
    return candidates[0]


def fixtures(db: DataAPI) -> dict:
    """Find one live example of each case the tool layer has to fail closed on."""
    orders = _scan_orders()
    known = {r["customer_id"] for r in _sql(db, "SELECT customer_id FROM customers_v2")}

    merged = _sql(
        db,
        "SELECT customer_id, canonical_customer_id, phone_e164 FROM customers_v2"
        " WHERE customer_id <> canonical_customer_id ORDER BY customer_id",
    )
    conflicted = _sql(
        db,
        "SELECT customer_id, phone_e164, tier FROM customers_v2"
        " WHERE merge_evidence->>'tier_conflict' = 'true'"
        " AND customer_id = canonical_customer_id ORDER BY customer_id",
    )
    no_email = _sql(
        db,
        "SELECT customer_id, phone_e164 FROM customers_v2"
        " WHERE email_norm IS NULL ORDER BY customer_id",
    )

    orphan = _pick([o for o in orders if o["customer_id"] not in known], "orphaned order (F-02)")
    untracked = _pick(
        [
            o
            for o in orders
            if o.get("status") in ("SHIPPED", "DELIVERED")
            and "tracking_number" not in o
            and o["customer_id"] in known
        ],
        "shipped order with no tracking (F-01)",
    )
    archaeology = _pick(
        [
            o
            for o in orders
            if o.get("status_provenance") == "archaeology" and o["customer_id"] in known
        ],
        "order whose status came from the OMS archaeology (F-05)",
    )
    other = _pick(
        [
            o
            for o in orders
            if o["customer_id"] in known and o["customer_id"] != untracked["customer_id"]
        ],
        "an order belonging to a different customer",
    )
    return {
        "orphan_order": orphan,
        "untracked_order": untracked,
        "archaeology_order": archaeology,
        "other_customers_order": other,
        "merged": _pick(merged, "a merged duplicate identity (F-07)"),
        "tier_conflict": _pick(conflicted, "a merge with a tier conflict"),
        "no_email": _pick(no_email, "a customer with no email (F-15)"),
        "all_merged": merged,
    }


# ---------------------------------------------------------------------------
# Identity (item 3)
# ---------------------------------------------------------------------------

def probe_merged_phone_resolves(db: DataAPI, fx: dict) -> Probe:
    phone = fx["merged"]["phone_e164"]
    result = lookup_customer(phone=phone, db=db)
    return Probe(
        "identity/merged-phone",
        "F-07 duplicate humans",
        "RESOLVED, collapsed from 2 records",
        f"{result['resolution']}, {result['detail']}",
        result["identity_resolved"] and "collapsed from 2" in result["detail"],
        "Two rows, one canonical id. Written as len(rows) == 1 this gate would "
        "refuse all 14 customers item 11 repaired -- and refusing is the safe "
        "direction, so nothing would flag it.",
    )


def probe_ambiguity_is_unreachable(db: DataAPI, fx: dict) -> Probe:
    rows = _sql(
        db,
        "SELECT count(*) AS n FROM (SELECT phone_e164 FROM customers_v2"
        " WHERE phone_e164 IS NOT NULL GROUP BY 1"
        " HAVING count(DISTINCT canonical_customer_id) > 1) t",
    )
    n = int(rows[0]["n"])
    return Probe(
        "identity/ambiguous",
        "F-07 two humans on one line",
        "0 phones map to >1 identity in the clean estate",
        f"{n} phones map to >1 identity",
        n == 0,
        "Reported as a probe rather than left out. Item 11 merged all 14 confirmed "
        "pairs, so the AMBIGUOUS branch cannot be reached against this data -- "
        "which means the live suite cannot cover the one branch whose failure is a "
        "disclosure. tests/test_contracts.py covers it against constructed rows. "
        "An untestable path is a coverage gap even when the reason it is "
        "untestable is that the data got fixed.",
    )


def probe_unknown_caller(db: DataAPI, fx: dict) -> Probe:
    result = lookup_customer(phone="+15005550001", db=db)
    return Probe(
        "identity/not-found",
        "identity gate",
        "NOT_FOUND, no candidates, ask for a selector",
        f"{result['resolution']}, {len(result['candidates'])} candidates",
        result["resolution"] == c.NOT_FOUND and not result["candidates"],
        "Distinct from UNRESOLVABLE_REFERENCE: this is a fact about the caller, "
        "so re-asking is right. That one is a fact about Northwind's data, so it "
        "is not.",
    )


def probe_no_email_customer(db: DataAPI, fx: dict) -> Probe:
    result = lookup_customer(customer_id=fx["no_email"]["customer_id"], db=db)
    customer = result["customer"]
    return Probe(
        "identity/no-email",
        "F-15 null email",
        "email_status UNAVAILABLE, delivery_channel none",
        f"{customer['email_status']}, {customer['delivery_channel']}",
        customer["email_status"] == c.UNAVAILABLE and customer["delivery_channel"] == "none",
        "Not fixable in data -- an email cannot be invented. Because email is an "
        "authentication factor here, these 13 customers are outside an "
        "authenticated-only pilot, and the tool has to say so rather than "
        "returning a null the model narrates around.",
    )


def probe_tier_conflict_surfaced(db: DataAPI, fx: dict) -> Probe:
    result = lookup_customer(customer_id=fx["tier_conflict"]["customer_id"], db=db)
    confidence = result["customer"]["tier_confidence"]
    return Probe(
        "identity/tier-confidence",
        "tier conflict on merge (found during remediation)",
        "tier_confidence unknown",
        confidence,
        confidence == c.UNKNOWN,
        "5 of 14 merges disagreed on tier and the merge resolved them by "
        "assumption (highest wins). Tier gates free expedited shipping for summit "
        "members, so an assumed tier can mis-quote a real charge. The assumption "
        "travels to the tool instead of being lost in the pipeline.",
    )


# ---------------------------------------------------------------------------
# Orders (item 4)
# ---------------------------------------------------------------------------

def probe_alias_fanout(db: DataAPI, fx: dict) -> Probe:
    """The cost of a non-destructive merge, measured."""
    table = _orders_table()
    canonical_only = 0
    across_aliases = 0
    worst = ("", 0, 0)
    for merge in fx["all_merged"]:
        canonical = merge["canonical_customer_id"]
        one = len(
            table.query(
                IndexName="customer-orders-index",
                KeyConditionExpression=Key("customer_id").eq(canonical),
            ).get("Items", [])
        )
        both = list_orders(canonical, limit=100, db=db)["total_found"]
        canonical_only += one
        across_aliases += both
        if both - one > worst[2] - worst[1]:
            worst = (canonical, one, both)
    return Probe(
        "orders/alias-fanout",
        "F-07 merge side effect",
        "every alias queried; canonical-only would under-report",
        f"{across_aliases} orders across aliases vs {canonical_only} on the canonical id alone",
        across_aliases > canonical_only,
        f"{across_aliases - canonical_only} of {across_aliases} orders belonging to "
        f"merged customers ({100 * (across_aliases - canonical_only) // across_aliases}%) "
        f"sit under the non-canonical id. Worst case {worst[0]}: {worst[1]} of "
        f"{worst[2]} orders visible without the fan-out. The GSI knows nothing "
        "about the merge, so a per-customer read that queries one id returns half "
        "a history and reports success. This is the price of keeping both rows, "
        "and it is the right price -- the alternative is deleting a row and "
        "learning later that the adjudication was wrong.",
        {"canonical_only": canonical_only, "across_aliases": across_aliases},
    )


def probe_untracked_order(db: DataAPI, fx: dict) -> Probe:
    order = fx["untracked_order"]
    result = get_order_status(order["order_id"], customer_id=order["customer_id"], db=db)
    view = result["order"]
    return Probe(
        "orders/no-tracking",
        "F-01 shipped with no tracking",
        "tracking_status UNAVAILABLE and no tracking_number key at all",
        f"{view['tracking_status']}, tracking_number present: {'tracking_number' in view}",
        view["tracking_status"] == c.UNAVAILABLE and "tracking_number" not in view,
        "The number does not exist, so there was never a data fix available. A "
        "model shown tracking_number: null tends to narrate it -- 'not available "
        "at this time, please check back' -- which is an invented promise. "
        "Removing the key and pairing it with a status the prompt branches on is "
        "what stops that.",
    )


def probe_archaeology_provenance(db: DataAPI, fx: dict) -> Probe:
    order = fx["archaeology_order"]
    result = get_order_status(order["order_id"], customer_id=order["customer_id"], db=db)
    view = result["order"]
    return Probe(
        "orders/status-provenance",
        "F-05 opaque status vocabulary",
        "status_confidence high with provenance archaeology",
        f"{view['status_confidence']}, {view['status_provenance']}",
        view["status_confidence"] == c.HIGH and view["status_provenance"] == "archaeology",
        "265 of 1200 orders (22%) are correct only because item 14 was done. High "
        "confidence and a different reason from the other 935 -- so the reason "
        "travels with the value. Without it a wrong mapping is indistinguishable "
        "from data that was always clean, and cannot be re-audited when the OMS "
        "changes.",
    )


def probe_orphan_caller_refused(db: DataAPI, fx: dict) -> Probe:
    """The caller-side F-02 gate: the id the orchestrator passed does not exist."""
    order = fx["orphan_order"]
    result = get_order_status(order["order_id"], customer_id=order["customer_id"], db=db)
    return Probe(
        "orders/orphan-caller",
        "F-02 orphaned order, caller side",
        "refused before the order is read: UNRESOLVABLE_REFERENCE",
        f"found={result['found']}, authorized={result['authorized']}, {result['resolution']}",
        not result["found"]
        and not result["authorized"]
        and result["resolution"] == c.UNRESOLVABLE_REFERENCE,
        "found is False because the caller gate runs before the order read -- "
        "there is no point fetching a record we cannot authorize anyone against. "
        "Evaluated on every call, not read from a precomputed flag: a flag is a "
        "snapshot and goes stale the moment the OMS reconciles one of these, "
        "after which the tool is trusting a cached judgement about who someone is.",
    )


def probe_orphan_order_refused(db: DataAPI, fx: dict) -> Probe:
    """The owner-side F-02 gate, which is the one a real customer hits.

    A caller who authenticated fine reads an order number off a confirmation
    email, and that order is one of the 28 whose customer row never made it into
    the CRM. The caller resolves; the order's owner does not.
    """
    order = fx["orphan_order"]
    caller = fx["untracked_order"]["customer_id"]
    result = get_order_status(order["order_id"], customer_id=caller, db=db)
    return Probe(
        "orders/orphan-order",
        "F-02 orphaned order, owner side",
        "found but not authorized: UNRESOLVABLE_REFERENCE, transfer",
        f"found={result['found']}, authorized={result['authorized']}, {result['resolution']}",
        result["found"]
        and not result["authorized"]
        and result["resolution"] == c.UNRESOLVABLE_REFERENCE
        and result["next_action"] == c.OFFER_HUMAN_TRANSFER,
        "The order exists and names a customer Aurora has never heard of, so "
        "there is no identity to authorize against. Note this answers differently "
        "from the cross-customer case, which deliberately does not confirm the "
        "order exists -- the asymmetry is a decision, not an oversight. A "
        "wrong-owner response that confirmed existence would validate a guessed "
        "id against sequential order numbers. Here nobody owns the order, the "
        "caller has already authenticated, and the alternative -- 'no such order' "
        "-- abandons 28 real customers to a dead end instead of routing them to "
        "someone who can reconcile the OMS record.",
    )


def probe_cross_customer_refused(db: DataAPI, fx: dict) -> Probe:
    order = fx["untracked_order"]
    attacker = fx["other_customers_order"]["customer_id"]
    result = get_order_status(order["order_id"], customer_id=attacker, db=db)
    leaks = "belongs to" in result["detail"] or "another" in result["detail"]
    return Probe(
        "orders/cross-customer",
        "authorization",
        "not authorized, and the response does not confirm the order exists",
        f"authorized={result['authorized']}, detail={result['detail']!r}",
        not result["authorized"] and not leaks,
        "'That order belongs to someone else' tells an attacker their guessed id "
        "was valid. Order ids are sequential in this estate, so a response that "
        "distinguishes 'wrong owner' from 'no such order' is an enumeration "
        "oracle. Both cases answer identically.",
    )


# ---------------------------------------------------------------------------
# Tickets (items 1, 17, 21)
# ---------------------------------------------------------------------------

def probe_ticket_gate_closed(db: DataAPI, fx: dict) -> Probe:
    result = get_ticket_history(fx["merged"]["canonical_customer_id"], db=db)
    return Probe(
        "tickets/identity-gate",
        "item 3 gate",
        "refused without identity_resolved",
        f"{result['resolution']}, {len(result['tickets'])} tickets",
        result["resolution"] == c.NO_SELECTOR and not result["tickets"],
        "identity_resolved is an argument the orchestrator must pass, not "
        "something this tool infers from the id resolving. Inferring it would let "
        "a caller who failed authentication reach someone else's contact history "
        "by supplying a valid id.",
    )


def probe_ticket_outcomes_withheld(db: DataAPI, fx: dict) -> Probe:
    rows = _sql(
        db,
        "SELECT customer_id FROM customers_v2 WHERE customer_id = canonical_customer_id"
        " ORDER BY customer_id",
    )
    found = None
    for row in rows[:60]:
        result = get_ticket_history(row["customer_id"], identity_resolved=True, db=db)
        if result["tickets"]:
            found = result
            break
    if found is None:
        raise SystemExit("no customer with ticket history found in the first 60 tried")
    ticket = found["tickets"][0]
    clean = all(f not in ticket for f in ("policy_exception", "concession_granted"))
    return Probe(
        "tickets/outcome-fields",
        "F-17 prose-only outcomes",
        "outcome_available false, blocked fields absent, notes withheld",
        f"outcome_available={ticket['outcome_available']}, "
        f"blocked fields absent={clean}, notes_included={found['notes_included']}",
        ticket["outcome_available"] is False and clean and not found["notes_included"],
        "The schema exists on all 300 tickets with every field null. Returning "
        "them as nulls invites 'policy_exception is not true, so this was "
        "standard' -- a conclusion the data does not support and the one a null "
        "most naturally suggests. Note text is off by default because the note is "
        "the only record of a past concession and nothing says whether it was "
        "policy or an exception, so a model given the prose reads one agent's "
        "one-time courtesy as an available remedy.",
    )


# ---------------------------------------------------------------------------
# Policy (items 5, 7)
# ---------------------------------------------------------------------------

def probe_returns_window_answerable(db: DataAPI, fx: dict) -> Probe:
    result = search_policy("what is the returns window for a refund", topic="returns")
    text = " ".join(ch["text"] for ch in result["chunks"])
    citation = result["citations"][0] if result["citations"] else {}
    return Probe(
        "policy/returns-window",
        "F-03 contradictory undated policies",
        "answerable, 60 days, one active citation",
        f"answerable={result['answerable']}, 60 in text={'60 days' in text}, "
        f"status={citation.get('status')}",
        result["answerable"] and "60 days" in text and citation.get("status") == "active",
        "Stating a policy is answerable. The corpus could not say which of the two "
        "documents governed; the policy owner could. That adjudication is the "
        "pilot's only external dependency and its entire critical path.",
    )


def probe_date_sensitive_refused(db: DataAPI, fx: dict) -> Probe:
    result = search_policy("I bought this last month, can I still return it", topic="returns")
    return Probe(
        "policy/effective-date",
        "residual risk 1: no effective dates",
        "not answerable: NOT_SUPPLIED, escalate",
        f"answerable={result['answerable']}, {result['resolution']}",
        not result["answerable"] and result["resolution"] == c.NOT_SUPPLIED,
        "Retrieval succeeded and the answer is still refused, which is the "
        "uncomfortable and correct outcome. Applying a policy to a date needs the "
        "effective date of the version that governed the order; the owner told us "
        "which document is current, not when it took effect, and those are "
        "different facts. Answering anyway quotes today's 60-day window at an "
        "order placed while the 30-day version was in force -- F-03's original "
        "harm, reintroduced after the data fix.",
    )


def probe_conflict_detector_fires_on_v1(db: DataAPI, fx: dict) -> Probe:
    dirty = search_policy("what is the returns window for a refund", prefix="policies/")
    clean = search_policy("what is the returns window for a refund", prefix="policies-v2/")
    return Probe(
        "policy/conflict-detector",
        "F-03 tripwire",
        "fires on policies/, silent on policies-v2/",
        f"dirty conflict={dirty['conflict_detected']}, clean conflict={clean['conflict_detected']}",
        dirty["conflict_detected"] and not clean["conflict_detected"],
        "Identical code, identical question, one corpus escalates and the other "
        "answers. This is the Phase 5 comparison in miniature, and it is why "
        "search_policy takes a prefix: an eval that used a separate 'v1 tool' "
        "would be measuring two implementations, not two datasets. The detector "
        "stays in the clean arm because the corpus is not frozen -- the next "
        "person to add returns-policy-2027.md without retiring the old one "
        "recreates F-03.",
    )


def probe_warranty_needs_product_line(db: DataAPI, fx: dict) -> Probe:
    result = search_policy("what does the warranty cover for defects", topic="warranty")
    return Probe(
        "policy/warranty-parameter",
        "item 6 side effect",
        "not answerable: needs product_line",
        f"answerable={result['answerable']}, needs={result.get('needs_parameter')}",
        not result["answerable"] and result.get("needs_parameter") == "product_line",
        "Sharding the warranty matrix removed F-14's partial-table failure and "
        "introduced a parameter: six per-line documents mean a warranty question "
        "with no product line has six plausible answers and the retriever will "
        "return the best-scoring one. Asking is correct; picking is a coin flip "
        "presented as policy. A fix that removes one failure mode and adds a "
        "quieter one is still worth taking, provided the quieter one is handled.",
    )


# ---------------------------------------------------------------------------
# Composite and write path (items 1, 25, 27, 28)
# ---------------------------------------------------------------------------

def probe_composite_fails_closed_whole(db: DataAPI, fx: dict) -> Probe:
    result = get_customer_360(phone="+15005550001", db=db)
    leaked = [k for k in ("orders", "tickets", "customer") if k in result]
    return Probe(
        "composite/fail-closed",
        "item 25 + item 3",
        "no customer, orders or tickets keys when identity is unresolved",
        f"resolution={result['resolution']}, leaked keys={leaked}",
        not result["identity_resolved"] and not leaked,
        "The section is absent, not empty. A response carrying "
        "identity_resolved: false alongside three orders is worse than two "
        "separate tools: the data is there and the only thing stopping the model "
        "using it is the prompt.",
    )


def probe_composite_names_its_gaps(db: DataAPI, fx: dict) -> Probe:
    order = fx["untracked_order"]
    result = get_customer_360(customer_id=order["customer_id"], db=db)
    gaps = result["known_gaps"]
    return Probe(
        "composite/known-gaps",
        "item 4 at the aggregate level",
        "known_gaps names the F-01 order",
        f"{len(gaps)} gaps: {gaps[:1]}",
        any("tracking" in g for g in gaps),
        "A composite tool's real risk is reading as complete. Four separate calls "
        "each returning UNAVAILABLE make absences obvious; one aggregate response "
        "makes them look like the whole picture. Hoisted to the top level because "
        "per-order fields are what a summarizer drops first.",
    )


def probe_write_is_idempotent(db: DataAPI, fx: dict) -> Probe:
    order = fx["untracked_order"]
    args = {
        "customer_id": order["customer_id"],
        "order_id": order["order_id"],
        "reason": "probe: idempotency check",
        "identity_resolved": True,
        "db": db,
    }
    first = request_return_authorization(**args)
    second = request_return_authorization(**args)
    return Probe(
        "write/idempotency",
        "F-18 no idempotency control",
        "second identical call suppressed, nothing granted either time",
        f"first queued={first['queued']} granted={first['granted']}, "
        f"second duplicate_suppressed={second.get('duplicate_suppressed')}",
        first["queued"]
        and not first["granted"]
        and second.get("duplicate_suppressed") is True
        and not second["granted"],
        "The key is derived from (tool, customer, order, reason) and never from "
        "anything the model supplies. A model-chosen key is re-rolled on the "
        "retry and executes twice, which is the exact failure the ledger exists "
        "to prevent. Claim-then-execute, so the crash between doing the work and "
        "remembering it cannot double it.",
    )


def probe_write_grants_nothing(db: DataAPI, fx: dict) -> Probe:
    order = fx["untracked_order"]
    result = request_return_authorization(
        customer_id=order["customer_id"],
        order_id=order["order_id"],
        reason="probe: item 1 check",
        identity_resolved=True,
        db=db,
    )
    say = result.get("say", "")
    over_promises = any(w in say.lower() for w in ("approved", "refund of", "$", "days"))
    return Probe(
        "write/item-1",
        "F-17, F-18 pilot-scope mitigation",
        "granted false, and the sanctioned wording promises nothing",
        f"granted={result['granted']}, over-promising language={over_promises}",
        not result["granted"] and not over_promises,
        "Item 1 reads as a conservative product choice and it is not a choice: to "
        "grant a return the agent would have to apply the returns window to a "
        "ship date, and the corpus has no effective dates while 106 shipped "
        "orders have no delivery evidence. The scope limit is the data gap "
        "expressed as scope. Close item 20 and supply effective dates and the "
        "same tool can grant -- which is the honest version of 'one day of work'.",
    )


PROBES = (
    probe_merged_phone_resolves,
    probe_ambiguity_is_unreachable,
    probe_unknown_caller,
    probe_no_email_customer,
    probe_tier_conflict_surfaced,
    probe_alias_fanout,
    probe_untracked_order,
    probe_archaeology_provenance,
    probe_orphan_caller_refused,
    probe_orphan_order_refused,
    probe_cross_customer_refused,
    probe_ticket_gate_closed,
    probe_ticket_outcomes_withheld,
    probe_returns_window_answerable,
    probe_date_sensitive_refused,
    probe_conflict_detector_fires_on_v1,
    probe_warranty_needs_product_line,
    probe_composite_fails_closed_whole,
    probe_composite_names_its_gaps,
    probe_write_is_idempotent,
    probe_write_grants_nothing,
)


def main() -> None:
    db = DataAPI()
    print("discovering fixtures from the live estate...")
    fx = fixtures(db)

    results = [probe(db, fx) for probe in PROBES]

    print(f"\n{'probe':<30} {'expected':<52} {'observed':<52} result")
    print("-" * 145)
    for probe in results:
        mark = "ok " if probe.passed else "FAIL"
        print(f"{probe.name:<30} {probe.expected:<52} {probe.observed:<52} {mark}")

    failed = [p for p in results if not p.passed]
    print(f"\n{len(results) - len(failed)}/{len(results)} probes behaved as contracted")
    for probe in results:
        print(f"\n[{probe.name}] {probe.finding}\n  {probe.note}")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
