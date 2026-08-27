"""Connect event in, flat string map out. No model loop, no tools, no gate.

Everything interesting is one import away in `orchestrator/`. What is left here is the
two translations Connect requires, and both are lossy in a direction worth naming.

**Inbound: separating what Connect asserts from what somebody claimed.** The event's
`ContactData` mixes both in one object. `ContactId`, `Channel`, `InitiationMethod` and
the rest of `config.CONNECT_ASSERTS` are populated by the service. `Attributes` is not
-- it holds whatever `StartChatContact` was called with, plus whatever any
Set-contact-attributes block has written since, with nothing distinguishing them. This
handler reads the verified selector out of `Attributes` and that is safe for exactly
one reason: `connect:StartChatContact` is held by one role. `_selectors` says so at the
point of use, because that is where a future reader will be deciding whether to trust
it.

**Outbound: a flat map of strings, max 32 KB.** A flow has no JSON. It compares one
attribute against a literal in a Check-contact-attributes block, so the handler
resolves the decision rather than exporting the material for the flow to reason over.
`escalation` is that one attribute, computed here from the `next_action` contract. Six
next_actions and a round-limit stop reason mapped into a flow's branch conditions would
be the identity gate all over again: a rule enforced in one place and forgotten in the
other.

**The 8-second budget.** A synchronous Lambda block gets a maximum of 8 seconds and
Connect retries up to three times. A turn that includes a cold Aurora resume plus two
Converse calls can lose that race, which is why `orchestrator/store.py` has a replay
record and why Haiku is `turn.py`'s default. Whether a real turn fits is a measurement,
not an assumption -- `tools/probe_connect.py` takes it, and `docs/connect.md` records
what it found.
"""

import json
import logging
import os

from agent_tools import contracts as c
from connect import config
from orchestrator import store
from orchestrator.prompts import DEFAULT as DEFAULT_PROMPT
from orchestrator.turn import DEFAULT_MODEL, run_turn

log = logging.getLogger()
log.setLevel(logging.INFO)

# Connect's cap on the whole response. The handler stays well inside it by
# construction -- `MAX_TOKENS` is 1024 -- and checks anyway, because the failure mode
# is the flow marking the invocation invalid rather than anything that reads as a size
# problem.
MAX_RESPONSE_BYTES = 32_000

# What the handler says when the model produced no text. Fixed wording, authored here,
# and deliberately not generated: `run_turn` refuses to invent a reply that hides the
# tool-round cap, and the transport is not entitled to invent one either. Saying
# something is the transport's job; deciding what happened is not.
NO_REPLY = "Let me get a colleague to help with this."

# One attribute, three values, because a flow compares one attribute against a value
# and a boolean would have to mean two different things.
#
# REQUIRED means the automated conversation cannot continue: route after playing `say`.
# OFFERED means the agent hit a limit, said so, and offered a human -- the customer has
# not answered yet, so the flow keeps listening. Collapsing these into `transfer: true`
# would route a contact the moment the agent admitted it did not know something, which
# takes the choice away from the customer who might have wanted to ask something else.
ESCALATION_NONE = "none"
ESCALATION_OFFERED = "offered"
ESCALATION_REQUIRED = "required"

# Derived from the contract, never from the model's prose -- a flow that routes on what
# the model said is routing on the one part of the system with no schema.
#
# `OFFER_HUMAN_TRANSFER` maps to REQUIRED despite its name, and the mismatch is worth
# recording rather than smoothing: every place that emits it is a dead end (no verified
# selector on the contact, two policy documents claiming one title, verification
# attempts exhausted), so the constant is named for the model's phrasing and used for a
# terminal state. `ESCALATE_DATA_GAP` is the one that genuinely means offer -- its own
# value is "state_the_limit_plainly_then_offer_transfer".
ESCALATION_BY_ACTION = {
    c.OFFER_HUMAN_TRANSFER: ESCALATION_REQUIRED,
    # Nothing in this channel can collect a selector, so being asked for one is a dead
    # end too. See the prompt's "You cannot be given a phone number" section.
    c.ASK_FOR_SELECTOR: ESCALATION_REQUIRED,
    c.ESCALATE_DATA_GAP: ESCALATION_OFFERED,
}


class FlowConfigurationError(RuntimeError):
    """The flow invoked this Lambda without the parameter it needs.

    Raised so the invocation fails and the flow takes its Error branch. Defaulting
    `user_text` to an empty string would send an empty turn to the model and bill for
    an answer to nothing, then look like a model problem.
    """


def _contact_data(event: dict) -> dict:
    return (event.get("Details") or {}).get("ContactData") or {}


def _parameters(event: dict) -> dict:
    """The flow block's own key-value pairs. Always strings."""
    return (event.get("Details") or {}).get("Parameters") or {}


def _asserted(event: dict) -> dict:
    """Only the fields Connect populates itself.

    Filtered against `config.CONNECT_ASSERTS` rather than passed through, so that
    logging and the audit trail cannot quietly start carrying a caller-supplied field
    alongside the service-supplied ones under a name that looks equally official.
    """
    data = _contact_data(event)
    return {k: data.get(k) for k in config.CONNECT_ASSERTS if data.get(k)}


def _selectors(event: dict) -> tuple[str | None, str | None, str | None]:
    """The verified phone and email, from contact attributes.

    This reads caller-assertable data and treats it as evidence, which is only sound
    because of an IAM boundary two files away: `connect:StartChatContact` is granted to
    `chat_start`'s role and to nothing else, so the only writer of these keys is the
    Lambda that authenticated the customer. The namespace prefix is not the control --
    anything able to start a contact could set a prefixed key just as easily. If that
    grant is ever widened, every gate downstream of here becomes decorative, and this
    docstring is the note explaining why.
    """
    attributes = _contact_data(event).get("Attributes") or {}
    return (
        attributes.get(config.VERIFIED_PHONE) or None,
        attributes.get(config.VERIFIED_EMAIL) or None,
        attributes.get(config.VERIFIED_BY) or None,
    )


def _flatten(
    result: dict,
    *,
    revision: int,
    identified: bool,
    identity_lost: str | None,
    replayed: bool = False,
) -> dict[str, str]:
    """`run_turn`'s result as a flow can read it: flat, strings, bounded.

    Every value is stringified here rather than at the call sites so there is one
    place where a bool becomes "true" and not "True" -- a flow comparison is literal,
    and `True` is a Python detail that would silently fail to match.
    """
    next_action = result.get("next_action")
    escalation = ESCALATION_BY_ACTION.get(next_action, ESCALATION_NONE)
    if result.get("stop_reason") == "tool_round_limit" or identity_lost:
        # Both override whatever the tools last said. A turn that ran out of tool
        # rounds has no answer to offer, and a contact whose identity stopped
        # resolving mid-chat cannot be served by re-asking.
        escalation = ESCALATION_REQUIRED

    say = (result.get("say") or "").strip() or NO_REPLY
    usage = result.get("usage") or {}

    flat = {
        "say": say,
        "escalation": escalation,
        "identified": "true" if identified else "false",
        "next_action": next_action or "",
        "stop_reason": result.get("stop_reason") or "",
        # Names only, comma-joined. The audit trail's rule applies to anything a flow
        # can be configured to log: enough to see what happened, never a value.
        "tools_called": ",".join(cl["name"] for cl in result.get("tools_called") or []),
        "turn": str(revision),
        "replayed": "true" if replayed else "false",
        "input_tokens": str(usage.get("inputTokens", 0)),
        "output_tokens": str(usage.get("outputTokens", 0)),
    }
    if identity_lost:
        # Surfaced, not swallowed. A contact that was identified last turn and is not
        # now looks to the customer like the agent forgot them, and this is the only
        # place that can say it was the database and not the model.
        flat["identity_lost"] = identity_lost

    if len(json.dumps(flat).encode()) > MAX_RESPONSE_BYTES:
        # `say` is the only unbounded field, so it is the one that gives. Flagged in
        # the response rather than silently shortened: a truncated answer that does not
        # announce itself is indistinguishable from a model that stopped mid-sentence.
        overhead = len(json.dumps(dict(flat, say="", truncated="true")).encode())
        flat["say"] = say[: max(MAX_RESPONSE_BYTES - overhead, 0)]
        flat["truncated"] = "true"
    return flat


def handler(event: dict, context) -> dict[str, str]:
    """One customer message. Load, run, save, flatten.

    Exceptions are not caught. `ModelUnavailable`, `ConcurrentTurn` and anything else
    propagate, the invocation fails, and the flow takes its Error branch to a human.
    That is `orchestrator/turn.py`'s rule 2 carried out to the last layer: a throttle
    must not reach the customer as an answer, and the only way to guarantee that here
    is to have no code path that turns one into a string.
    """
    contact = _contact_data(event)
    contact_id = contact.get("ContactId")
    if not contact_id:
        raise FlowConfigurationError("event has no Details.ContactData.ContactId")

    user_text = (_parameters(event).get("user_text") or "").strip()
    if not user_text:
        raise FlowConfigurationError(
            "the flow's Lambda block must pass a non-empty user_text parameter"
        )

    ani, channel_email, verified_by = _selectors(event)
    log.info(
        "turn: %s selector=%s verified_by=%s",
        json.dumps(_asserted(event)),
        "present" if (ani or channel_email) else "none",
        verified_by or "none",
    )

    state = store.load(
        contact_id,
        channel=contact.get("Channel") or "CHAT",
        ani=ani,
        channel_email=channel_email,
    )

    replayed = state.replayable(user_text)
    if replayed is not None:
        log.info("replaying revision %s; this is a retry, not a new turn", state.revision)
        return dict(replayed, replayed="true")

    result = run_turn(
        state.session,
        user_text,
        transcript=state.transcript,
        model=os.environ.get("NORTHWIND_MODEL", DEFAULT_MODEL),
        prompt_key=os.environ.get("NORTHWIND_PROMPT", DEFAULT_PROMPT),
    )

    response = _flatten(
        result,
        revision=state.revision + 1,
        identified=state.session.identity is not None,
        identity_lost=state.identity_lost,
    )
    # Saved after the turn and before returning, so a retry that arrives because
    # Connect never saw this response finds the replay record already written.
    store.save(state, result["transcript"], user_text=user_text, response=response)
    return response
