"""Names, and the two lists that define the trust boundary.

The interesting content of this file is `CONNECT_ASSERTS` and `NAMESPACE`. Everything
else is a string.
"""

INSTANCE_ALIAS = "northwind-connect-ai"

# Chat only. See `connect/__init__.py` for why, and `docs/connect.md` for what it
# costs the identity model.
INBOUND_CALLS = False
OUTBOUND_CALLS = False

FLOW_NAME = "northwind-agent-chat"
FLOW_DESCRIPTION = "Chat contact -> agent turn Lambda -> reply, one turn per invoke"

AGENT_TURN_FUNCTION = "northwind-agent-turn"
CHAT_START_FUNCTION = "northwind-chat-start"
LEX_TRANSCRIBE_FUNCTION = "northwind-lex-transcribe"

AGENT_TURN_ROLE = "northwind-agent-turn-lambda"
CHAT_START_ROLE = "northwind-chat-start-lambda"
LEX_TRANSCRIBE_ROLE = "northwind-lex-transcribe-lambda"

# -- the Lex bot, which exists because chat has no free-text input block ----------
#
# Three facts from the reference, in the order they close off the alternatives:
#
#   1. `GetParticipantInput` -- the block that collects typed input -- is "only
#      supported on the voice channel".
#   2. The only participant action that collects text on chat is
#      `ConnectParticipantWithLexBot`.
#   3. The Lex data a flow can read is intent name, confidence, alternative intents,
#      sentiment, slots and session attributes. Not the raw utterance.
#
# And `AMAZON.FreeFormInput`, the slot type built to capture an utterance verbatim, is
# documented as "currently not supported in the Amazon Connect Chat channel" and
# "cannot be used in intent sample utterances", which closes the obvious workaround.
#
# So the utterance has to be moved into a session attribute by a Lex fulfillment hook.
# This bot is not an NLU component and is not tuned like one: it is a transport, and it
# is configured to understand as little as possible so that every customer message lands
# in `AMAZON.FallbackIntent` where the hook can read it. See `connect/lexbot.py`.
LEX_BOT_NAME = "northwind-chat-input"
LEX_BOT_ALIAS = "live"
LEX_LOCALE = "en_US"

# Lex requires a locale to have at least one intent with a valid sample utterance before
# it will build. This is that intent and nothing more. The utterance is deliberately
# something no customer types, because the one thing that must never happen is a real
# message matching it and bypassing the fallback.
LEX_UNUSED_INTENT = "NorthwindPlaceholderIntent"
LEX_UNUSED_UTTERANCE = "zzq northwind placeholder utterance do not match"

# The confidence a real intent would have to clear to win. Set high on purpose: the
# fallback is the destination, not the failure case, so the threshold is turned up
# rather than down. 0.40 is Lex's default and would be tuning a bot we do not want to
# work.
LEX_CONFIDENCE_THRESHOLD = 0.90

# Where the fulfillment hook puts the customer's words, and where the flow reads them
# from. Namespaced under the same prefix as the verified selector for one reason: a
# reader of the flow can see at a glance which values this project put there. It is not
# a trust marker -- this one is written by our own hook, and the flow passes it straight
# to the Lambda as a parameter rather than treating it as evidence about anybody.
USER_TEXT_ATTRIBUTE = "northwind_user_text"

# Fields Amazon Connect populates itself, which the Lambda may therefore treat as
# facts about the contact rather than as claims by a participant. Anything in the
# invocation event that is not in this list arrived from whoever started the chat
# or from a Set-contact-attributes block, and the event does not say which.
CONNECT_ASSERTS = (
    "ContactId",
    "InitialContactId",
    "PreviousContactId",
    "Channel",
    "InstanceARN",
    "InitiationMethod",
)

# The prefix `lambdas/chat_start` writes verified selectors under. It is hygiene,
# not a control: a client that could call StartChatContact could set these too. The
# control is that no client can call StartChatContact -- see CHAT_START_ROLE and the
# IAM policy in `connect/iam.py`. Namespacing exists so that a reader of the flow
# can see which attributes are supposed to be trustworthy, and so that a future
# `Set contact attributes` block cannot collide with one by accident.
#
# Underscore, not colon. StartChatContact's own reference says "Attribute keys can
# include only alphanumeric, dash, and underscore characters", so the `northwind:`
# prefix this started as would have been rejected at the API. Worth recording because
# the obvious namespace separator is the one Connect reserves for itself --
# `connect:Subtype` is a SegmentAttribute, a different map with a different rule.
NAMESPACE = "northwind_"
VERIFIED_PHONE = f"{NAMESPACE}verified_phone"
VERIFIED_EMAIL = f"{NAMESPACE}verified_email"
VERIFIED_BY = f"{NAMESPACE}verified_by"

# The same reference: chat duration defaults to 25 hours, minimum 60 minutes, maximum
# 7 days. 60 is chosen, not defaulted. The default would leave a contact -- and
# therefore its stored transcript -- alive for a day after the customer stopped
# typing, and the transcript is the customer's own words. A shorter contact is a
# shorter retention window, and `orchestrator/store.py`'s TTL is derived from this
# number rather than picked independently.
CHAT_DURATION_MINUTES = 60
