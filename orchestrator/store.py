"""Contact state that outlives one Lambda invocation.

Phase 3.4 held the session in memory for the life of a stdio connection, which was
free and also a coincidence: the process stayed up because a pipe stayed open.
Amazon Connect has no such pipe. Each turn of a chat is a separate `Invoke` against
a container the platform may or may not reuse, so identity resolved on turn one is
gone by turn two unless something writes it down.

Four decisions here, and the first is the security one:

**The verified selector is never restored from this table.** `ani` and
`channel_email` come from the contact attributes on the *current* event, every turn,
and are passed into `load` by the caller. They are deliberately not columns. Persist
them and this table becomes a second source of truth for the evidence, and a session
rehydrated from DynamoDB can assert a phone number the live contact no longer
carries -- which is the spoof of Phase 4b's threat model, arriving from our own
storage instead of from a client. The store holds only what was *derived* from the
selector, and `load` refuses to rehydrate even that if the live contact has stopped
carrying one (`SELECTOR_WITHDRAWN`). Precisely: identity is established once per
contact and not re-resolved every turn -- the contact is the authentication unit, and
`contact_id` is a field Connect asserts -- but a stored canonical id is never on its own
enough to re-open a session as somebody.

**Identity is a canonical id here and a record in Aurora.** `load` re-reads the
customer through `lookup_customer(customer_id=...)` rather than caching the row. Two
reasons, one about data and one about scope. The data one: `resolve_or_none`'s
docstring already argues it -- "a flag is a snapshot, and the moment the OMS
reconciles one of these the flag is a stale judgement about identity that the tool is
still trusting". A cached customer row is that flag with more fields. The scope one:
a session store that caches the row has copied customer PII into a second system with
its own retention, its own access policy and its own backups, to save one Data API
call per turn. That is the trade, stated plainly: one read against a cluster that is
already warm, versus a second copy of the customer base. It is the same reasoning
`Session.pending_candidates` gives for holding ids and not rows.

**A failed rehydration loads unidentified.** If the canonical id no longer resolves,
the session comes back with `identity=None` and every identity-carrying tool refuses.
The alternative -- trusting the stored id because it was good last turn -- is a gate
that holds for exactly as long as nobody changes the database underneath it.

**A turn is replayable.** Connect gives a synchronous flow Lambda 8 seconds and retries
a failure or timeout up to three times, so the same customer message can arrive four
times for one thing the customer said. That is F-18's mechanism with different nouns,
and it gets F-18's control: `ContactState.replayable`. Without it the visible symptom
is not an error, it is a transcript in which the customer said one thing and appears to
have said it twice.
"""

import hashlib
import json
import os
import time
from dataclasses import dataclass, field

from botocore.exceptions import ClientError

from agent_tools import contracts as c
from agent_tools.customer import lookup_customer
from load import aws
from load.dataapi import DataAPI
from orchestrator.session import Session

# Long enough to outlive a contact, and no longer. `connect/config.py` sets the chat
# duration to Connect's 60-minute floor rather than accepting its 25-hour default, so
# 75 minutes covers a contact that runs to the wire plus a margin for a slow final
# turn. Deliberately not a round 7 or 30 days: the transcript is the customer's own
# words, so its retention is a privacy decision, and the number should be justifiable
# by the length of a contact rather than by looking tidy.
#
# This module does not import `connect/config.py` to derive it -- `orchestrator/`
# stays transport-neutral, and Phase 5's eval has no business loading a contact centre
# config to find out how long a row lives. The coupling is real and is enforced where
# a cross-layer invariant belongs: `tests/test_store.py` fails if the chat can outlast
# the state that serves it.
TTL_SECONDS = 75 * 60

# Item limit is 400 KB and the transcript is the only thing here that grows without
# bound. 120 KB leaves room for the audit trail and for one large tool result in the
# final turn, which is where the growth actually comes from.
MAX_TRANSCRIPT_BYTES = 120_000

# A chat, not a case file. Twelve customer messages of context is more than any
# Northwind intent needs, and every message carried forward is paid for on every
# subsequent turn -- the transcript is resent to the model in full each time.
MAX_TURNS = 12

# Long enough for Connect to exhaust its three retries of an 8-second synchronous
# invocation, short enough that a customer retyping a question a minute later gets a
# fresh answer. See `ContactState.replayable`.
RETRY_WINDOW_SECONDS = 30


# Not in `agent_tools/contracts.py`, deliberately. The contract's `resolution` values
# describe what a *tool* found; this describes a disagreement between two turns of one
# contact, which no tool can observe. Adding it there would put a storage concern in the
# vocabulary the prompt is written against.
SELECTOR_WITHDRAWN = "SELECTOR_WITHDRAWN"


class ConcurrentTurn(RuntimeError):
    """Another invocation wrote this contact's state first.

    Raised rather than resolved. Two turns interleaving on one contact means the
    later one built its answer on a transcript that no longer exists, and merging
    two divergent transcripts would produce a conversation neither party had.
    """


def _table():
    return aws.resource("dynamodb").Table(os.environ["NORTHWIND_CONTACT_SESSIONS_TABLE"])


def _dumps(value) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def digest(user_text: str) -> str:
    """What makes two invocations the same turn.

    The customer's words and nothing else -- no timestamp, no revision, no caller-
    supplied token. `agent_tools/idempotency.py` lists the three ways this goes wrong
    and they all apply here unchanged: a timestamp or a nonce in the material means a
    retry re-rolls the key and executes twice, which is the failure the replay exists
    to prevent.
    """
    return hashlib.sha256(user_text.encode()).hexdigest()[:32]


# -- transcript trimming --------------------------------------------------------


def _turn_starts(messages: list[dict]) -> list[int]:
    """Indices where a customer message begins a turn.

    Not every `role: "user"` message is one. Converse carries tool results back as
    a user message too, so the list is filtered on the presence of a `text` block.
    Getting this wrong is not a cosmetic bug: a transcript cut between a `toolUse`
    and its `toolResult` is rejected by the API, so the trim would only fail once
    the conversation was long enough to trigger it.
    """
    return [
        i
        for i, m in enumerate(messages)
        if m.get("role") == "user" and any("text" in b for b in m.get("content") or [])
    ]


def trim(
    messages: list[dict],
    *,
    max_turns: int = MAX_TURNS,
    max_bytes: int = MAX_TRANSCRIPT_BYTES,
) -> list[dict]:
    """The longest suffix of `messages` that starts on a turn boundary and fits.

    Drops whole turns from the front, oldest first. Never cuts inside one, for the
    reason `_turn_starts` gives.
    """
    starts = _turn_starts(messages)
    if not starts:
        # No boundary to cut at, so nothing can be dropped safely. Returned whole:
        # a transcript with no customer message in it is either empty or malformed,
        # and truncating a malformed one hides which.
        return messages

    for start in starts[-max_turns:]:
        window = messages[start:]
        if len(_dumps(window)) <= max_bytes:
            return window

    # The final turn alone is over budget, which means a tool returned something
    # enormous. Kept anyway -- the alternative is an unsendable transcript -- and
    # the caller of `save` will see the ValidationException that follows, which is
    # the honest signal that a tool result needs bounding at its source.
    return messages[starts[-1] :]


# -- state ----------------------------------------------------------------------


@dataclass
class ContactState:
    """A session, its transcript, and the revision they were read at."""

    session: Session
    transcript: list[dict] = field(default_factory=list)
    revision: int = 0
    restored: bool = False
    # Set when a stored canonical id no longer resolves in Aurora. Surfaced rather
    # than swallowed: the contact continues unidentified, and this says why.
    identity_lost: str | None = None
    # The previous turn's input digest, when it was answered, and what was said. Not
    # history -- the replay window. See `replayable`.
    last_turn_digest: str | None = None
    last_turn_at: int = 0
    last_response: dict | None = None

    def replayable(self, user_text: str, *, now: int | None = None) -> dict | None:
        """The stored answer, if this call is a retry of the turn that produced it.

        F-18's mechanism, one layer out. The tool layer's version: "a model that does
        not see a tool result -- timeout, dropped turn, a retry inside the SDK --
        re-issues the call." The flow's version is the same sentence with different
        nouns. A synchronous Lambda in a Connect flow gets **8 seconds**, and Connect
        retries a failing or timed-out invocation **up to three times**. A tool-using
        turn that includes a cold Aurora resume can lose that race, and the retry then
        re-runs a turn that already completed and already saved -- so the customer's
        message appears twice in the transcript, with two model answers, and the
        second one was paid for.

        Bounded by time rather than by a nonce because the Connect event carries no
        per-invocation id: `$.LambdaInvocation.InvocationId` exists in the flow, not in
        the payload. So the discriminator has to be "the same words, moments ago".
        `RETRY_WINDOW_SECONDS` covers three retries of an 8-second timeout and little
        else. A customer who genuinely retypes the same sentence inside the window
        gets the same answer, which is the correct answer to the same question.
        """
        if not (self.last_turn_digest and self.last_response):
            return None
        if (now or int(time.time())) - self.last_turn_at > RETRY_WINDOW_SECONDS:
            return None
        if digest(user_text) != self.last_turn_digest:
            return None
        return self.last_response


def load(
    contact_id: str,
    *,
    channel: str,
    ani: str | None = None,
    channel_email: str | None = None,
    db: DataAPI | None = None,
) -> ContactState:
    """Rebuild the contact's state, with the selector supplied by the caller.

    `ani` and `channel_email` are arguments and not stored fields on purpose; see
    the module docstring. A first turn -- no item in the table -- returns a fresh
    session rather than an error, so the flow has nothing to branch on and cannot
    get the branch wrong.
    """
    session = Session(
        contact_id=contact_id, channel=channel, ani=ani, channel_email=channel_email
    )
    item = _table().get_item(Key={"contact_id": contact_id}).get("Item")
    if not item:
        return ContactState(session=session)

    state = ContactState(
        session=session,
        transcript=json.loads(item.get("transcript") or "[]"),
        revision=int(item.get("revision", 0)),
        restored=True,
        last_turn_digest=item.get("last_turn_digest"),
        last_turn_at=int(item.get("last_turn_at", 0)),
        last_response=json.loads(item["last_response"]) if item.get("last_response") else None,
    )
    session.pending_candidates = list(item.get("pending_candidates") or [])
    session.verify_attempts = int(item.get("verify_attempts", 0))
    session.audit = json.loads(item.get("audit") or "[]")

    canonical_id = item.get("canonical_customer_id")
    if canonical_id and not (ani or channel_email):
        # Stored identity, but the live contact carries nothing to identify anyone by.
        #
        # `Session.resolve` cannot resolve without a selector -- it returns NO_SELECTOR
        # before touching the database -- so identity implies a selector was present
        # when it was established. A selector that has since vanished from the contact
        # means something changed underneath us, and this is the one check that keeps
        # the module docstring's claim true: the stored canonical id is not, by itself,
        # sufficient to re-open a session as somebody.
        state.identity_lost = SELECTOR_WITHDRAWN
    elif canonical_id:
        result = lookup_customer(customer_id=canonical_id, db=db or DataAPI())
        if result["identity_resolved"]:
            # Re-adjudicated, not pinned. If a merge landed mid-contact, the lookup
            # follows the canonical pointer to the survivor -- the same human by the
            # merge's own claim -- rather than serving a record the database has
            # since superseded.
            session.identity = result["customer"]
        else:
            state.identity_lost = result["resolution"]
    return state


def save(
    state: ContactState,
    transcript: list[dict],
    *,
    user_text: str,
    response: dict,
) -> int:
    """Write the state back and return the new revision.

    Conditional on the revision read by `load`. Connect runs a contact's flow
    serially, so the race this guards is not the expected path -- it is a retried
    invocation, a duplicate delivery, or a second flow branch reaching the same
    Lambda, all of which are ordinary and none of which should be able to append a
    turn to a transcript that has already moved on.

    `user_text` and `response` are stored together as the replay record: the digest of
    what was asked and the exact map that was returned for it. Not a summary and not a
    regenerated answer -- a retry has to get the same bytes, or the replay is just a
    second opinion with extra steps.
    """
    session = state.session
    now = int(time.time())
    item = {
        "contact_id": session.contact_id,
        "channel": session.channel,
        "revision": state.revision + 1,
        "pending_candidates": list(session.pending_candidates),
        "verify_attempts": session.verify_attempts,
        "last_turn_digest": digest(user_text),
        "last_turn_at": now,
        "last_response": _dumps(response),
        # JSON strings rather than DynamoDB maps. The round trip through the
        # resource interface turns every number into a Decimal (see
        # `contracts.plain`), and a transcript is not a place to be discovering that
        # a token count came back as a Decimal the Converse API will not accept.
        "transcript": _dumps(trim(transcript)),
        "audit": _dumps(session.audit),
        "turns": len(_turn_starts(transcript)),
        "updated_at": now,
        "expires_at": now + TTL_SECONDS,
    }
    # Absent, not null, when unidentified. An attribute that exists and holds None
    # is a value the gate would have to interpret; an absent one cannot be read by
    # mistake.
    if session.canonical_id:
        item["canonical_customer_id"] = session.canonical_id

    # Revision 0 is the first turn of a contact, where the guard is "no item yet"
    # rather than "the item still says 0" -- `save` never writes a 0, so a stored 0
    # would be a value nothing can produce.
    guard = (
        {"ConditionExpression": "attribute_not_exists(contact_id)"}
        if state.revision == 0
        else {
            "ConditionExpression": "revision = :r",
            "ExpressionAttributeValues": {":r": state.revision},
        }
    )
    try:
        _table().put_item(Item=item, **guard)
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            raise ConcurrentTurn(
                f"contact {session.contact_id} was written by another invocation "
                f"since revision {state.revision}"
            ) from exc
        raise
    return state.revision + 1


def forget(contact_id: str) -> None:
    """Delete the state. **Nothing in the deployed system calls this yet.**

    Written to be called when a contact ends, and as of Phase 4b nothing does: the flow in
    `connect/flow.py` has no action that could, because deleting a DynamoDB item is not a
    flow primitive -- it would take a disconnect flow (`CONTACT_FLOW_DISCONNECT`) and a
    fourth Lambda whose only job is this line. That is real work, not a forgotten call,
    and `docs/connect.md` records it as a known gap.

    So the TTL is the actual retention mechanism today, not a backstop, and the honest
    reading of `TTL_SECONDS` is "how long a transcript lives after the last turn" rather
    than "how long a transcript lives if something goes wrong". The distinction matters in
    a data-handling review: a transcript kept for 75 minutes because nothing deleted it is
    a different claim from one kept for 75 minutes on purpose. Until the disconnect flow
    exists, only the first claim is true, and this docstring is where that is admitted.

    Called by `tools/probe_connect.py`, which cleans up after itself.
    """
    _table().delete_item(Key={"contact_id": contact_id})


def describe(contact_id: str) -> dict:
    """The stored state without the transcript. For `make connect-status`.

    No customer words and no customer record -- counts, the canonical id, and the
    decisions. The same rule the audit trail runs under: enough to see what
    happened, not enough to read someone's conversation out of an operator tool.
    """
    item = _table().get_item(Key={"contact_id": contact_id}).get("Item")
    if not item:
        return {"contact_id": contact_id, "found": False}
    audit = json.loads(item.get("audit") or "[]")
    return c.plain(
        {
            "contact_id": contact_id,
            "found": True,
            "channel": item.get("channel"),
            "revision": item.get("revision"),
            "identified": bool(item.get("canonical_customer_id")),
            "canonical_customer_id": item.get("canonical_customer_id"),
            "verify_attempts": item.get("verify_attempts"),
            "pending_candidates": len(item.get("pending_candidates") or []),
            "turns": item.get("turns"),
            "tool_calls": len(audit),
            "decisions": sorted({e.get("decision") for e in audit if e.get("decision")}),
            "last_turn_at": item.get("last_turn_at"),
            "expires_at": item.get("expires_at"),
        }
    )
