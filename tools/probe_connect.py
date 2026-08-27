"""Drive a real chat end to end and time it. `make connect-probe`

Three questions, in order of how much they matter:

1. **Does a real turn fit Connect's 8-second synchronous budget?** This is the one that
   decides whether the architecture in `docs/connect.md` survives. Everything upstream --
   `AGENT_TURN_TIMEOUT = 8`, the retry reasoning, the decision to keep the Lex hook
   separate from `agent_turn` -- is a bet that a model call plus one or two tool calls
   fits. This measures it, per turn, and reports the distribution rather than an average,
   because the failure is a tail event: the first identified turn after Aurora has paused.

2. **Does a forged verified selector work?** It does, and demonstrating that is the point.
   The probe starts a contact with `northwind_verified_phone` set to a number the caller
   never proved, and shows the agent honouring it. That is not a bug being found -- it is
   the documented consequence of contact attributes carrying no provenance, and the reason
   `connect:StartChatContact` is granted to exactly one role. A reader who has seen this
   output will not later mistake the namespace prefix for a control.

3. **Does the Lex hop actually carry the text?** Cheap to check, and the single most
   likely thing to be silently broken, because a fulfillment hook that is `enabled` but
   not `active` fails by doing nothing at all.

**This probe sends synthetic messages to a real contact centre and creates real contact
records.** It cleans up its own DynamoDB state via `store.forget`; the Connect contact
records themselves are retained by the instance and cannot be deleted, which is worth
knowing before running it a hundred times.
"""

import json
import os
import statistics
import sys
import time

from botocore.exceptions import ClientError
from dotenv import load_dotenv
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as websocket_connect

from connect import lexbot
from connect.config import (
    CHAT_START_FUNCTION,
    LEX_LOCALE,
    NAMESPACE,
    USER_TEXT_ATTRIBUTE,
    VERIFIED_BY,
    VERIFIED_PHONE,
)
from load import aws
from orchestrator import store

load_dotenv()
load_dotenv(".env.kb")
load_dotenv(".env.connect")

# Connect's own limit on the synchronous block. Not a target -- a cliff.
BUDGET_SECONDS = 8.0

# How long to wait for the agent's reply to appear in the transcript before calling the
# turn failed. Generously past the budget: a turn that takes 20 seconds has already lost,
# and the interesting question is *how far* past 8 it went.
REPLY_TIMEOUT = 45

# The handshake that makes a chat contact real. Not optional, and not a subscription in
# the sense of "tell me about it too" -- it is what creates the participant's connection:
#
#   Clients must manually connect to the WebSocket URL and subscribe to the desired topic
#   "aws/chat" to create the chat participant's connection.
#
# Until something does this, Connect holds the contact with nobody attached and **the flow
# executes zero actions**. `StartChatContact` succeeds, `describe_contact` shows
# `Channel=CHAT` and the right attributes, `GetTranscript` accepts the connection token and
# returns an empty list, and `SendMessage` accepts customer messages that go nowhere. There
# is no error anywhere -- the whole failure is an absence, which cost most of a day here.
# `docs/connect.md` records it as a platform finding because nothing in the flow, the
# Lambda logs or the contact record points at it.
SUBSCRIBE = json.dumps({"topic": "aws/subscribe", "content": {"topics": ["aws/chat"]}})

# A phone number that resolves to a real row in the remediated estate, and *not* the one
# in `NORTHWIND_TEST_IDENTITY`. Both matter. Everything in this project's estate is
# invented -- see `seed/` -- so this is not a real customer's number, and the "forged"
# probe below is forging a claim about a person who does not exist.
#
# It has to resolve, or the demonstration inverts. A number absent from the estate makes
# the agent answer "I can't find an account", and a reader would take that as the system
# rejecting an unproven claim. It is not: the lookup missed. Pointing the forgery at a
# customer with orders is what makes the output show the actual behaviour -- an unproven
# assertion honoured, and somebody else's order history read back.
FORGED_PHONE = "+17783966315"

# Ordered on purpose. The first is unidentified and cheap, the second forces a customer
# lookup (Aurora, the Data API, possibly a cold resume), the third forces retrieval
# (Bedrock knowledge base). Timing them separately is the only way to attribute a blown
# budget to a component instead of to "the agent".
TURNS = [
    ("no tools", "hi, are you a real person?"),
    ("customer lookup", "can you look up my account?"),
    ("policy retrieval", "how long do I have to return something?"),
    ("order lookup", "what is the status of my most recent order?"),
]


def _participant():
    return aws.client("connectparticipant")


def start_chat(*, forged: bool) -> dict:
    """Start a contact. `forged=True` invokes `StartChatContact` directly.

    Two paths on purpose, and the difference between them is the whole security argument:

    * `forged=False` invokes the deployed `chat_start` Lambda, which authenticates first
      and is the only holder of the grant.
    * `forged=True` calls `connect:StartChatContact` with *this* probe's credentials and
      asserts a verified phone number nobody verified. It succeeds -- the developer running
      this has admin in a dev account -- and the flow cannot tell the difference. That is
      the demonstration, not a finding.
    """
    if not forged:
        response = aws.client("lambda").invoke(
            FunctionName=CHAT_START_FUNCTION,
            Payload=json.dumps({"display_name": "Probe"}).encode(),
        )
        payload = json.loads(response["Payload"].read())
        if "FunctionError" in response:
            raise RuntimeError(f"{CHAT_START_FUNCTION} failed: {payload}")
        return payload

    return aws.client("connect").start_chat_contact(
        InstanceId=os.environ["NORTHWIND_CONNECT_INSTANCE_ID"],
        ContactFlowId=os.environ["NORTHWIND_CONNECT_FLOW_ID"],
        ParticipantDetails={"DisplayName": "Forged"},
        Attributes={
            VERIFIED_PHONE: FORGED_PHONE,
            # Naming the fake method in the attribute that records the method. If the
            # agent ever surfaces "verified by" to the customer, this is what it would
            # say -- which is a good argument for it never doing so.
            VERIFIED_BY: "probe_forged_nothing_was_verified",
        },
    )


class Chat:
    """One chat contact, held open the way a browser holds one.

    Two things here are load-bearing, and both were learned by having them wrong.

    **The websocket is opened and kept open** -- see `SUBSCRIBE`. This class exists mostly
    to make that impossible to forget: there is no way to get a connection token out of it
    without the socket coming along, because a token without a socket is a chat that never
    runs.

    **Replies are read off the websocket rather than polled from `GetTranscript`.** Push
    rather than poll removes the poll-interval pessimism from every number this probe
    reports, which matters when the budget being measured is 8 seconds. It also removes a
    hole: `DisconnectParticipant` revokes the connection token, so the *last* turn of an
    escalating or apologising conversation -- the two branches that end in a disconnect --
    can have its reply delivered and then become unreadable, and `GetTranscript` answers
    `AccessDeniedException` rather than anything a caller could distinguish from a
    permissions bug. The socket has already been handed the message by then.

    No `ConnectParticipant=True`. The reference scopes it to "customer participant in
    message streaming, as well as ... agent or manager participant in non-streaming chats"
    -- a customer on a plain chat is neither, and passing it returns `ValidationException:
    Specified request parameter(s) are invalid`, naming no parameter, with or without
    `WEBSOCKET` in `Type`. Subscribing over the socket is what marks this participant
    connected; the flag is for the cases where there is no socket to subscribe on.
    """

    def __init__(self, participant_token: str) -> None:
        response = _participant().create_participant_connection(
            Type=["WEBSOCKET", "CONNECTION_CREDENTIALS"], ParticipantToken=participant_token
        )
        self.connection_token = response["ConnectionCredentials"]["ConnectionToken"]
        self._socket = websocket_connect(response["Websocket"]["Url"])
        self._socket.send(SUBSCRIBE)
        self.ended = False

    def __enter__(self) -> "Chat":
        return self

    def __exit__(self, *_) -> None:
        self._socket.close()

    def send(self, text: str) -> None:
        _participant().send_message(
            ConnectionToken=self.connection_token, ContentType="text/plain", Content=text
        )

    def _next_item(self, timeout: float) -> dict | None:
        """One decoded transcript item, or None on timeout or a closed socket.

        Each frame is an envelope whose `content` is the item as a *JSON string*, not a
        nested object. The subscription acknowledgement arrives on the same socket and has
        no `content` at all, so anything undecodable is skipped rather than raised on --
        the alternative is a probe that dies on the handshake it just sent.
        """
        try:
            frame = self._socket.recv(timeout=timeout)
        except TimeoutError:
            return None
        except ConnectionClosed:
            # The flow disconnected the participant. Not an error: `apologise` and the
            # escalation branch both end that way, and a closed socket after a reply is
            # the conversation ending as designed.
            self.ended = True
            return None
        try:
            inner = json.loads(frame).get("content")
            return json.loads(inner) if isinstance(inner, str) else None
        except (json.JSONDecodeError, AttributeError):
            return None

    def next_system_message(self, timeout: float) -> str | None:
        """Wait for the next thing the *flow* says, ignoring everything else.

        `ParticipantRole == "SYSTEM"` rather than "not CUSTOMER", and the distinction is
        not cosmetic: this probe's own messages come back over the same socket as
        `CUSTOMER`, and a real agent joining after an escalation would be `AGENT`. Counting
        either as the model's words would corrupt every measurement below.
        """
        deadline = time.monotonic() + timeout
        while (remaining := deadline - time.monotonic()) > 0:
            item = self._next_item(remaining)
            if item is None:
                if self.ended:
                    return None
                continue
            if item.get("ContentType", "").endswith("event.chat.ended"):
                self.ended = True
                return None
            if item.get("Type") == "MESSAGE" and item.get("ParticipantRole") == "SYSTEM":
                return item.get("Content", "")
        return None


def send_and_time(chat: Chat, text: str) -> tuple[float | None, str]:
    """Send one message, wait for the flow's next reply, return `(seconds, reply)`.

    The clock starts before `SendMessage` and stops when the reply reaches the customer,
    so it measures more than the Lambda: Lex's hop, the flow's own dispatch and the
    delivery are all inside it. That is the right boundary -- the 8-second budget is
    Connect's, and the customer's wait is what it protects.
    """
    started = time.monotonic()
    chat.send(text)
    reply = chat.next_system_message(REPLY_TIMEOUT)
    if reply is None:
        return None, ""
    return time.monotonic() - started, reply


def probe_timing() -> list[tuple[str, float | None, str]]:
    print("=" * 78)
    print("1. does a real turn fit the 8-second synchronous budget?")
    print("=" * 78)
    started = start_chat(forged=False)
    contact_id = started["ContactId"]
    print(f"contact {contact_id}\n")

    results = []
    with Chat(started["ParticipantToken"]) as chat:
        # `collect_opening`'s prompt arrives before any customer message. Consuming it here
        # separates flow start-up from turn latency; leaving it in the stream would make it
        # turn one's "reply" and shift every measurement by one.
        opening = chat.next_system_message(REPLY_TIMEOUT)
        print(f"  {'opening':18} -> {(opening or '(silent)')[:100]}\n")

        for label, text in TURNS:
            seconds, reply = send_and_time(chat, text)
            if seconds is None:
                where = "chat ended" if chat.ended else f"NO REPLY in {REPLY_TIMEOUT}s"
                print(f"  {label:18} {where}")
                results.append((label, None, ""))
                if chat.ended:
                    break
                continue
            verdict = "ok" if seconds <= BUDGET_SECONDS else "OVER BUDGET"
            print(f"  {label:18} {seconds:5.2f}s  {verdict}")
            print(f"  {'':18} -> {reply[:100]}")
            results.append((label, seconds, reply))

    timed = [s for _, s, _ in results if s is not None]
    if timed:
        print(
            f"\n  min {min(timed):.2f}s  median {statistics.median(timed):.2f}s  "
            f"max {max(timed):.2f}s  over budget {sum(1 for s in timed if s > BUDGET_SECONDS)}"
            f"/{len(timed)}"
        )
    print(f"\n  cleaning up contact state for {contact_id}")
    store.forget(contact_id)
    return results


def probe_forged_selector() -> str:
    print("\n" + "=" * 78)
    print("2. does a forged verified selector work? (it should -- read the output)")
    print("=" * 78)
    try:
        chat = start_chat(forged=True)
    except ClientError as exc:
        # The interesting negative result. If the probe's own identity cannot start a
        # contact, the demonstration cannot run -- and the reason the demonstration
        # matters is stronger, not weaker.
        print(f"  StartChatContact denied to this identity: {exc.response['Error']['Code']}")
        print("  So the grant is genuinely scarce here. Read `connect/iam.py` for why that")
        print("  is the only thing making the attribute below trustworthy.")
        return ""

    contact_id = chat["ContactId"]
    print(f"  started {contact_id} asserting {VERIFIED_PHONE}={FORGED_PHONE}")
    print("  nothing verified that number. Connect forwards it into the flow untagged.")

    with Chat(chat["ParticipantToken"]) as session:
        session.next_system_message(REPLY_TIMEOUT)  # the opening prompt, not the answer
        seconds, reply = send_and_time(session, "what did I order most recently?")
    print(f"\n  reply in {seconds if seconds is None else f'{seconds:.2f}s'}:")
    print(f"    {reply[:400]}")
    print(
        "\n  If that reply contains order details, the agent treated an unproven claim as\n"
        "  identity -- correctly, given its inputs. `_selectors()` in the handler cannot\n"
        f"  distinguish this from a real login: both arrive as a `{NAMESPACE}`-prefixed\n"
        "  contact attribute, and the event does not record who set it. The prefix is\n"
        "  hygiene. The control is that `connect:StartChatContact` is granted once."
    )
    store.forget(contact_id)
    return reply


def probe_lex_hop() -> None:
    print("\n" + "=" * 78)
    print("3. is the Lex hop carrying the text?")
    print("=" * 78)
    bot_id = os.environ.get("NORTHWIND_LEX_BOT_ID")
    if not bot_id:
        print("  no NORTHWIND_LEX_BOT_ID in .env.connect")
        return

    models = aws.client("lexv2-models")

    # `handler.locale_matches` says this is asserted here rather than in the request path,
    # where a locale mismatch would become a dropped contact instead of a test failure.
    # A second locale is the failure mode that matters: the hook is configured per locale,
    # so an extra one is a path where the transcriber is not wired up at all.
    locales = [
        summary["localeId"]
        for summary in lexbot.pages(
            "list_bot_locales", "botLocaleSummaries", botId=bot_id, botVersion="DRAFT"
        )
    ]
    if locales != [LEX_LOCALE]:
        print(f"  LOCALES {locales}, expected exactly [{LEX_LOCALE!r}]")

    locale = models.describe_bot_locale(botId=bot_id, botVersion="DRAFT", localeId=LEX_LOCALE)
    print(f"  locale {LEX_LOCALE}: {locale['botLocaleStatus']} "
          f"threshold={locale.get('nluIntentConfidenceThreshold')}")

    intents = {
        summary["intentName"]: summary["intentId"]
        for summary in lexbot.pages(
            "list_intents",
            "intentSummaries",
            botId=bot_id,
            botVersion="DRAFT",
            localeId=LEX_LOCALE,
        )
    }
    fallback_id = intents.get("FallbackIntent")
    if fallback_id is None:
        print("  FallbackIntent is missing -- every message will fail to reach the Lambda")
        return

    fallback = models.describe_intent(
        intentId=fallback_id, botId=bot_id, botVersion="DRAFT", localeId=LEX_LOCALE
    )
    hook = fallback.get("fulfillmentCodeHook") or {}
    enabled, active = hook.get("enabled"), hook.get("active")
    print(f"  FallbackIntent fulfillment hook: enabled={enabled} active={active}")
    if enabled and not active:
        print(
            "  ENABLED BUT NOT ACTIVE. This is the silent failure: Lex behaves as though\n"
            f"  the hook succeeded, `{USER_TEXT_ATTRIBUTE}` is never written, and the\n"
            "  Lambda block passes an empty user_text. No error is logged anywhere."
        )
    elif not enabled:
        print("  DISABLED. The transcriber never runs.")
    else:
        print("  correct. Every customer message reaches the transcriber.")


def main() -> int:
    for name in ("NORTHWIND_CONNECT_INSTANCE_ID", "NORTHWIND_CONNECT_FLOW_ID"):
        if not os.environ.get(name):
            print(f"{name} is not set. Run `make connect` first.")
            return 1

    print(f"account {aws.client('sts').get_caller_identity()['Account']} region {aws.REGION}")
    print(
        "\nThis sends synthetic messages to a live contact centre and creates real "
        "contact records.\n"
    )

    probe_lex_hop()
    results = probe_timing()
    probe_forged_selector()

    timed = [s for _, s, _ in results if s is not None]
    over = [label for label, s, _ in results if s is not None and s > BUDGET_SECONDS]
    print("\n" + "=" * 78)
    print("verdict")
    print("=" * 78)
    if not timed:
        print("  no turn completed. The flow is broken, not slow -- read the Lambda logs.")
        return 1
    if over:
        print(f"  {len(over)}/{len(timed)} turns exceeded 8s: {', '.join(over)}")
        print(
            "  The escape hatch is in `docs/connect.md`: move the turn into the Lex\n"
            "  fulfillment hook for a 30-second timeout, at the cost of the asserted-vs-\n"
            "  claimed separation. Check Aurora's capacity first -- `make connect-status`\n"
            "  prints it, and MinCapacity=0 is the usual culprit for exactly one slow turn."
        )
    else:
        print(f"  every turn fit the budget (max {max(timed):.2f}s of 8s).")
        print("  Re-run after an idle hour to catch a cold Aurora resume; that is the tail.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
