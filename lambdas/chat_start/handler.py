"""Authenticate the customer, then start the chat on their behalf.

This is the only thing in the account permitted to call `connect:StartChatContact`, and
that grant is the entire security model of Phase 4b. The reasoning, once, in the file it
governs:

`StartChatContact` accepts `Attributes`, `SegmentAttributes` and `CustomerId`, all
asserted by whoever signs the call. Connect forwards them into the flow untagged --
"they are available in the flow like any other contact attributes", in the API
reference's own words. So an attribute set by this Lambda and an attribute set by a
browser are indistinguishable on arrival, and no check inside `agent_turn` can tell them
apart. Provenance cannot be recovered downstream; it can only be established by
controlling who may start a contact. Hence: the browser cannot start one, this can, and
this writes the verified selector as it does so.

What that buys, stated plainly so the gap is visible too: the customer's phone number
reaching `orchestrator/session.py` as `ani` is evidence, because it was read from an
authenticated session and not from the conversation. What it does not buy is a *strong*
authentication of that session -- see `_authenticate`, which is a stub with its
requirements written out rather than a pretence.

Chat only, so there is no carrier-delivered ANI to fall back on. That is the cost the
phase accepted in `connect/__init__.py`: voice would have supplied a verified selector
for free, and chat requires one to be manufactured by an authenticated front door.
"""

import json
import logging
import os
import uuid

from botocore.exceptions import ClientError

from connect import config
from load import aws

log = logging.getLogger()
log.setLevel(logging.INFO)

# `text/plain` is mandatory in this list. `text/markdown` is included because the tuned
# prompt cites documents and a citation reads better as a link than as a bare filename;
# the interactive types are not, because nothing here shows a view.
CONTENT_TYPES = ["text/plain", "text/markdown"]


class NotAuthenticated(RuntimeError):
    """No verified identity, so no chat is started.

    Fails closed and returns nothing the caller can retry into a contact. An
    unauthenticated visitor is not an error condition to work around -- Phase 4b's
    answer for them is a chat with no verified selector, which every identity-carrying
    tool then refuses, and that path has to be reached deliberately rather than by
    falling through this function.
    """


def _authenticate(event: dict) -> dict:
    """Turn a caller's credential into a verified selector. Stub, and labelled one.

    In production this validates a signed session -- a Cognito ID token, an OIDC
    assertion from the retailer's own login, a signed cookie exchanged for a short-lived
    token -- and reads the phone number and email from the *token's* claims, never from
    the request body. The distinction is the whole point: a request body is a claim, and
    a verified claim in a token signed by an identity provider is evidence.

    Here it reads `NORTHWIND_TEST_IDENTITY` from the environment, a JSON object the lab
    sets deliberately. That is a stub and not a shortcut, and the difference is that it
    cannot be reached by a client: the value comes from Lambda configuration, so no
    request can influence what this returns. A stub that read the selector out of
    `event` would be the vulnerability this Lambda exists to prevent, wearing a TODO.
    """
    configured = os.environ.get("NORTHWIND_TEST_IDENTITY")
    if not configured:
        raise NotAuthenticated(
            "no verified identity available; set NORTHWIND_TEST_IDENTITY to stand in "
            "for a validated session token, or start an anonymous chat explicitly"
        )
    claims = json.loads(configured)
    if not (claims.get("phone") or claims.get("email")):
        raise NotAuthenticated("the verified session carries neither a phone nor an email")
    return claims


def _attributes(claims: dict | None) -> dict[str, str]:
    """The contact attributes this Lambda asserts.

    Only namespaced keys, and only ever from `claims`. Nothing from the event reaches
    this dict -- that is the invariant, and it is short enough to check by reading.

    An anonymous chat gets `verified_by=none` and no selector at all, rather than an
    empty-string phone number. `orchestrator/session.py` tests `self.ani or
    self.channel_email` for truthiness, so an empty string would work by accident; a
    missing key works on purpose.
    """
    if claims is None:
        return {config.VERIFIED_BY: "none"}

    attributes = {config.VERIFIED_BY: claims.get("verified_by") or "session_token"}
    if claims.get("phone"):
        attributes[config.VERIFIED_PHONE] = claims["phone"]
    if claims.get("email"):
        attributes[config.VERIFIED_EMAIL] = claims["email"]
    return attributes


def start_chat(
    *,
    instance_id: str,
    flow_id: str,
    display_name: str,
    claims: dict | None,
    client_token: str | None = None,
) -> dict:
    """The one `StartChatContact` call in the codebase.

    `CustomerId` is deliberately not set. It is a free-text field the caller asserts and
    the flow can read, which makes it a second, unnamespaced channel for exactly the
    claim this design refuses to accept from a client -- and one that reads as
    official because Connect defined it. The customer id this system trusts is the
    canonical id that `agent_tools/customer.py` resolves from a verified selector, in
    Aurora, on every turn.
    """
    connect = aws.client("connect")
    return connect.start_chat_contact(
        InstanceId=instance_id,
        ContactFlowId=flow_id,
        ParticipantDetails={"DisplayName": display_name},
        Attributes=_attributes(claims),
        # Not the 25-hour default. See `connect/config.py`: a shorter contact is a
        # shorter retention window for the transcript, and 60 minutes is the floor.
        ChatDurationInMinutes=config.CHAT_DURATION_MINUTES,
        SupportedMessagingContentTypes=CONTENT_TYPES,
        ClientToken=client_token or str(uuid.uuid4()),
    )


def handler(event: dict, context) -> dict:
    """Authenticate, start the chat, hand back only the participant credentials.

    Returns `ParticipantToken` and `ContactId` -- what the browser needs to open a
    websocket through `connectparticipant` -- and nothing about the customer. The token
    is a bearer credential for one chat participant, so this response is the one place
    in the phase where the return value is itself a secret.

    `anonymous: true` in the request is honoured, because an unauthenticated visitor is
    a real case and the system's answer for them is a chat that cannot reach customer
    data. It has to be reachable on purpose, and it has to be the *only* way to reach
    it -- there is no path here that produces an anonymous contact by failing to
    authenticate quietly.
    """
    instance_id = os.environ["NORTHWIND_CONNECT_INSTANCE_ID"]
    flow_id = os.environ["NORTHWIND_CONNECT_FLOW_ID"]

    body = event if isinstance(event, dict) else {}
    anonymous = bool(body.get("anonymous"))
    claims = None if anonymous else _authenticate(event)

    display_name = (body.get("display_name") or "Customer").strip()[:64]

    try:
        response = start_chat(
            instance_id=instance_id,
            flow_id=flow_id,
            display_name=display_name,
            claims=claims,
        )
    except ClientError as exc:
        log.error("StartChatContact failed: %s", exc.response["Error"]["Code"])
        raise

    log.info(
        "started contact %s anonymous=%s selector=%s",
        response["ContactId"],
        anonymous,
        # The presence of a selector, not its value. Same rule as the audit trail.
        "none" if claims is None else ",".join(sorted(k for k in ("phone", "email") if claims.get(k))),
    )
    return {
        "ContactId": response["ContactId"],
        "ParticipantId": response["ParticipantId"],
        "ParticipantToken": response["ParticipantToken"],
    }
