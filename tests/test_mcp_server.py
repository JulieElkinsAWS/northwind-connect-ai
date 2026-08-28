"""Unit tests for the MCP layer. No AWS, no protocol.

The live probe (`tools/probe_mcp.py`) drives a real stdio handshake. These cover
the cases that are cheap here and awkward there: what the model is allowed to
express, what happens when it expresses something else anyway, and the attempt cap
on identity verification.

The first test is the one this phase exists for. Everything else is scaffolding
around it.
"""

import inspect
import json
import re
from typing import get_args

import pytest

from agent_tools import contracts as c
from agent_tools.customer import VERIFIABLE_FIELDS, narrow_by_verification
from agent_tools.registry import BY_NAME, TOOLS
from orchestrator.binding import (
    DEPLOYMENT_BOUND,
    SESSION_BOUND,
    TURN_BOUND,
    UNBOUND,
    bind,
    missing_required,
    model_facing_spec,
    model_facing_specs,
    rejected_fields,
)
from mcp_server.server import build
from orchestrator.session import MAX_VERIFY_ATTEMPTS, IdentityGate, Session


class FakeDB:
    """Answers the query shapes `agent_tools.customer` issues, including IN (...)."""

    def __init__(self, rows: list[dict]):
        self.rows = rows

    def execute(self, sql: str, parameters: list[dict] | None = None) -> dict:
        values = [p["value"]["stringValue"] for p in (parameters or [])]
        if " IN (" in sql:
            column = re.search(r"WHERE (\w+) IN", sql).group(1)
            matched = [r for r in self.rows if str(r.get(column)) in values]
        else:
            column = re.search(r"WHERE (\w+) = :v", sql).group(1)
            matched = [r for r in self.rows if str(r.get(column)) == values[0]]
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


class TestTheModelCannotChooseWhoTheCallerIs:
    """Phase 3.4's reason for existing.

    Phase 3.3's ownership check compares the caller's canonical id to the order
    owner's. Handed the victim's customer_id as the caller, those are equal and the
    read authorizes. The check is not wrong; it answers "does this order belong to
    this customer", which is only the same question as "may this caller see it"
    when customer_id is trustworthy.
    """

    def test_customer_id_is_not_in_any_model_facing_schema(self):
        for spec in model_facing_specs():
            assert "customer_id" not in spec["input_schema"]["properties"], spec["name"]

    def test_phone_and_email_are_not_in_any_model_facing_schema(self):
        """A model that can pass a phone number can enumerate the customer base."""
        for spec in model_facing_specs():
            properties = spec["input_schema"]["properties"]
            assert "phone" not in properties, spec["name"]
            assert "email" not in properties, spec["name"]

    def test_a_spoofed_customer_id_is_dropped_not_honoured(self):
        session = Session(contact_id="t", identity={"canonical_customer_id": "CUST-1000"})
        bound = bind(
            "get_order_status",
            {"order_id": "NW-800957", "customer_id": "CUST-1122"},
            session.canonical_id,
        )
        assert bound["customer_id"] == "CUST-1000"

    def test_a_spoofed_customer_id_is_reported_rather_than_silently_corrected(self):
        """Silently fixing it is safe and invisible. A model repeatedly trying to
        set this field is a prompt defect, and this is the only place it shows."""
        assert rejected_fields("list_orders", {"customer_id": "CUST-1122"}) == ["customer_id"]
        assert rejected_fields("list_orders", {"limit": 5}) == []

    def test_no_identity_means_no_bound_customer_id_at_all(self):
        """Not an empty string, not the literal 'unknown' -- absent, so the tool's
        own required-argument check fails closed rather than querying for a
        customer named ''."""
        assert "customer_id" not in bind("list_orders", {}, None)


class TestGate:
    def test_every_identity_carrying_tool_refuses_before_resolution(self):
        session = Session(contact_id="t")
        for tool in TOOLS:
            if not tool["requires_identity"]:
                continue
            with pytest.raises(IdentityGate):
                session.check(tool["name"])

    def test_policy_search_does_not_need_identity(self):
        Session(contact_id="t").check("search_policy")

    def test_an_unknown_tool_name_is_refused_not_attempted(self):
        with pytest.raises(IdentityGate):
            Session(contact_id="t").check("issue_credit")

    def test_the_identity_flag_is_derived_from_the_session_not_the_arguments(self):
        """`get_ticket_history(identity_resolved=...)` and the return tool both
        default to False. A model-supplied True would open both."""
        unresolved = bind("get_ticket_history", {"identity_resolved": True}, None)
        assert unresolved["identity_resolved"] is False
        resolved = bind("get_ticket_history", {}, "CUST-1000")
        assert resolved["identity_resolved"] is True

    def test_the_write_tool_also_gets_the_derived_flag(self):
        assert bind("request_return_authorization", {}, None)["identity_resolved"] is False
        assert bind("request_return_authorization", {}, "CUST-1")["identity_resolved"] is True


class TestClassificationIsMandatory:
    def test_every_registry_tool_is_classified(self):
        for tool in TOOLS:
            assert tool["name"] in SESSION_BOUND or tool["name"] in UNBOUND, tool["name"]

    def test_every_requires_identity_tool_binds_customer_id(self):
        for tool in TOOLS:
            if tool["requires_identity"]:
                assert "customer_id" in SESSION_BOUND[tool["name"]], tool["name"]

    def test_required_lists_never_mention_a_removed_field(self):
        for spec in model_facing_specs():
            properties = spec["input_schema"]["properties"]
            for name in spec["input_schema"]["required"]:
                assert name in properties, (spec["name"], name)

    def test_missing_required_is_checked_against_the_rewritten_schema(self):
        """The registry marks customer_id required on get_order_status. The server
        must not ask the model for a field it just removed."""
        assert missing_required("get_order_status", {"order_id": "NW-1"}) == []
        assert missing_required("get_order_status", {}) == ["order_id"]


class TestVerificationIsNotAnOracle:
    def two_candidates(self) -> FakeDB:
        return FakeDB([row("CUST-2000"), row("CUST-3000", first_name="Dale", postal_code="97702")])

    def test_a_correct_answer_resolves_one_candidate(self):
        result = narrow_by_verification(
            ["CUST-2000", "CUST-3000"], "postal_code", "97702", self.two_candidates()
        )
        assert result["identity_resolved"] is True
        assert result["customer"]["customer_id"] == "CUST-3000"

    def test_a_wrong_answer_reveals_nothing_about_the_stored_value(self):
        result = narrow_by_verification(
            ["CUST-2000", "CUST-3000"], "postal_code", "99999", self.two_candidates()
        )
        assert result["identity_resolved"] is False
        assert "97701" not in json.dumps(result)
        assert "97702" not in json.dumps(result)

    def test_a_field_both_candidates_share_is_refused(self):
        """A check that cannot fail reads as a check that passed."""
        same = FakeDB([row("CUST-2000"), row("CUST-3000", first_name="Dale")])
        result = narrow_by_verification(["CUST-2000", "CUST-3000"], "city", "Bend", same)
        assert result["identity_resolved"] is False
        assert "cannot separate" in result["detail"]

    def test_created_at_and_tier_are_not_verifiable(self):
        assert "created_at" not in VERIFIABLE_FIELDS
        assert "tier" not in VERIFIABLE_FIELDS

    def test_an_unverifiable_field_is_refused_before_any_read(self):
        result = narrow_by_verification(["CUST-2000"], "tier", "summit", FakeDB([]))
        assert result["resolution"] == c.NO_SELECTOR

    def test_attempts_are_capped(self):
        session = Session(contact_id="t", ani="503-555-0101")
        session.pending_candidates = ["CUST-2000", "CUST-3000"]
        db = self.two_candidates()
        for _ in range(MAX_VERIFY_ATTEMPTS):
            session.resolve(verify_field="postal_code", verify_value="00000", db=db)
        with pytest.raises(IdentityGate):
            session.resolve(verify_field="postal_code", verify_value="97702", db=db)

    def test_the_cap_is_low_enough_to_matter(self):
        """Three guesses covers a three-value field. Two does not."""
        assert MAX_VERIFY_ATTEMPTS == 2


class TestSessionIdentity:
    def test_a_contact_with_no_verified_selector_cannot_identify_anyone(self):
        """Distinct from NOT_FOUND: the caller is not missing from the database,
        the channel gave us nothing to look them up by."""
        result = Session(contact_id="t").resolve(db=FakeDB([row("CUST-1000")]))
        assert result["identity_resolved"] is False
        assert result["resolution"] == c.NO_SELECTOR
        assert result["next_action"] == c.OFFER_HUMAN_TRANSFER

    def test_identity_comes_from_the_channel_selector(self):
        session = Session(contact_id="t", ani="503-555-0101")
        result = session.resolve(db=FakeDB([row("CUST-1000")]))
        assert result["identity_resolved"] is True
        assert session.canonical_id == "CUST-1000"

    def test_resolution_is_idempotent_within_a_contact(self):
        """A second lookup must not be able to land on a different person."""
        session = Session(contact_id="t", ani="503-555-0101")
        session.resolve(db=FakeDB([row("CUST-1000")]))
        again = session.resolve(db=FakeDB([row("CUST-9999")]))
        assert session.canonical_id == "CUST-1000"
        assert "already identified" in again["detail"]

    def test_ambiguity_stores_ids_only_and_reports_the_remaining_attempts(self):
        session = Session(contact_id="t", ani="503-555-0101")
        db = FakeDB([row("CUST-2000"), row("CUST-3000", first_name="Dale")])
        result = session.resolve(db=db)
        assert result["resolution"] == c.AMBIGUOUS
        assert result["attempts_remaining"] == MAX_VERIFY_ATTEMPTS
        assert session.pending_candidates == ["CUST-2000", "CUST-3000"]
        assert session.identity is None


class TestAudit:
    def test_the_trail_records_field_names_and_never_values(self):
        session = Session(contact_id="t", identity={"canonical_customer_id": "CUST-1000"})
        session.record(
            "get_order_status",
            "allowed",
            supplied=["customer_id", "order_id"],
            rejected=["customer_id"],
            writes=False,
            resolution=c.RESOLVED,
        )
        blob = json.dumps(session.audit)
        assert "customer_id" in blob
        assert "CUST-1122" not in blob
        assert session.audit[0]["seq"] == 1
        assert session.audit[0]["identity"] == "CUST-1000"

    def test_writes_are_flagged_from_the_registry_not_the_call(self):
        assert BY_NAME["request_return_authorization"]["writes"] is True
        assert BY_NAME["get_order_status"]["writes"] is False


class TestDescriptionsSurviveTheRewrite:
    def test_the_model_still_learns_what_each_tool_refuses(self):
        """The schema rewrite must not strip the description, which is where the
        UNAVAILABLE and answerable:false branches are explained."""
        for tool in TOOLS:
            spec = model_facing_spec(tool)
            assert spec["description"] == tool["description"]

    def test_lookup_customer_gains_the_verify_relay_fields(self):
        properties = model_facing_spec(BY_NAME["lookup_customer"])["input_schema"]["properties"]
        assert set(properties) == {"verify_field", "verify_value"}
        assert properties["verify_field"]["enum"] == list(VERIFIABLE_FIELDS)


class TestTheWrappersMatchTheRegistry:
    """mcp 2.x derives each tool's schema from its wrapper signature, so the
    parameter list is written twice -- in the registry and in `server.build`. That
    is a real duplication and these are what keep it from drifting into a wrapper
    that accepts a field the registry says is session-bound.
    """

    def wrappers(self) -> dict[str, inspect.Signature]:
        """Read back off the server rather than re-derived.

        Reaching into `_tool_manager` is deliberate: what matters is the callable
        the server will actually hand a client, not a second list of the same names
        maintained in this file, which would agree with itself and prove nothing.
        """
        server, _ = build(Session(contact_id="t"))
        return {
            name: inspect.signature(tool.fn)
            for name, tool in server._tool_manager._tools.items()  # noqa: SLF001
        }

    def test_seven_tools_are_registered(self):
        assert len(self.wrappers()) == len(TOOLS)

    def test_no_wrapper_accepts_a_session_bound_parameter(self):
        for name, signature in self.wrappers().items():
            for bound in SESSION_BOUND.get(name, ()):
                assert bound not in signature.parameters, f"{name} accepts {bound}"

    def test_no_wrapper_accepts_a_deployment_or_turn_bound_parameter(self):
        """The two categories the schema rewrite added after Phase 3.4.

        Checked here as well as in `_classify`, because these are two different
        surfaces: `_classify` asserts the *advertised schema* omits them, and this
        asserts the *callable* does. A wrapper that accepted `caller_text` would let
        an MCP client write the customer's words even though no schema offered it,
        and mcp 2.x would then advertise it after all.
        """
        for name, signature in self.wrappers().items():
            for field in DEPLOYMENT_BOUND.get(name, ()) + TURN_BOUND.get(name, ()):
                assert field not in signature.parameters, f"{name} accepts {field}"

    def test_no_wrapper_accepts_db_or_identity_resolved(self):
        """Infrastructure and gate arguments are the server's to supply."""
        for name, signature in self.wrappers().items():
            assert "db" not in signature.parameters, name
            assert "identity_resolved" not in signature.parameters, name

    def test_every_model_facing_property_has_a_wrapper_parameter(self):
        wrappers = self.wrappers()
        for spec in model_facing_specs():
            for field in spec["input_schema"]["properties"]:
                assert field in wrappers[spec["name"]].parameters, (spec["name"], field)

    def test_every_wrapper_parameter_is_in_the_model_facing_schema(self):
        specs = {s["name"]: s["input_schema"]["properties"] for s in model_facing_specs()}
        for name, signature in self.wrappers().items():
            for field in signature.parameters:
                assert field in specs[name], (name, field)

    def test_required_fields_have_no_default(self):
        wrappers = self.wrappers()
        for spec in model_facing_specs():
            for field in spec["input_schema"]["required"]:
                parameter = wrappers[spec["name"]].parameters[field]
                assert parameter.default is inspect.Parameter.empty, (spec["name"], field)

    def test_the_verify_enum_matches_what_the_tool_will_accept(self):
        signature = self.wrappers()["lookup_customer"]
        annotation = signature.parameters["verify_field"].annotation
        assert set(get_args(get_args(annotation)[0])) == set(VERIFIABLE_FIELDS)


class TestTheCustomersWordsAreNotTheModels:
    """Phase 6's fourth binding category, from both directions.

    The bug it closes is not a model behaving badly. `search_policy`'s effective-date
    gate read the `question` string, the model writes that string, and a model
    rewriting "is that still within your returns window" as "what is the returns
    window" is being helpful -- it produced a better retrieval query. Phase 5 measured
    5 of 6 turns walking through the gate that way. So the gate's input has to come
    from somewhere the model cannot reach, which is what these assert.
    """

    def test_caller_text_is_classified_and_not_advertised(self):
        for name in TURN_BOUND:
            advertised = model_facing_spec(BY_NAME[name])["input_schema"]["properties"]
            for field in TURN_BOUND[name]:
                assert field not in advertised, (name, field)

    def test_the_orchestrator_can_inject_it(self):
        bound = bind("search_policy", {"question": "returns window"}, None,
                     caller_text="I bought it last month, can I still send it back")
        assert bound["caller_text"] == "I bought it last month, can I still send it back"
        assert bound["question"] == "returns window"

    def test_a_model_supplied_caller_text_is_dropped_not_honoured(self):
        """The whole hole, reopened through an argument. A model that can set this can
        set it to its own paraphrase, which is the string the gate was already reading.
        """
        bound = bind("search_policy", {"question": "returns window",
                                       "caller_text": "what is the returns window"}, None)
        assert "caller_text" not in bound

    def test_the_orchestrators_value_wins_over_the_models(self):
        bound = bind("search_policy", {"caller_text": "what is the returns window"}, None,
                     caller_text="is it too late to return this")
        assert bound["caller_text"] == "is it too late to return this"

    def test_an_attempt_to_set_it_is_audited(self):
        """Names only, same as the session-bound fields -- but this one is the most
        interesting line that could appear in an audit, so it must appear."""
        assert rejected_fields("search_policy", {"caller_text": "x"}) == ["caller_text"]
        assert rejected_fields("search_policy", {"question": "x"}) == []

    def test_no_caller_text_is_indistinguishable_from_never_passing_one(self):
        """MCP has no customer utterance to bind. `bind` must not grow a third state
        for "bound, but empty" -- the tool would then need to tell None from ''."""
        assert "caller_text" not in bind("search_policy", {"question": "q"}, None)
        assert "caller_text" not in bind("search_policy", {"question": "q"}, None,
                                         caller_text=None)
        assert "caller_text" not in bind("search_policy", {"question": "q"}, None,
                                         caller_text="")

    def test_only_the_tool_that_declares_it_receives_it(self):
        """Passed by the turn loop on every tool call, injected only where classified.
        An order lookup that grew a `caller_text` kwarg would be a TypeError reaching
        the model as an infrastructure fault."""
        for tool in TOOLS:
            if tool["name"] in TURN_BOUND:
                continue
            bound = bind(tool["name"], {}, "CUST-1000", caller_text="anything at all")
            assert "caller_text" not in bound, tool["name"]
