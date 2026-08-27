"""The contact flow: fifteen actions, one loop, and two places the model can speak.

Read this file as the answer to "what can the customer's message reach, and what can
reach the customer?" The answer is narrow on purpose, and several of the actions exist
only to keep it narrow.

**The shape.** Logging off -> [ collect -> check intent -> invoke -> check escalation ]
-> either back into the loop or out to a queue. Each iteration of the bracketed part is
exactly one model turn. Nothing accumulates in the flow: the transcript lives in
DynamoDB under the contact id (`orchestrator/store.py`), so the flow holds no
conversation state at all and could be replaced mid-contact without losing any.

**The model's reply is delivered as the next prompt, not as a standalone message**, and
that is a platform constraint rather than a preference. The reference marks `Text`,
`SSML`, `PromptId` and `Media` all optional on `ConnectParticipantWithLexBot`; the API
rejects a block carrying none of them:

    At least one of the following properties must be set. Properties:
    [Parameters.PromptId, Parameters.Text, Parameters.SSML, Parameters.Media,
    Parameters.LexInitializationData]

So the input block always says something, and there are only two designs available:
the model answers and then a canned line repeats itself once per turn, or the model's
answer *is* the prompt for the next input. This file takes the second. Three collect
blocks differ only in what they say -- the greeting, the didn't-catch-that line, and
`$.External.say` -- and all three transition to the same place.

**Exactly two actions send model output, and they are the two branches of one Compare.**
`collect_reply` on the loop branch and `say_final` on the escalation branch, both
carrying `$.External.say` and nothing else. Two rather than one because a turn that
escalates leaves the loop, and a single speaker inside the loop would drop the answer
the model had just written -- the customer would be handed to a queue mid-sentence. The
other strings a customer can see are literals in this file, authored here, reviewable
here. That division is why `agent_turn` returns `escalation` as a contract value rather
than letting the flow read the model's prose: a flow that branched on what the model
*said* would be routing on the one part of the system with no schema.

**Flow logging is turned off in the first action.** Not an oversight and not a cost
decision -- with logging enabled, Connect writes each block's input and output to
CloudWatch Logs, and this flow's blocks carry the customer's own words in
`$.Lex.SessionAttributes` and the model's reply in `$.External.say`. That would place a
copy of the conversation in a log group whose retention has nothing to do with the
75-minute TTL that `orchestrator/store.py` argues for, and it would do it by default.
Debugging is done from the Lambda's own logs, which log lengths and names rather than
values. `docs/connect.md` records how to turn it on for a single test contact and why
that should not be left on.

**One deliberate gap, stated rather than hidden.** There is no disconnect flow, so
nothing calls `store.forget()` when the customer closes the tab: contact state expires
by TTL instead of being deleted. Adding one means a second flow of type
`CONTACT_FLOW_DISCONNECT` and a fourth Lambda, which is real work rather than a
forgotten line. See `docs/connect.md`.
"""

import json

from botocore.exceptions import ClientError

from connect.config import (
    FLOW_DESCRIPTION,
    FLOW_NAME,
    USER_TEXT_ATTRIBUTE,
)
from connect.lexbot import FALLBACK_INTENT, LEX_TIMEOUT_SECONDS
from load import aws

FLOW_VERSION = "2019-10-30"
FLOW_TYPE = "CONTACT_FLOW"

# Connect's own ceiling on a synchronous flow-block invocation: "must be greater than 0,
# no larger than 8". The flow's number and the function's `Timeout` are the same 8 for
# the reason `connect/functions.py` sets out at length -- a function that outlives the
# block it was invoked from gets a retry running beside it.
INVOCATION_TIME_LIMIT = "8"

# The reply the Lambda produces, as the flow reads it. `STRING_MAP` rather than `JSON`
# because `_flatten` in the handler already guarantees a flat map of strings, and asking
# Connect to validate that is free.
RESPONSE_TYPE = "STRING_MAP"

# The only model-authored string that reaches a customer, as a JSONPath. Named once
# because `validate()` checks which actions carry it, and a check that re-spelled the
# path would pass while the flow said something else.
SAY = "$.External.say"

# The two actions permitted to carry it, sorted. Both branches of `check_escalation`:
# `collect_reply` when the conversation continues, `say_final` when it does not.
SPEAKERS = ["collect_reply", "say_final"]

# `escalation` has three values; this is the only one that routes. See
# `ESCALATION_REQUIRED` in the handler, and note that the comparison is case-sensitive --
# the "Check contact attributes" reference says so plainly ("this block doesn't support
# case-insensitive pattern matching"), which is why `_flatten` lowercases in Python
# rather than leaving a bool to be stringified as "True".
ESCALATION_REQUIRED = "required"


# -- what the customer reads when the model is not speaking -------------------------
#
# Every one of these is a literal. A generated apology would be the model explaining its
# own failure, which is the moment it is least able to.

GREETING = (
    "Hi, you're chatting with Northwind's automated assistant. "
    "Ask me about an order, a return, or a shipping policy and I'll do my best. "
    "I'll pass you to a colleague if I can't help."
)

# Said when Lex matched the placeholder intent, i.e. when the transcriber never ran.
# Phrased as a request to rephrase rather than as an error, because from the customer's
# side that is exactly what it is. It is the prompt on `collect_retry` rather than a
# message of its own, so asking the customer to rephrase and listening for the rephrasing
# are the same block -- there is no state in which they have been asked and nothing is
# waiting for the answer.
NOT_UNDERSTOOD = "Sorry, I didn't catch that. Could you say it another way?"

# The Lambda failed, timed out, or returned something the flow rejected. The customer is
# told a person is coming, not what broke.
TECHNICAL_APOLOGY = "Sorry, something went wrong on my side. Let me find you a colleague."

HANDOFF = "Connecting you to a colleague now. Thanks for waiting."

QUEUE_FULL = (
    "Everyone's busy right now, so I can't put you through. "
    "Please start a new chat in a few minutes and we'll pick this up."
)

TIMEOUT_GOODBYE = (
    "I haven't heard from you for a while, so I'll close this chat. "
    "Start a new one any time."
)


def _message(identifier: str, text: str, *, then: str, on_error: str | None = None) -> dict:
    """A MessageParticipant action. `Text` only -- `SSML` and `PromptId` are voice-only.

    Every message block gets an explicit `NoMatchingError`. The failure it catches is a
    participant who has already left, and without the branch the flow ends there, which
    looks in the logs like the contact completing normally.
    """
    return {
        "Identifier": identifier,
        "Type": "MessageParticipant",
        "Parameters": {"Text": text},
        "Transitions": {
            "NextAction": then,
            "Errors": [{"ErrorType": "NoMatchingError", "NextAction": on_error or then}],
            "Conditions": [],
        },
    }


def _collect(identifier: str, text: str, *, lex_alias_arn: str) -> dict:
    """One `ConnectParticipantWithLexBot` block: say `text`, then wait for a reply.

    Three of these exist and they differ only in `text`. They are not folded into one
    because a Connect flow has no way to say "speak whatever brought you here" -- the
    prompt is a property of the block, so a block per prompt is the only factoring
    available, and the alternative is a single block with a literal that repeats.

    `LexInitializationData` is absent from all three, and that one is not a preference.
    Its `InitialMessage` resolves to `$.Media.InitialMessage`, and the reference is
    explicit: "if the initial message attribute is not included as part of the contact,
    it will result in the Get customer input block taking the error branch." Setting the
    key at all breaks the block for every contact that `chat_start` did not give an
    initial message to.
    """
    return {
        "Identifier": identifier,
        "Type": "ConnectParticipantWithLexBot",
        "Parameters": {
            "Text": text,
            "LexV2Bot": {"AliasArn": lex_alias_arn},
            # Blanked on every iteration. The transcriber overwrites it with the new
            # message, so this only matters when the transcriber did *not* run: the value
            # the flow reads is then empty rather than last turn's question, and
            # `agent_turn` fails closed on empty `user_text` instead of confidently
            # re-answering something the customer already got an answer to.
            # `check_intent` should catch that case first; this is the backstop for when
            # it does not.
            "LexSessionAttributes": {USER_TEXT_ATTRIBUTE: ""},
            "LexTimeoutSeconds": {"Text": str(LEX_TIMEOUT_SECONDS)},
        },
        "Transitions": {
            "NextAction": "check_intent",
            "Errors": [
                # The customer stopped typing. Closing the contact is the kind thing and
                # the cheap thing: an abandoned chat holds a Lex session, a DynamoDB item
                # and a contact for the full 60 minutes otherwise.
                {"ErrorType": "InputTimeLimitExceeded", "NextAction": "timeout_goodbye"},
                {"ErrorType": "NoMatchingError", "NextAction": "apologise"},
                # This flow defines no intent conditions on the Lex block itself -- the
                # branch is made explicitly in `check_intent`, one action later, where the
                # operator and the operand are visible. So NoMatchingCondition is not an
                # error case here; it is the ordinary path, pointed at the same place as
                # NextAction.
                {"ErrorType": "NoMatchingCondition", "NextAction": "check_intent"},
            ],
            "Conditions": [],
        },
    }


def _actions(*, lambda_arn: str, lex_alias_arn: str, queue_arn: str) -> list[dict]:
    """The whole flow. Identifiers are words rather than UUIDs, deliberately.

    The console generates `Get Customer Input-ygqIfPM1n2`; the reference permits any
    string up to 50 characters. This flow is reviewed as source, and a transition to
    `collect_reply` is legible in a way that a transition to a random suffix is not.
    """
    return [
        {
            # First, before anything the customer can influence. A flow that turned
            # logging off half way through would already have logged the greeting -- and
            # more to the point, would have logged whatever came before it.
            "Identifier": "logging",
            "Type": "UpdateFlowLoggingBehavior",
            "Parameters": {"FlowLoggingBehavior": "Disabled"},
            "Transitions": {"NextAction": "collect_opening", "Errors": [], "Conditions": []},
        },
        # The three ways into `check_intent`. Entering the loop, going round it after Lex
        # mishandled a message, and going round it after the model answered.
        _collect("collect_opening", GREETING, lex_alias_arn=lex_alias_arn),
        _collect("collect_retry", NOT_UNDERSTOOD, lex_alias_arn=lex_alias_arn),
        _collect("collect_reply", SAY, lex_alias_arn=lex_alias_arn),
        {
            # The bot is built so this always matches: `AMAZON.FallbackIntent` is the
            # destination and the placeholder intent is unmatchable by construction (see
            # `connect/lexbot.py`). The check is here anyway because "always" depends on
            # a confidence threshold and an utterance list, and if either is edited the
            # failure without this block is silent -- a stale or empty message sent to
            # the model as though the customer had typed it.
            "Identifier": "check_intent",
            "Type": "Compare",
            "Parameters": {"ComparisonValue": "$.Lex.IntentName"},
            "Transitions": {
                "NextAction": "collect_retry",
                "Errors": [
                    {"ErrorType": "NoMatchingCondition", "NextAction": "collect_retry"}
                ],
                "Conditions": [
                    {
                        "NextAction": "invoke",
                        "Condition": {"Operator": "Equals", "Operands": [FALLBACK_INTENT]},
                    }
                ],
            },
        },
        {
            "Identifier": "invoke",
            "Type": "InvokeLambdaFunction",
            "Parameters": {
                "LambdaFunctionARN": lambda_arn,
                "InvocationTimeLimitSeconds": INVOCATION_TIME_LIMIT,
                "InvocationType": "SYNCHRONOUS",
                # The only thing the flow tells the Lambda. Everything else the handler
                # uses -- the contact id, the channel, the verified selectors -- arrives
                # in `ContactData`, where `_asserted()` can tell which fields Connect
                # populated and which a caller did. Passing the selectors through here
                # would launder them into parameters that look identical to this one.
                "LambdaInvocationAttributes": {
                    "user_text": f"$.Lex.SessionAttributes.{USER_TEXT_ATTRIBUTE}"
                },
                "ResponseValidation": {"ResponseType": RESPONSE_TYPE},
            },
            "Transitions": {
                "NextAction": "check_escalation",
                # Covers the timeout, an unhandled exception, and a response the
                # validator rejected. Connect retries the invocation up to three times
                # before this branch is taken, which is worth knowing when reading the
                # Lambda's logs: three near-identical invocations is one customer message.
                "Errors": [{"ErrorType": "NoMatchingError", "NextAction": "apologise"}],
                "Conditions": [],
            },
        },
        {
            # The branch that decides *how* the model's reply is delivered, not whether.
            # Both destinations say `$.External.say`; they differ in what happens next.
            # `$.External.say` is never empty -- `_flatten` substitutes `NO_REPLY` rather
            # than passing "" through, because a block with empty text takes its error
            # branch, and the customer would see the technical apology for a turn that
            # actually succeeded.
            "Identifier": "check_escalation",
            "Type": "Compare",
            "Parameters": {"ComparisonValue": "$.External.escalation"},
            "Transitions": {
                # `none` and `offered` both land here: keep listening. `offered` means the
                # agent said it could not help and offered a person -- the customer has
                # not accepted yet, and routing them now would take the choice away from
                # someone who might have wanted to ask something else.
                "NextAction": "collect_reply",
                "Errors": [
                    {"ErrorType": "NoMatchingCondition", "NextAction": "collect_reply"}
                ],
                "Conditions": [
                    {
                        "NextAction": "say_final",
                        "Condition": {
                            "Operator": "Equals",
                            "Operands": [ESCALATION_REQUIRED],
                        },
                    }
                ],
            },
        },
        # The escalation branch's copy of the model's reply. It exists because this turn
        # leaves the loop: `collect_reply` will never run, so without this block the last
        # thing the model wrote -- usually the sentence explaining *why* a person is
        # needed -- is computed, paid for, and thrown away, and the customer goes from
        # their own question straight to `HANDOFF`.
        _message("say_final", SAY, then="set_queue", on_error="disconnect"),
        {
            # `UpdateContactTargetQueue` sets the target; `TransferContactToQueue` acts on
            # it. Two actions rather than one because the target is also what an
            # `UpdateContactTargetQueue` failure leaves untouched -- if the queue is gone,
            # the flow finds out here, before it has told the customer it is transferring
            # them.
            "Identifier": "set_queue",
            "Type": "UpdateContactTargetQueue",
            "Parameters": {"QueueId": queue_arn},
            "Transitions": {
                "NextAction": "handoff",
                "Errors": [{"ErrorType": "NoMatchingError", "NextAction": "queue_full"}],
                "Conditions": [],
            },
        },
        _message("handoff", HANDOFF, then="transfer"),
        {
            "Identifier": "transfer",
            "Type": "TransferContactToQueue",
            "Parameters": {},
            "Transitions": {
                # On success the contact leaves this flow for the queue and `disconnect`
                # is not reached. It is named anyway: the reference does not promise that
                # the success transition is unused, and an action with no NextAction is a
                # dead end if it ever is.
                "NextAction": "disconnect",
                "Errors": [
                    {"ErrorType": "QueueAtCapacity", "NextAction": "queue_full"},
                    {"ErrorType": "NoMatchingError", "NextAction": "queue_full"},
                ],
                "Conditions": [],
            },
        },
        # Out of the loop. A Lambda that failed will probably fail again, so retrying the
        # turn would spend the customer's time proving it; escalating is the honest move.
        _message("apologise", TECHNICAL_APOLOGY, then="set_queue", on_error="disconnect"),
        _message("queue_full", QUEUE_FULL, then="disconnect", on_error="disconnect"),
        _message("timeout_goodbye", TIMEOUT_GOODBYE, then="disconnect", on_error="disconnect"),
        {
            "Identifier": "disconnect",
            "Type": "DisconnectParticipant",
            "Parameters": {},
            "Transitions": {},
        },
    ]


def content(*, lambda_arn: str, lex_alias_arn: str, queue_arn: str) -> str:
    """The flow as Connect wants it: a JSON string, not an object.

    No `Metadata`. It is optional, and it holds the console's canvas coordinates --
    generated content that would be committed, diffed and merged as though it meant
    something. The cost is real and worth naming: opened in the flow designer this flow
    renders as a pile of unpositioned blocks. It is authored and reviewed here.
    """
    flow = {
        "Version": FLOW_VERSION,
        "StartAction": "logging",
        "Actions": _actions(
            lambda_arn=lambda_arn, lex_alias_arn=lex_alias_arn, queue_arn=queue_arn
        ),
    }
    return json.dumps(flow, indent=2)


def validate(document: str) -> None:
    """Invariants worth failing the deploy for, checked before Connect sees it.

    Connect validates the schema itself and rejects an unknown action type or a dangling
    transition. These are things it would happily accept:

    * an unreachable action -- a typo in a `NextAction` that points at a real block, so
      the graph is valid and one branch is simply never taken;
    * an action other than the two named speakers sending model output, which is the
      property the module docstring claims and nothing else enforces;
    * flow logging not disabled first.

    The last check is the one exception -- Connect *does* reject an input block with
    nothing to say, and it is checked here anyway because the reference says the property
    is optional, so the next person to read the reference and delete a prompt should find
    out in `make test` rather than three minutes into a deploy.
    """
    flow = json.loads(document)
    actions = {a["Identifier"]: a for a in flow["Actions"]}

    targets = {flow["StartAction"]}
    for action in flow["Actions"]:
        transitions = action.get("Transitions") or {}
        if transitions.get("NextAction"):
            targets.add(transitions["NextAction"])
        for error in transitions.get("Errors") or []:
            targets.add(error["NextAction"])
        for condition in transitions.get("Conditions") or []:
            targets.add(condition["NextAction"])

    dangling = targets - set(actions)
    if dangling:
        raise ValueError(f"transitions point at actions that do not exist: {sorted(dangling)}")

    unreachable = set(actions) - targets
    if unreachable:
        raise ValueError(f"actions nothing transitions to: {sorted(unreachable)}")

    speakers = sorted(
        identifier
        for identifier, action in actions.items()
        if str((action.get("Parameters") or {}).get("Text", "")).startswith("$.External.")
    )
    if speakers != SPEAKERS:
        raise ValueError(f"only {SPEAKERS} may send Lambda output, found {speakers}")

    for identifier, action in actions.items():
        if action["Type"] != "ConnectParticipantWithLexBot":
            continue
        parameters = action.get("Parameters") or {}
        if not any(
            parameters.get(key) for key in ("Text", "SSML", "PromptId", "Media")
        ):
            raise ValueError(f"{identifier} collects input without a prompt")

    start = actions[flow["StartAction"]]
    if start["Type"] != "UpdateFlowLoggingBehavior" or (
        start["Parameters"]["FlowLoggingBehavior"] != "Disabled"
    ):
        raise ValueError("the first action must disable flow logging")


def find_flow(instance_id: str, name: str = FLOW_NAME) -> str | None:
    client = aws.client("connect")
    for page in client.get_paginator("list_contact_flows").paginate(
        InstanceId=instance_id, ContactFlowTypes=[FLOW_TYPE]
    ):
        for summary in page["ContactFlowSummaryList"]:
            if summary["Name"] == name:
                return summary["Id"]
    return None


def ensure(
    instance_id: str, *, lambda_arn: str, lex_alias_arn: str, queue_arn: str
) -> tuple[str, str]:
    """Create or update the flow. Returns `(flow_id, state)`.

    `UpdateContactFlowContent` on an existing flow rather than delete-and-recreate: the
    flow id is what `chat_start` holds in its environment, so recreating it would leave
    the deployed Lambda pointing at a flow that no longer exists until the next
    `make connect` -- and `make connect` is what would have deleted it.
    """
    document = content(
        lambda_arn=lambda_arn, lex_alias_arn=lex_alias_arn, queue_arn=queue_arn
    )
    validate(document)

    client = aws.client("connect")
    flow_id = find_flow(instance_id)
    if flow_id:
        client.update_contact_flow_content(
            InstanceId=instance_id, ContactFlowId=flow_id, Content=document
        )
        client.update_contact_flow_metadata(
            InstanceId=instance_id,
            ContactFlowId=flow_id,
            Description=FLOW_DESCRIPTION,
            ContactFlowState="ACTIVE",
        )
        state = "updated"
    else:
        try:
            flow_id = client.create_contact_flow(
                InstanceId=instance_id,
                Name=FLOW_NAME,
                Type=FLOW_TYPE,
                Description=FLOW_DESCRIPTION,
                Content=document,
                Tags={"project": "northwind-connect-ai", "purpose": "lab"},
            )["ContactFlowId"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "InvalidContactFlowException":
                # Connect returns the specific problems in `problems`, and they are the
                # only useful thing about this exception. Surfaced rather than swallowed
                # because the default message is "The contact flow is not valid" and
                # nothing else.
                problems = exc.response.get("problems") or exc.response["Error"].get("Message")
                raise RuntimeError(f"Connect rejected the flow: {problems}") from exc
            raise
        state = "created"

    print(f"  contact flow {FLOW_NAME}: {state} ({flow_id})")
    return flow_id, state


def delete(instance_id: str, flow_id: str) -> None:
    client = aws.client("connect")
    try:
        client.delete_contact_flow(InstanceId=instance_id, ContactFlowId=flow_id)
        print(f"  deleted contact flow {flow_id}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
