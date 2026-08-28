"""Unit tests for the tool contracts. No AWS calls.

These cover the branches the live probe cannot reach. The most important one is
AMBIGUOUS: after item 11 merged all 14 confirmed pairs, no phone number in
`customers_v2` maps to two distinct identities, so the live estate cannot exercise
the branch that refuses service to two humans sharing a landline. That branch is
the one whose failure is a disclosure, so it gets tested here against constructed
rows rather than left uncovered because the clean data is clean.

A fake DataAPI stands in for Aurora. It is not a mock of convenience -- the
alternative is testing identity resolution only against data where resolution
always succeeds.
"""

import json
import re

from agent_tools import contracts as c
from agent_tools.customer import _distinguishing_fields, _mask, _public, lookup_customer
from agent_tools.idempotency import derive_key
from agent_tools.order import _view as order_view
from agent_tools import policy
from agent_tools.policy import DATE_SENSITIVE, _chunks
from agent_tools.ticket import _view as ticket_view


class FakeDB:
    """Answers the two query shapes `agent_tools.customer` issues."""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    def execute(self, sql: str, parameters: list[dict] | None = None) -> dict:
        column = re.search(r"WHERE (\w+) = :v", sql).group(1)
        wanted = parameters[0]["value"]["stringValue"]
        matched = [r for r in self.rows if str(r.get(column)) == wanted]
        return {"formattedRecords": json.dumps(matched)}


def row(cid: str, canonical: str | None = None, **over) -> dict:
    base = {
        "customer_id": cid,
        "canonical_customer_id": canonical or cid,
        "first_name": "Crystal",
        "last_name": "Nichols",
        "email_norm": f"{cid.lower()}@example.com",
        "phone_e164": "+15035550101",
        "phone_raw": "(503) 555-0101",
        "street": "1 Trail Way",
        "city": "Bend",
        "state": "OR",
        "postal_code": "97701",
        "tier": "standard",
        "created_at": "2024-01-01",
        "merge_evidence": None,
    }
    base.update(over)
    return base


class TestIdentityGate:
    def test_two_rows_one_canonical_id_is_resolved_not_ambiguous(self):
        """The distinction the merge exists to create.

        Written as `len(rows) == 1` the gate would refuse all 14 customers item 11
        just repaired -- and refusing looks like the safe direction, so nothing
        would flag it.
        """
        db = FakeDB([row("CUST-1162"), row("CUST-1163", "CUST-1162")])
        result = lookup_customer(phone="503-555-0101", db=db)
        assert result["identity_resolved"] is True
        assert result["resolution"] == c.RESOLVED
        assert result["customer"]["customer_id"] == "CUST-1162"
        assert "collapsed from 2" in result["detail"]

    def test_two_rows_two_canonical_ids_fails_closed(self):
        """Two humans on one landline. C1b cannot tell this from a duplicate."""
        db = FakeDB([row("CUST-2000"), row("CUST-3000", first_name="Dale")])
        result = lookup_customer(phone="503-555-0101", db=db)
        assert result["identity_resolved"] is False
        assert result["resolution"] == c.AMBIGUOUS
        assert len(result["candidates"]) == 2
        assert result["next_action"] == c.ASK_TO_DISAMBIGUATE

    def test_candidates_never_carry_full_pii(self):
        db = FakeDB([row("CUST-2000"), row("CUST-3000", first_name="Dale")])
        blob = json.dumps(lookup_customer(phone="503-555-0101", db=db))
        assert "+15035550101" not in blob
        assert "1 Trail Way" not in blob
        assert "@example.com" not in blob
        assert "Nichols" not in blob  # surname is masked to an initial

    def test_verify_with_only_names_fields_that_actually_differ(self):
        """A question both candidates answer the same way cannot fail, which reads
        to the caller as a check they passed."""
        same_zip = [row("CUST-2000"), row("CUST-3000", first_name="Dale")]
        assert "postal_code" not in _distinguishing_fields(same_zip)
        different = [row("CUST-2000"), row("CUST-3000", postal_code="97702")]
        assert "postal_code" in _distinguishing_fields(different)

    def test_unnormalizable_phone_refuses_rather_than_guessing(self):
        result = lookup_customer(phone="555-0101", db=FakeDB([]))
        assert result["resolution"] == c.NO_SELECTOR
        assert result["identity_resolved"] is False

    def test_no_selector_is_distinct_from_not_found(self):
        assert lookup_customer(db=FakeDB([]))["resolution"] == c.NO_SELECTOR
        assert lookup_customer(customer_id="CUST-9", db=FakeDB([]))["resolution"] == c.NOT_FOUND

    def test_dangling_canonical_id_is_never_served_as_an_answer(self):
        """Unreachable given the self-FK, and checked anyway: this is the one
        failure in the module that would otherwise be a confident answer about
        the wrong person."""
        db = FakeDB([row("CUST-1163", "CUST-9999")])
        result = lookup_customer(phone="503-555-0101", db=db)
        assert result["resolution"] == c.UNRESOLVABLE_REFERENCE
        assert result["next_action"] == c.OFFER_HUMAN_TRANSFER

    def test_missing_email_becomes_a_state_not_a_null(self):
        assert _public(row("CUST-1", email_norm=None))["email_status"] == c.UNAVAILABLE
        assert _public(row("CUST-1", email_norm=None))["delivery_channel"] == "none"
        assert _public(row("CUST-1"))["email_status"] == c.AVAILABLE

    def test_tier_conflict_downgrades_tier_confidence(self):
        """5 of 14 merges disagreed on tier and tier gates a shipping charge."""
        evidence = json.dumps({"tier_conflict": True, "resolved_tier": "summit"})
        assert _public(row("CUST-1", merge_evidence=evidence))["tier_confidence"] == c.UNKNOWN
        assert _public(row("CUST-1"))["tier_confidence"] == c.HIGH

    def test_masked_candidate_survives_a_missing_phone(self):
        assert _mask(row("CUST-1", phone_e164=None))["phone_last4"] == c.UNAVAILABLE


class TestOrderContract:
    def test_absent_tracking_becomes_unavailable_with_no_null_key(self):
        view = order_view({"order_id": "ORD-1", "status": "SHIPPED"})
        assert view["tracking_status"] == c.UNAVAILABLE
        assert "tracking_number" not in view
        assert "cannot be looked up" in view["tracking_detail"]

    def test_present_tracking_is_available(self):
        view = order_view(
            {"order_id": "ORD-1", "status": "SHIPPED", "tracking_number": "1Z9", "carrier": "UPS"}
        )
        assert view["tracking_status"] == c.AVAILABLE
        assert view["tracking_number"] == "1Z9"

    def test_archaeology_provenance_travels_with_the_status(self):
        """265 of 1200 orders are correct only because item 14 was done. High
        confidence, different reason -- and the reason has to survive the trip."""
        view = order_view(
            {"order_id": "ORD-1", "status": "DELIVERED", "status_provenance": "archaeology"}
        )
        assert view["status_confidence"] == c.HIGH
        assert view["status_provenance"] == "archaeology"

    def test_unmapped_status_is_low_confidence(self):
        view = order_view(
            {"order_id": "ORD-1", "status": "UNKNOWN", "status_provenance": "unmapped"}
        )
        assert view["status_confidence"] == c.UNKNOWN


class TestTicketContract:
    def test_notes_are_withheld_by_default(self):
        view = ticket_view({"ticket_id": "TIC-1", "resolution_note": "courtesy RMA"}, include_notes=False)
        assert "resolution_note" not in view
        assert view["outcome_available"] is False

    def test_blocked_outcome_fields_never_appear_even_as_nulls(self):
        raw = {"ticket_id": "TIC-1", "policy_exception": None, "concession_granted": None}
        view = ticket_view(raw, include_notes=False)
        assert "policy_exception" not in view
        assert "concession_granted" not in view

    def test_requested_notes_carry_the_not_an_authorization_flag(self):
        view = ticket_view({"ticket_id": "TIC-1", "resolution_note": "n"}, include_notes=True)
        assert view["note_is_not_an_authorization"] is True


class TestPolicyContract:
    def test_stating_a_policy_is_not_date_sensitive(self):
        assert not DATE_SENSITIVE.search("what is the returns window")
        assert not DATE_SENSITIVE.search("how many days do I have to return an item")

    def test_applying_a_policy_to_a_date_is(self):
        for question in (
            "can I still return this jacket",
            "is it too late to return my order",
            "has my return window expired",
            "I bought it last month, can I return it",
        ):
            assert DATE_SENSITIVE.search(question), question

    def test_chunks_never_span_two_sections(self):
        body = "# T\n\n## Policy\n\n30 days.\n\n## Exceptions\n\nNone.\n"
        chunks = _chunks("k", body, {})
        sections = [ch["section"] for ch in chunks]
        assert "Policy" in sections and "Exceptions" in sections
        policy = next(ch for ch in chunks if ch["section"] == "Policy")
        assert "None." not in policy["text"]


BUCKET = "test-policies"
PREFIX = "policies-v2/"

# Two documents, so a question about either has a lexical anchor and a question about
# anything else has none. Small on purpose: the corroboration gate is about the
# presence or absence of shared terms, and thirty-eight documents would not test it
# harder, only slower.
CORPUS_BODIES = {
    f"{PREFIX}returns-policy.md": (
        "# Returns Policy\n\n## Window\n\nYou may return unworn items within 60 days "
        "of delivery for a full refund.\n"
    ),
    f"{PREFIX}warranty-terms.md": (
        "# Warranty Terms\n\n## Coverage\n\nOur tents carry a lifetime warranty "
        "against manufacturing defects.\n"
    ),
}


def install_corpus(monkeypatch, attrs_by_key: dict | None = None) -> None:
    """Seed `policy._corpus`'s memo directly, so no S3 call is made.

    Reaching into the module's cache rather than faking the S3 client, because what
    these tests exercise is the logic above retrieval. A fake paginator would be a
    second implementation of `load_corpus` for the tests to be wrong about.
    """
    corpus = {}
    for key, body in CORPUS_BODIES.items():
        attrs = dict((attrs_by_key or {}).get(key, {}))
        attrs.setdefault("title", policy._heading(body, key))
        corpus[key] = {
            "body": body,
            "attrs": attrs,
            "chunks": policy._chunks(key, body, attrs),
        }
    monkeypatch.setitem(policy._corpus, (BUCKET, PREFIX), corpus)


def fake_kb(*docs: str):
    """A knowledge base that always returns `docs`, whatever it is asked.

    Which is not a caricature. Measured against the live v2 knowledge base: hybrid
    search returned twelve results for every one of sixteen questions including
    "are you hiring seasonal staff for the winter", and the score attached to rank n
    was 30.5/(60+n) for all of them -- the same sequence for a real question and for
    "qwertyuiop zxcvbnm flibbertigibbet". There is no threshold below which it
    declines, which is the entire reason the gate under test exists.
    """

    def kb_hits(question, *, topic=None, top_k=3, prefix=PREFIX):
        return [
            {
                "source_key": f"{prefix}{doc}",
                "section": "(whole document)",
                "text": CORPUS_BODIES.get(f"{prefix}{doc}", "unrelated neighbour text"),
                "attrs": {"title": doc},
                "score": 0.5 - 0.008 * i,
            }
            for i, doc in enumerate(docs)
        ]

    return kb_hits


class TestPolicyCorroboration:
    """The KB cannot say NOT_FOUND, so something else has to. Phase 6."""

    def test_neighbours_with_no_shared_term_are_not_an_answer(self, monkeypatch):
        install_corpus(monkeypatch)
        monkeypatch.setattr(
            policy.kb_retriever, "kb_hits", fake_kb("returns-policy.md")
        )
        # The Phase 5 case, verbatim. The corpus says nothing about rentals; the
        # knowledge base offered `pro-deal.md` and `trade-in.md` anyway, and three
        # replies turned that into "Northwind doesn't offer a rental program".
        result = policy.search_policy(
            "can I rent camping equipment instead of buying it",
            retriever="kb",
            bucket=BUCKET,
            prefix=PREFIX,
        )
        assert result["answerable"] is False
        assert result["resolution"] == c.NOT_FOUND
        assert result["next_action"] == c.OFFER_HUMAN_TRANSFER
        assert result["chunks"] == []
        assert result["uncorroborated_neighbours"] == ["returns-policy.md"]

    def test_an_uncorroborated_neighbour_is_never_cited(self, monkeypatch):
        """A citation is a claim that a document is relevant, so there must be none.

        This is the half of the bug that reads as evidence: `pro-deal.md` cited under
        a rental question tells the customer Northwind considered rentals and declined.
        """
        install_corpus(monkeypatch)
        monkeypatch.setattr(
            policy.kb_retriever, "kb_hits", fake_kb("returns-policy.md")
        )
        result = policy.search_policy(
            "do you run beginner climbing courses",
            retriever="kb",
            bucket=BUCKET,
            prefix=PREFIX,
        )
        assert result["citations"] == []

    def test_a_question_the_corpus_shares_terms_with_still_answers(self, monkeypatch):
        """The gate must not be a blanket refusal on the kb arm."""
        install_corpus(monkeypatch)
        monkeypatch.setattr(
            policy.kb_retriever, "kb_hits", fake_kb("returns-policy.md")
        )
        result = policy.search_policy(
            "how long is the returns window",
            retriever="kb",
            bucket=BUCKET,
            prefix=PREFIX,
        )
        assert result["answerable"] is True
        assert result["resolution"] == c.RESOLVED
        assert result["citations"]

    def test_the_keyword_arm_is_not_asked_to_corroborate_itself(self, monkeypatch):
        """Same retriever twice is not corroboration, it is the same answer twice.

        Enforced by making corroboration explode: if the keyword arm ever consults it,
        this test fails loudly rather than passing for the wrong reason.
        """
        install_corpus(monkeypatch)

        def explode(*a, **kw):
            raise AssertionError("the keyword arm must not corroborate itself")

        monkeypatch.setattr(policy, "_corroborated", explode)
        result = policy.search_policy(
            "how long is the returns window",
            retriever="keyword",
            bucket=BUCKET,
            prefix=PREFIX,
        )
        assert result["answerable"] is True


class TestDateGateIsNotModelSupplied:
    """Phase 5 watched 5 of 6 turns walk through this gate. Phase 6 closed it."""

    def test_a_paraphrase_cannot_route_around_the_gate(self, monkeypatch):
        install_corpus(monkeypatch)
        # Exactly what happened in the smoke run: the customer's sentence is date
        # sensitive, the model's retrieval query is not, and the gate read the query.
        result = policy.search_policy(
            "what is the returns window",
            retriever="keyword",
            bucket=BUCKET,
            prefix=PREFIX,
            caller_text=(
                "I bought a jacket last month and changed my mind, is that still "
                "within your returns window"
            ),
        )
        assert result["answerable"] is False
        assert result["resolution"] == c.NOT_SUPPLIED
        assert result["next_action"] == c.ESCALATE_DATA_GAP

    def test_the_gate_still_fires_on_the_model_string_alone(self, monkeypatch):
        """Back-compat: MCP supplies no caller_text and must keep the old behaviour."""
        install_corpus(monkeypatch)
        result = policy.search_policy(
            "can I still return this within the window",
            retriever="keyword",
            bucket=BUCKET,
            prefix=PREFIX,
        )
        assert result["next_action"] == c.ESCALATE_DATA_GAP

    def test_a_plain_policy_question_is_unaffected_by_either_string(self, monkeypatch):
        install_corpus(monkeypatch)
        result = policy.search_policy(
            "what is the returns window",
            retriever="keyword",
            bucket=BUCKET,
            prefix=PREFIX,
            caller_text="what is the returns window",
        )
        assert result["answerable"] is True
        assert result["next_action"] == c.ANSWER_WITH_CITATION


class TestIdempotency:
    def test_the_same_action_derives_the_same_key(self):
        params = {"customer_id": "CUST-1", "order_id": "ORD-1", "reason": "damaged"}
        assert derive_key("request_return_authorization", params) == derive_key(
            "request_return_authorization", params
        )

    def test_irrelevant_fields_do_not_change_the_key(self):
        """A retry that rephrases something outside the key fields must still
        collide, or the ledger protects nothing."""
        a = {"customer_id": "CUST-1", "order_id": "ORD-1", "reason": "damaged"}
        b = {**a, "channel": "voice", "attempt": 2}
        assert derive_key("request_return_authorization", a) == derive_key(
            "request_return_authorization", b
        )

    def test_a_different_reason_is_a_different_action(self):
        a = {"customer_id": "CUST-1", "order_id": "ORD-1", "reason": "damaged"}
        b = {**a, "reason": "wrong size"}
        assert derive_key("request_return_authorization", a) != derive_key(
            "request_return_authorization", b
        )

    def test_an_unregistered_tool_raises_rather_than_defaulting(self):
        """Defaulting either way ships a write tool with the wrong protection."""
        try:
            derive_key("issue_credit", {})
        except KeyError as exc:
            assert "KEY_FIELDS" in str(exc)
        else:
            raise AssertionError("expected KeyError")

    def test_a_naturally_idempotent_tool_refuses_a_key(self):
        try:
            derive_key("update_address", {})
        except ValueError as exc:
            assert "naturally idempotent" in str(exc)
        else:
            raise AssertionError("expected ValueError")


class TestRegistry:
    def test_every_customer_data_tool_declares_the_identity_gate(self):
        from agent_tools.registry import TOOLS

        for tool in TOOLS:
            if tool["name"] in ("lookup_customer", "search_policy", "get_customer_360"):
                continue
            assert tool["requires_identity"], tool["name"]

    def test_every_write_tool_requires_identity(self):
        from agent_tools.registry import TOOLS

        assert all(t["requires_identity"] for t in TOOLS if t["writes"])

    def test_specs_expose_no_python_callables(self):
        from agent_tools.registry import specs

        assert json.dumps(specs())
