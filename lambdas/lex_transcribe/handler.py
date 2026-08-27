"""Copy the customer's words into a session attribute. That is the whole function.

Amazon Connect's chat channel has no block that reads free text into a flow, and the
Lex data a flow *can* read does not include the raw utterance -- see `connect/config.py`
for the three documented facts that leave no alternative. A Lex fulfillment hook is the
only component in the chain that is handed `inputTranscript`, so this is the narrowest
thing that can bridge the gap: read it, write it to `sessionAttributes`, close the
intent, say nothing.

**Why this is a separate Lambda from `agent_turn`.** The tempting move is to make
`agent_turn` itself the fulfillment hook. It would remove a hop, and it would raise the
timeout from Connect's 8 seconds to Lex's 30, which is a real gain on a tool-using turn.
It is not done, for a reason that is not laziness: the Lex event does not contain
`ContactData`. No `Attributes`, no `InitiationMethod`, no `Channel` -- so
`_asserted()` and the whole asserted-versus-claimed separation in
`lambdas/agent_turn/handler.py` would have nothing to operate on, and the verified
selector would arrive as a session attribute the *flow* had copied there. The trust
chain would still terminate at `StartChatContact`, but the code that makes the
distinction visible would be gone, replaced by a flow configuration nobody reviews.

So the split is: Lex carries text, Connect carries provenance, and neither is asked to
do the other's job. `docs/connect.md` records the merge as the escape hatch to take if
measurement shows a turn cannot fit in 8 seconds -- at which point the cost above is
paid deliberately, with a number to justify it.

**This handler must never be trusted for anything but text.** It runs inside Lex, which
is reachable by any participant in the chat, and `inputTranscript` is by definition
whatever the customer typed. It is passed to `agent_turn` as the `user_text` parameter,
which is exactly what it is: the thing the model is being asked about. Nothing here
writes a contact attribute, and nothing here reads one.
"""

import logging

from connect.config import LEX_LOCALE, USER_TEXT_ATTRIBUTE

log = logging.getLogger()
log.setLevel(logging.INFO)

# Lex V2's own limit on a text utterance. Truncated here rather than left to fail
# further down, and truncated at the *source* of the text so the length the model sees
# is the length the flow logged.
MAX_TEXT = 1024


def handler(event: dict, context) -> dict:
    """`FulfillmentCodeHook` in, `Close` out, with the transcript attached.

    Returns no `messages`. The reply is sent by the flow's own MessageParticipant block
    from `$.External.say`, so a message here would put a second, unrelated line of text
    in front of the customer -- and it would be the only text in the conversation that
    no prompt and no contract had anything to do with.

    Existing session attributes are preserved rather than replaced. Lex merges nothing:
    the returned map *is* the session state, so dropping the inbound ones would discard
    whatever the flow passed in through `LexSessionAttributes` on this iteration of the
    loop.
    """
    session = event.get("sessionState") or {}
    attributes = dict(session.get("sessionAttributes") or {})
    text = (event.get("inputTranscript") or "").strip()[:MAX_TEXT]

    attributes[USER_TEXT_ATTRIBUTE] = text
    # Length, not content. The audit trail's rule applies to log lines too, and this is
    # the one function in the system whose entire input is the customer's own words.
    log.info(
        "transcribed %d characters for session %s",
        len(text),
        event.get("sessionId", "unknown"),
    )

    intent = dict(session.get("intent") or {})
    intent["state"] = "Fulfilled"
    return {
        "sessionState": {
            "sessionAttributes": attributes,
            "dialogAction": {"type": "Close"},
            "intent": intent,
        }
    }


# `codeHookInterfaceVersion` on the bot alias is "1.0", which is Lex V2's only value and
# is unrelated to this constant. Recorded here because the two look like they should
# match and do not: this is the version of the *event* Lex sends, which the response has
# to echo back for a dialog code hook and does not for fulfillment.
MESSAGE_VERSION = "1.0"


def locale_matches(event: dict) -> bool:
    """Whether the event came from the locale this project built. Not enforced.

    Called by nothing in the request path on purpose. A locale mismatch means the bot
    was reconfigured, which is a deployment fact, and refusing the turn would turn it
    into a customer-visible failure. `tools/probe_connect.py` asserts it instead, where
    a mismatch is a test failure rather than a dropped contact.
    """
    return (event.get("bot") or {}).get("localeId", LEX_LOCALE) == LEX_LOCALE
