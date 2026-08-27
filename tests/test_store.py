"""Unit tests for contact-state persistence. No AWS.

Only the pure parts are covered here -- transcript trimming, and the import-time
guard `orchestrator/binding.py` grew in Phase 4b. The DynamoDB round trip is
exercised against a real table by `tools/probe_connect.py`, because the interesting
failures there (a conditional write losing a race, a stored canonical id that no
longer resolves) are about two systems agreeing and a mock would only assert that
the mock agrees with itself.

The trimming tests are the load-bearing ones. A transcript cut between a `toolUse`
and its `toolResult` is rejected by the Converse API, and the bug only appears once
a conversation is long enough to need trimming -- which is to say, in production and
not in a smoke test.
"""

import re

import pytest

from agent_tools.registry import BY_NAME
from connect.config import CHAT_DURATION_MINUTES
from orchestrator.binding import check_description
from orchestrator.session import Session
from orchestrator.store import (
    MAX_TURNS,
    TTL_SECONDS,
    ContactState,
    _turn_starts,
    digest,
    trim,
)


def customer(text: str) -> dict:
    return {"role": "user", "content": [{"text": text}]}


def assistant_tool_use(name: str, use_id: str) -> dict:
    return {
        "role": "assistant",
        "content": [{"toolUse": {"toolUseId": use_id, "name": name, "input": {}}}],
    }


def tool_result(use_id: str, payload: dict) -> dict:
    return {
        "role": "user",
        "content": [{"toolResult": {"toolUseId": use_id, "content": [{"json": payload}]}}],
    }


def assistant_text(text: str) -> dict:
    return {"role": "assistant", "content": [{"text": text}]}


def conversation(turns: int, *, padding: str = "") -> list[dict]:
    """`turns` complete turns, each one customer -> toolUse -> toolResult -> answer."""
    messages: list[dict] = []
    for i in range(turns):
        messages += [
            customer(f"question {i}"),
            assistant_tool_use("search_policy", f"tu-{i}"),
            tool_result(f"tu-{i}", {"answerable": True, "padding": padding}),
            assistant_text(f"answer {i}"),
        ]
    return messages


def test_tool_results_are_not_turn_starts():
    """The distinction the whole trim depends on.

    Converse sends tool results back as a `user` message, so `role == "user"` is not
    a turn boundary. Four messages, two of them user-role, one turn.
    """
    messages = conversation(1)
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert _turn_starts(messages) == [0]


def test_trim_keeps_the_last_max_turns():
    messages = conversation(MAX_TURNS + 5)
    kept = trim(messages)
    assert len(_turn_starts(kept)) == MAX_TURNS
    assert kept[0] == customer(f"question {5}")


def test_trim_starts_on_a_customer_message():
    """Every accepted window has to open with a customer turn.

    If it opened on a `toolResult`, the API sees a result for a `toolUse` that is no
    longer in the conversation.
    """
    messages = conversation(40, padding="x" * 4_000)
    kept = trim(messages)
    assert kept is not messages
    assert kept[0]["role"] == "user"
    assert "text" in kept[0]["content"][0]


def test_trim_never_orphans_a_tool_result():
    """Every toolResult in the kept window has its toolUse in the same window."""
    messages = conversation(40, padding="y" * 4_000)
    kept = trim(messages)
    uses = {
        b["toolUse"]["toolUseId"]
        for m in kept
        for b in m["content"]
        if "toolUse" in b
    }
    results = {
        b["toolResult"]["toolUseId"]
        for m in kept
        for b in m["content"]
        if "toolResult" in b
    }
    assert results <= uses


def test_trim_respects_the_byte_budget():
    # Each turn is ~8 KB of padding, so MAX_TURNS of them is well over a 20 KB cap
    # and the byte budget has to bite before the turn count does.
    messages = conversation(MAX_TURNS, padding="z" * 8_000)
    kept = trim(messages, max_bytes=20_000)
    assert len(_turn_starts(kept)) < MAX_TURNS


def test_trim_leaves_a_boundaryless_transcript_alone():
    """Nothing can be dropped safely, so nothing is."""
    messages = [assistant_text("unsolicited"), assistant_tool_use("search_policy", "tu-0")]
    assert trim(messages, max_bytes=1) == messages


def test_trim_keeps_the_final_turn_even_when_it_is_over_budget():
    messages = conversation(3, padding="w" * 1_000)
    kept = trim(messages, max_bytes=1)
    assert len(_turn_starts(kept)) == 1
    assert kept[0] == customer("question 2")


# -- the replay window ----------------------------------------------------------


def state(**kwargs) -> ContactState:
    return ContactState(session=Session(contact_id="c-1", channel="CHAT"), **kwargs)


def answered(text: str, *, at: int) -> ContactState:
    return state(
        revision=3,
        last_turn_digest=digest(text),
        last_turn_at=at,
        last_response={"say": "30 days.", "escalation": "none"},
    )


def test_a_retry_within_the_window_replays_the_stored_answer():
    """Connect retries a failed or timed-out invocation up to three times.

    The turn already ran and already saved; the retry must not run it again. The
    symptom without this is not an error -- it is a transcript where the customer
    appears to have said one thing twice, with two answers and two bills.
    1000 is an arbitrary fixed clock. `now` is injected so the test needs no real
    time and no monkeypatching.
    """
    st = answered("how long do I have to return this", at=1000)
    assert st.replayable("how long do I have to return this", now=1005) == {
        "say": "30 days.",
        "escalation": "none",
    }


def test_the_same_question_after_the_window_is_a_new_turn():
    st = answered("how long do I have to return this", at=1000)
    assert st.replayable("how long do I have to return this", now=1000 + 31) is None


def test_a_different_question_is_never_a_replay():
    st = answered("how long do I have to return this", at=1000)
    assert st.replayable("where is my order", now=1001) is None


def test_a_first_turn_has_nothing_to_replay():
    assert state().replayable("hello", now=1000) is None


def test_the_digest_is_the_words_and_nothing_else():
    """No timestamp, no revision, no caller-supplied token.

    `agent_tools/idempotency.py` lists the three ways this goes wrong and they apply
    unchanged: anything varying in the material means a retry re-rolls the key and
    executes twice, which is the failure the replay exists to prevent.
    """
    assert digest("where is my order") == digest("where is my order")
    assert digest("where is my order") != digest("where is my order ")


# -- the cross-layer invariant --------------------------------------------------


def test_state_outlives_the_contact_it_serves():
    """The one place allowed to know about both layers.

    `orchestrator/store.py` deliberately does not import `connect/config.py` -- it is
    transport-neutral, and Phase 5's eval should not have to load a contact centre
    config to learn how long a row lives. So the coupling between the chat duration
    and the state TTL is enforced here instead of commented there. Raise the chat
    duration without raising the TTL and a long contact loses its identity mid-way:
    the gate re-closes, the customer is asked to verify again, and it looks like a
    model regression.
    """
    assert TTL_SECONDS > CHAT_DURATION_MINUTES * 60


def test_the_namespace_is_a_legal_contact_attribute_key():
    """StartChatContact: keys "can include only alphanumeric, dash, and underscore".

    The prefix started as `northwind:` -- the obvious namespace separator, and the one
    Connect reserves for its own SegmentAttributes (`connect:Subtype`). It would have
    failed at the API on the first real chat.
    """
    from connect.config import VERIFIED_BY, VERIFIED_EMAIL, VERIFIED_PHONE

    for key in (VERIFIED_PHONE, VERIFIED_EMAIL, VERIFIED_BY):
        assert re.fullmatch(r"[A-Za-z0-9_-]+", key), key


# -- the guard from the live-model defect ---------------------------------------


@pytest.mark.parametrize(
    "description",
    [
        # The exact wording that shipped and broke.
        "Resolve a caller to one customer record from a phone number, email or customer id.",
        # Prose denial. Reads as a fix and is not: the experiment that produced this
        # guard showed the model asks for the field anyway, so the phrase is banned
        # even inside a sentence forbidding it.
        "Identify the caller. Never ask them for a phone number.",
    ],
)
def test_a_description_naming_a_session_bound_field_is_rejected(description):
    """The Phase 4b defect, as a test.

    `lookup_customer`'s schema was correctly reduced to verify_field/verify_value
    while its description still said "from a phone number, email or customer id". A
    live model read the prose, believed it, and asked the customer for a phone number
    it had no parameter to carry -- a loop that cannot terminate, produced entirely
    by a schema and a sentence disagreeing.
    """
    with pytest.raises(RuntimeError, match="description still mentions"):
        check_description("lookup_customer", description)


def test_the_shipped_descriptions_pass_the_guard():
    """Belt and braces: `_classify` runs at import, so this only fails if that stops.

    Worth the four lines. The guard's whole value is that it runs, and an import-time
    check is exactly the kind of thing a later refactor moves behind a condition.
    """
    for name, tool in BY_NAME.items():
        check_description(name, tool["description"])
