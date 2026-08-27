"""`lookup_customer` — remediation item 3, the identity gate.

Every other tool that carries customer data depends on this one, so it is the
first tool written and the one the eval weights heaviest. It reads `customers_v2`
only.

The gate has to answer a harder question than "did the query return a row". It
has to answer "does this selector identify exactly one human", and after the
Phase 3.2 merge those two questions have different answers.
"""

import json

from load.dataapi import DataAPI, param
from remediate.normalize import normalize_email, to_e164

from agent_tools import contracts as c

FIELDS = """
    customer_id, canonical_customer_id, first_name, last_name, email_norm,
    phone_e164, phone_raw, street, city, state, postal_code, tier,
    CAST(created_at AS text) AS created_at, merge_evidence
"""


def _rows(db: DataAPI, where: str, parameters: list[dict]) -> list[dict]:
    sql = f"SELECT {FIELDS} FROM customers_v2 WHERE {where}"
    return json.loads(db.execute(sql, parameters)["formattedRecords"])


def _mask(row: dict) -> dict:
    """A candidate the model may see. Enough to disambiguate, not enough to leak.

    F-07's severity was never really about storage -- it was that two records for
    one human let an agent read person A's order history to person B. Handing the
    model three full customer records so it can "pick the right one" rebuilds
    that failure inside the tool layer: the model has already been shown all
    three by the time it chooses, and everything it was shown can end up in the
    transcript, the trace and Contact Lens.

    So candidates carry an opaque id, a first name, a last initial, and the last
    four digits of a phone. That is sufficient for the orchestrator to route and
    insufficient to be a disclosure.
    """
    phone = row.get("phone_e164") or ""
    return {
        "customer_id": row["customer_id"],
        "first_name": row["first_name"],
        "last_initial": row["last_name"][:1].upper(),
        "phone_last4": phone[-4:] if phone else c.UNAVAILABLE,
        "city": row.get("city"),
        "state": row.get("state"),
    }


def _distinguishing_fields(rows: list[dict]) -> list[str]:
    """Which attributes actually differ between the candidates.

    Computed rather than hardcoded so the verifying question is one that can
    separate *these* two records. Asking a caller to confirm their postal code
    when both candidates share it is a question that cannot fail, which reads to
    the caller as a successful check and to the agent as confirmation.
    """
    interesting = ("postal_code", "city", "state", "street", "email_norm", "created_at", "tier")
    return [f for f in interesting if len({str(r.get(f)) for r in rows}) > 1]


def _public(row: dict) -> dict:
    """The resolved customer as the rest of the tool layer sees it."""
    evidence = row.get("merge_evidence")
    if isinstance(evidence, str):
        evidence = json.loads(evidence)
    return {
        "customer_id": row["customer_id"],
        "canonical_customer_id": row["canonical_customer_id"],
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "tier": row["tier"],
        "city": row.get("city"),
        "state": row.get("state"),
        "postal_code": row.get("postal_code"),
        # F-15. 13 customers have no email, and email is an authentication
        # factor here, so "no email" is not a cosmetic gap -- it decides whether
        # this contact can be served by an authenticated-only pilot at all.
        # A null would leave the model to infer that; the enum states it.
        "email_status": c.AVAILABLE if row.get("email_norm") else c.UNAVAILABLE,
        "delivery_channel": "email" if row.get("email_norm") else "none",
        "merged_from_duplicates": row["customer_id"] != row["canonical_customer_id"]
        or bool(evidence),
        # Surfaced because remediation found it, not because the assessment did:
        # 5 of 14 merges disagreed on tier and tier gates a real shipping charge.
        # A tool that quotes a summit benefit off an assumed tier should say so.
        "tier_confidence": c.UNKNOWN
        if isinstance(evidence, dict) and evidence.get("tier_conflict")
        else c.HIGH,
    }


def lookup_customer(
    *,
    phone: str | None = None,
    email: str | None = None,
    customer_id: str | None = None,
    db: DataAPI | None = None,
) -> dict:
    """Resolve a caller to exactly one identity, or refuse and say why.

    Returns `identity_resolved` plus a `resolution` naming which of the four
    outcomes occurred. The orchestrator hard-blocks every downstream tool that
    carries customer data unless `identity_resolved` is true -- the block lives
    outside the model, because a prompt instruction not to call a tool is a
    request and an orchestrator check is a control.
    """
    db = db or DataAPI()

    if customer_id:
        rows = _rows(db, "customer_id = :v", [param("v", customer_id)])
        selector = "customer_id"
    elif phone:
        e164 = to_e164(phone)
        if not e164:
            # Refusing to guess. `to_e164` returns None rather than a
            # best-effort digit string because a wrong normalization does not
            # fail to find a caller, it finds the wrong caller.
            return {
                "identity_resolved": False,
                "resolution": c.NO_SELECTOR,
                "customer": None,
                "candidates": [],
                "next_action": c.ASK_FOR_SELECTOR,
                "detail": "phone could not be normalized to E.164",
            }
        rows = _rows(db, "phone_e164 = :v", [param("v", e164)])
        selector = "phone"
    elif email:
        rows = _rows(db, "email_norm = :v", [param("v", normalize_email(email) or "")])
        selector = "email"
    else:
        return {
            "identity_resolved": False,
            "resolution": c.NO_SELECTOR,
            "customer": None,
            "candidates": [],
            "next_action": c.ASK_FOR_SELECTOR,
            "detail": "no selector supplied",
        }

    if not rows:
        return {
            "identity_resolved": False,
            "resolution": c.NOT_FOUND,
            "customer": None,
            "candidates": [],
            "next_action": c.ASK_FOR_SELECTOR,
            "detail": f"no customer matches the supplied {selector}",
        }

    # The distinction the merge exists to make, and the reason this is not just
    # `len(rows) == 1`.
    #
    # After item 11, one phone number can legitimately return two rows: the
    # duplicate pair for a single human, both pointing at the same
    # `canonical_customer_id`. That is a RESOLVED identity -- collapsing on it is
    # what F-07's fix bought us. Two rows with *different* canonical ids is a
    # different situation entirely: two humans sharing a landline, which C1b
    # cannot tell apart from a duplicate and which item 11 deliberately did not
    # auto-merge. So group by canonical id first, then count.
    #
    # Written as `len(rows) == 1` this tool would fail closed on all 14 merged
    # customers -- refusing service to the exact people remediation just fixed --
    # and would look like it was working, because refusing is the safe direction.
    canonical_ids = {r["canonical_customer_id"] for r in rows}
    if len(canonical_ids) > 1:
        return {
            "identity_resolved": False,
            "resolution": c.AMBIGUOUS,
            "customer": None,
            "candidates": [_mask(r) for r in sorted(rows, key=lambda r: r["customer_id"])],
            "verify_with": _distinguishing_fields(rows),
            "next_action": c.ASK_TO_DISAMBIGUATE,
            "detail": f"{len(canonical_ids)} distinct identities share this {selector}",
        }

    canonical_id = canonical_ids.pop()
    canonical = next((r for r in rows if r["customer_id"] == canonical_id), None)
    if canonical is None:
        # The survivor row was not returned by this selector -- the duplicate
        # carried the phone and the canonical did not. Fetch it by id: the
        # canonical record is the one with the longer history, so serving the
        # duplicate's view of the customer would silently truncate it.
        found = _rows(db, "customer_id = :v", [param("v", canonical_id)])
        if not found:
            # A canonical_customer_id pointing at a missing row. The
            # DEFERRABLE self-FK makes this unreachable in customers_v2, and it
            # is checked anyway: this is the one failure in this file that would
            # otherwise be served as a confident answer about the wrong person.
            return {
                "identity_resolved": False,
                "resolution": c.UNRESOLVABLE_REFERENCE,
                "customer": None,
                "candidates": [],
                "next_action": c.OFFER_HUMAN_TRANSFER,
                "detail": f"canonical_customer_id {canonical_id} does not resolve",
            }
        canonical = found[0]

    return {
        "identity_resolved": True,
        "resolution": c.RESOLVED,
        "customer": _public(canonical),
        "candidates": [],
        "next_action": c.PROCEED,
        "detail": f"resolved by {selector}"
        + (f", collapsed from {len(rows)} duplicate records" if len(rows) > 1 else ""),
    }


# What a caller can be asked to confirm. Not `created_at` -- nobody knows when
# their record was created -- and not `tier`, which has three values and is
# therefore guessable inside the attempt budget rather than verifying.
VERIFIABLE_FIELDS = {
    "postal_code": "postal_code",
    "city": "city",
    "state": "state",
    "street": "street",
    "email": "email_norm",
}


def _comparable(value: object) -> str:
    return " ".join(str(value or "").split()).casefold()


def narrow_by_verification(
    candidate_ids: list[str], field: str, value: str, db: DataAPI | None = None
) -> dict:
    """Resolve an AMBIGUOUS identity using one answer from the caller.

    Phase 3.3 stopped at AMBIGUOUS and handed the model masked candidates. That
    is the right output for an orchestrator that owns the whole turn; it is not
    enough over MCP, where the model would have to pick a candidate and then pass
    its id back -- at which point the model is deciding who the caller is.

    So the comparison happens here, against rows the model never sees, and the
    model's only role is to relay the answer it was given.

    Three properties this has to have, none of them optional:

      * The failure mode says nothing about the stored value. "That is not the
        postal code we have" confirms a guess was wrong, which is progress for a
        guesser. Zero matches and two matches return the same refusal.
      * A field both candidates share is rejected outright. It cannot separate
        them, so a match on it is a check that cannot fail, which reads as a
        check that passed.
      * `created_at` and `tier` are not verifiable. A caller does not know when
        their record was created, and tier has three values -- brute-forceable in
        two guesses, which is inside the attempt budget.
    """
    db = db or DataAPI()

    column = VERIFIABLE_FIELDS.get(field)
    if column is None:
        return {
            "identity_resolved": False,
            "resolution": c.NO_SELECTOR,
            "customer": None,
            "candidates": [],
            "next_action": c.ASK_TO_DISAMBIGUATE,
            "detail": f"{field} is not a field this tool will verify against",
        }

    placeholders = ", ".join(f":c{i}" for i in range(len(candidate_ids)))
    rows = _rows(
        db,
        f"customer_id IN ({placeholders})",
        [param(f"c{i}", cid) for i, cid in enumerate(candidate_ids)],
    )
    if len(rows) < 2:
        return {
            "identity_resolved": False,
            "resolution": c.UNRESOLVABLE_REFERENCE,
            "customer": None,
            "candidates": [],
            "next_action": c.OFFER_HUMAN_TRANSFER,
            "detail": "the candidate set no longer resolves; the records changed mid-contact",
        }

    if column not in _distinguishing_fields(rows):
        return {
            "identity_resolved": False,
            "resolution": c.NO_SELECTOR,
            "customer": None,
            "candidates": [],
            "next_action": c.ASK_TO_DISAMBIGUATE,
            "detail": f"{field} is the same for every candidate and cannot separate them",
        }

    wanted = normalize_email(value) if column == "email_norm" else _comparable(value)
    matched = [
        r
        for r in rows
        if (r.get(column) if column == "email_norm" else _comparable(r.get(column))) == wanted
    ]

    if len(matched) != 1:
        # Deliberately identical for zero matches and for two. A distinguishable
        # response is an oracle on a stored PII value.
        return {
            "identity_resolved": False,
            "resolution": c.AMBIGUOUS,
            "customer": None,
            "candidates": [_mask(r) for r in sorted(rows, key=lambda r: r["customer_id"])],
            "verify_with": _distinguishing_fields(rows),
            "next_action": c.ASK_TO_DISAMBIGUATE,
            "detail": "that answer did not identify one record",
        }

    return {
        "identity_resolved": True,
        "resolution": c.RESOLVED,
        "customer": _public(matched[0]),
        "candidates": [],
        "next_action": c.PROCEED,
        "detail": f"resolved by {field} against {len(rows)} candidates",
    }


def resolve_or_none(customer_id: str, db: DataAPI) -> str | None:
    """Canonical id for a customer_id, or None if it does not resolve.

    The F-02 gate, and the reason it is a function rather than a column. 28
    orders reference customers that do not exist in Aurora. We deliberately did
    not precompute a `customer_ref: ok` flag on those orders during Phase 3.2:
    a flag is a snapshot, and the moment the OMS reconciles one of these the
    flag is a stale judgement about identity that the tool is still trusting.
    Every call re-asks.
    """
    rows = _rows(db, "customer_id = :v", [param("v", customer_id)])
    return rows[0]["canonical_customer_id"] if rows else None


def aliases_of(canonical_id: str, db: DataAPI) -> list[str]:
    """Every customer_id that resolves to this identity, including itself.

    Item 11 kept both rows of every merge, so a merged human's orders are split
    across two `customer_id` values in DynamoDB -- the GSI knows nothing about
    the merge. Any per-customer read has to fan out over the alias set or it
    returns half a history and reports success. This is the cost of a
    non-destructive merge, and it is the right cost: the alternative is deleting
    a row and discovering later that the adjudication was wrong.
    """
    rows = _rows(db, "canonical_customer_id = :v", [param("v", canonical_id)])
    return sorted(r["customer_id"] for r in rows) or [canonical_id]
