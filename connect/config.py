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

AGENT_TURN_ROLE = "northwind-agent-turn-lambda"
CHAT_START_ROLE = "northwind-chat-start-lambda"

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
NAMESPACE = "northwind:"
VERIFIED_PHONE = f"{NAMESPACE}verified_phone"
VERIFIED_EMAIL = f"{NAMESPACE}verified_email"
VERIFIED_BY = f"{NAMESPACE}verified_by"
