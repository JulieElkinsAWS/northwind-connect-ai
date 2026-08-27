"""The two translations the Connect handler performs. No AWS, no model.

Both are boundary code, which is exactly where this project has found its bugs: the
schema/description split in Phase 3.4, the `northwind:` namespace that Connect would
have rejected, the retry that duplicates a turn. Nothing here calls Bedrock or
DynamoDB -- `tools/probe_connect.py` drives the real thing. These cover the shapes.
"""

import json

import pytest

from agent_tools import contracts as c
from connect import config
from lambdas.agent_turn.handler import (
    ESCALATION_NONE,
    ESCALATION_OFFERED,
    ESCALATION_REQUIRED,
    MAX_RESPONSE_BYTES,
    NO_REPLY,
    FlowConfigurationError,
    _asserted,
    _flatten,
    _selectors,
    handler,
)


def event(*, attributes=None, parameters=None, **contact) -> dict:
    data = {"ContactId": "c-1", "Channel": "CHAT", "InitiationMethod": "API"}
    data.update(contact)
    data["Attributes"] = attributes or {}
    return {
        "Name": "ContactFlowEvent",
        "Details": {"ContactData": data, "Parameters": parameters or {}},
    }


def result(**overrides) -> dict:
    base = {
        "say": "The returns window is 30 days.",
        "next_action": c.ANSWER_WITH_CITATION,
        "stop_reason": "end_turn",
        "tools_called": [{"name": "search_policy", "next_action": c.ANSWER_WITH_CITATION}],
        "usage": {"inputTokens": 900, "outputTokens": 40},
    }
    return {**base, "transcript": [], **overrides}


def flat(res, **kwargs):
    defaults = {"revision": 1, "identified": False, "identity_lost": None}
    return _flatten(res, **{**defaults, **kwargs})


# -- inbound: what Connect asserts vs what somebody claimed ----------------------


def test_asserted_fields_exclude_contact_attributes():
    """The filter is the point.

    An attribute named `ContactId` inside `Attributes` must not become an asserted
    field. It is the same map `StartChatContact` populates, so a client could set it.
    """
    ev = event(attributes={"ContactId": "spoofed", "InitiationMethod": "spoofed"})
    assert _asserted(ev) == {"ContactId": "c-1", "Channel": "CHAT", "InitiationMethod": "API"}


def test_asserted_fields_are_all_in_the_declared_list():
    ev = event(Queue="q", CustomerEndpoint={"Address": "+15550100"})
    assert set(_asserted(ev)) <= set(config.CONNECT_ASSERTS)


def test_selectors_come_only_from_namespaced_attributes():
    ev = event(
        attributes={
            config.VERIFIED_PHONE: "+17383549311",
            config.VERIFIED_BY: "session_token",
            # Unnamespaced look-alikes. A Set-contact-attributes block or a client
            # could write these, and nothing must read them.
            "phone": "+15550001",
            "verified_phone": "+15550002",
        }
    )
    assert _selectors(ev) == ("+17383549311", None, "session_token")


def test_no_attributes_means_no_selector():
    """The anonymous contact, which must be an absence and not an empty string.

    `Session` tests `self.ani or self.channel_email` for truthiness, so an empty
    string would happen to work. Returning None means it works on purpose.
    """
    assert _selectors(event()) == (None, None, None)


# -- outbound: the flat string map ----------------------------------------------


def test_every_value_is_a_string():
    """STRING_MAP response validation means literally that.

    The failure this prevents is a `True` reaching a flow that compares against
    "true" and silently never matching.
    """
    out = flat(result(), identified=True)
    assert all(isinstance(v, str) for v in out.values())
    assert out["identified"] == "true"


def test_the_response_is_flat():
    out = flat(result())
    assert not [v for v in out.values() if isinstance(v, (dict, list))]


@pytest.mark.parametrize(
    "next_action,expected",
    [
        (c.ANSWER_WITH_CITATION, ESCALATION_NONE),
        (c.PROCEED, ESCALATION_NONE),
        # The model asks one verifying question and the conversation continues. This
        # is the case a `transfer: true` boolean would have got wrong.
        (c.ASK_TO_DISAMBIGUATE, ESCALATION_NONE),
        (c.ESCALATE_DATA_GAP, ESCALATION_OFFERED),
        (c.OFFER_HUMAN_TRANSFER, ESCALATION_REQUIRED),
        (c.ASK_FOR_SELECTOR, ESCALATION_REQUIRED),
    ],
)
def test_escalation_is_derived_from_the_contract(next_action, expected):
    assert flat(result(next_action=next_action))["escalation"] == expected


def test_the_tool_round_limit_overrides_the_last_next_action():
    """`run_turn` returns OFFER_HUMAN_TRANSFER here, and it must hold even if not.

    The cap means there is no answer. Nothing a tool said earlier in the turn should
    be able to downgrade that to a conversation the flow keeps having.
    """
    out = flat(result(say=None, next_action=c.PROCEED, stop_reason="tool_round_limit"))
    assert out["escalation"] == ESCALATION_REQUIRED
    assert out["say"] == NO_REPLY


def test_a_lost_identity_escalates_and_is_reported():
    out = flat(result(), identity_lost=c.UNRESOLVABLE_REFERENCE)
    assert out["escalation"] == ESCALATION_REQUIRED
    assert out["identity_lost"] == c.UNRESOLVABLE_REFERENCE


def test_a_healthy_turn_reports_no_lost_identity_at_all():
    """Absent rather than empty, so a flow cannot branch on a field that means nothing."""
    assert "identity_lost" not in flat(result())


def test_tools_called_carries_names_only():
    """The audit trail's rule, applied to anything a flow can be configured to log."""
    res = result(
        tools_called=[
            {"name": "lookup_customer", "resolution": c.RESOLVED},
            {"name": "list_orders", "resolution": None},
        ]
    )
    assert flat(res)["tools_called"] == "lookup_customer,list_orders"


def test_an_oversized_reply_is_truncated_and_says_so():
    out = flat(result(say="x" * (MAX_RESPONSE_BYTES + 5_000)))
    assert out["truncated"] == "true"
    assert len(json.dumps(out).encode()) <= MAX_RESPONSE_BYTES


def test_an_ordinary_reply_is_nowhere_near_the_limit():
    """MAX_TOKENS is 1024, so truncation should be unreachable in practice."""
    out = flat(result())
    assert "truncated" not in out
    assert len(json.dumps(out).encode()) < 2_000


# -- the flow has to be configured correctly ------------------------------------


def test_a_missing_user_text_fails_the_invocation():
    """So the flow takes its Error branch instead of billing for an empty turn."""
    with pytest.raises(FlowConfigurationError, match="user_text"):
        handler(event(parameters={}), None)


def test_a_blank_user_text_fails_the_invocation():
    with pytest.raises(FlowConfigurationError, match="user_text"):
        handler(event(parameters={"user_text": "   "}), None)


def test_a_missing_contact_id_fails_the_invocation():
    ev = event(parameters={"user_text": "hello"})
    del ev["Details"]["ContactData"]["ContactId"]
    with pytest.raises(FlowConfigurationError, match="ContactId"):
        handler(ev, None)
