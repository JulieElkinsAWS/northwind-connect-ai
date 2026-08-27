"""Build the Lex bot, idempotently. It is configured to understand nothing.

This module is the strangest thing in the project and the comment is the artifact. Every
other Lex bot ever built was tuned to recognise intents. This one is tuned so that no
intent is ever recognised, because the only thing it is for is carrying a string from a
chat window into a Connect flow -- a hop that exists because
`GetParticipantInput` is voice-only and the flow cannot see `inputTranscript`.

Three settings do that work, and each looks like a mistake in isolation:

* `nluIntentConfidenceThreshold` is raised to 0.90, not lowered. The fallback intent is
  the destination, so the bar for anything else winning is set high.
* the one custom intent has a sample utterance no human types. It exists because Lex
  refuses to build a locale with no intent, and it must never match.
* the fallback intent gets a fulfillment code hook and no closing response, so Lex
  invokes the Lambda and then says nothing at all.

**The bot version is immutable and the alias is what moves.** `DRAFT` is edited, built,
then frozen into a numbered version; the alias points at the version. This is Lex's
model rather than a choice here, but it has a consequence worth stating: re-running
`make connect` after changing the transcribe Lambda does *not* need a new bot version,
because the Lambda ARN lives on the alias. Changing an intent does.
"""

import time

from botocore.exceptions import ClientError

from connect.config import (
    LEX_BOT_ALIAS,
    LEX_BOT_NAME,
    LEX_CONFIDENCE_THRESHOLD,
    LEX_LOCALE,
    LEX_UNUSED_INTENT,
    LEX_UNUSED_UTTERANCE,
)
from load import aws

FALLBACK_INTENT = "FallbackIntent"

# Lex V2's only code hook interface version.
CODE_HOOK_VERSION = "1.0"

# Five minutes. A chat contact runs for 60 (see `CHAT_DURATION_MINUTES`), so this is
# not the contact's lifetime -- it is how long Lex holds the session between messages,
# and the flow re-enters the Lex block on every turn anyway. Long enough that a customer
# reading a policy answer does not lose the session; short enough that Lex is not
# holding session attributes for an abandoned chat.
IDLE_SESSION_TTL = 300

# How long the flow waits for the customer to type before the Lex block takes its
# InputTimeLimitExceeded branch. Ten minutes: the branch means "they left", and treating
# a customer who took five minutes to find their order number as having left is a worse
# error than holding a contact open.
LEX_TIMEOUT_SECONDS = 600

POLL_SECONDS = 5
POLL_LIMIT = 60

SERVICE_LINKED_ROLE = "AWSServiceRoleForLexV2Bots"

TAGS = {"project": "northwind-connect-ai", "purpose": "lab"}


def _models():
    return aws.client("lexv2-models")


def ensure_service_linked_role() -> str:
    """The role Lex assumes. Service-linked rather than hand-written, deliberately.

    `kb/iam.py` writes its own policy because the knowledge base role reaches the Data
    API and the policy is the security control. Nothing analogous is true here: this bot
    has no fulfillment permissions of its own -- it invokes the Lambda through a
    resource policy on the *function*, not through this role -- so a bespoke role would
    be a hand-written copy of an AWS-managed one with more ways to be wrong.
    """
    iam = aws.client("iam")
    account = aws.client("sts").get_caller_identity()["Account"]
    arn = f"arn:aws:iam::{account}:role/aws-service-role/lexv2.amazonaws.com/{SERVICE_LINKED_ROLE}"
    try:
        iam.create_service_linked_role(AWSServiceName="lexv2.amazonaws.com")
        print(f"  created service-linked role {SERVICE_LINKED_ROLE}")
        # Same eventual-consistency wait as everywhere else IAM meets a create call.
        time.sleep(10)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("InvalidInput", "InvalidInputException"):
            raise
    return arn


def pages(operation: str, key: str, **kwargs):
    """Yield every item from a `lexv2-models` list call, paging by hand.

    **None of this service's list operations has a botocore paginator.** Not `ListBots`,
    `ListIntents`, `ListBotLocales`, `ListBotAliases` or `ListBotVersions` --
    `client.get_paginator("list_bots")` raises `OperationNotPageableError`. They all take
    `nextToken` and return one, so the paging is ordinary; it is only the convenience
    wrapper that is missing.

    Worth a named helper rather than five inline `while` loops, because the failure mode
    is asymmetric. Forgetting `nextToken` on `ListBots` in a lab with one bot works
    perfectly and keeps working until somebody's account has more than the default page
    of them, at which point `find_bot` returns None and `ensure_bot` cheerfully creates a
    second bot with a duplicate name. Exported rather than private so
    `tools/probe_connect.py` uses the same loop instead of writing its own.
    """
    client = _models()
    token = None
    while True:
        response = getattr(client, operation)(**kwargs, **({"nextToken": token} if token else {}))
        yield from response.get(key) or []
        token = response.get("nextToken")
        if not token:
            return


def find_bot(name: str = LEX_BOT_NAME) -> str | None:
    for summary in pages(
        "list_bots",
        "botSummaries",
        filters=[{"name": "BotName", "values": [name], "operator": "EQ"}],
    ):
        if summary["botName"] == name:
            return summary["botId"]
    return None


def ensure_bot(role_arn: str) -> tuple[str, str]:
    """Return `(bot_id, state)`. `dataPrivacy.childDirected` is a required assertion.

    False, and it is not a formality: COPPA compliance is a statement about the
    deployment, and a lab handling synthetic data still has to answer it because Lex
    will not create a bot until somebody does.
    """
    existing = find_bot()
    if existing:
        return existing, "reused"
    created = _models().create_bot(
        botName=LEX_BOT_NAME,
        description="Carries a chat message into a Connect flow. Not an NLU component.",
        roleArn=role_arn,
        dataPrivacy={"childDirected": False},
        idleSessionTTLInSeconds=IDLE_SESSION_TTL,
        botTags=TAGS,
        testBotAliasTags=TAGS,
    )
    bot_id = created["botId"]
    _wait_bot(bot_id, "Available")
    return bot_id, "created"


def not_yet(call, **kwargs) -> dict | None:
    """Run a `Describe*`, returning None if the resource does not exist *yet*.

    Every create call in this module is followed by a poll on a describe, and Lex admits
    a freshly created resource into its describes a beat after handing back its id. So a
    `ResourceNotFoundException` inside a poll loop means "not yet", not "wrong id" -- the
    id came from the create response two lines earlier.

    Only correct inside such a loop, which is why it takes the call rather than wrapping
    the client: outside one, a 404 is a real answer and swallowing it would turn a missing
    bot into a silent None.
    """
    try:
        return call(**kwargs)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("ResourceNotFoundException", "NotFoundException"):
            raise
        return None


def _wait_bot(bot_id: str, target: str) -> None:
    client = _models()
    for _ in range(POLL_LIMIT):
        described = not_yet(client.describe_bot, botId=bot_id)
        if described is not None:
            status = described["botStatus"]
            if status == target:
                return
            if status == "Failed":
                raise RuntimeError(f"bot {bot_id} is Failed")
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"bot {bot_id} did not reach {target}")


def ensure_locale(bot_id: str) -> str:
    """Create or update the DRAFT locale. Returns 'created' or 'updated'.

    `voiceSettings` is omitted -- there is no voice channel, and a bot with no voice is
    one less thing for `make connect-teardown` to reason about.
    """
    client = _models()
    try:
        client.describe_bot_locale(botId=bot_id, botVersion="DRAFT", localeId=LEX_LOCALE)
        client.update_bot_locale(
            botId=bot_id,
            botVersion="DRAFT",
            localeId=LEX_LOCALE,
            nluIntentConfidenceThreshold=LEX_CONFIDENCE_THRESHOLD,
            description="Deliberately untuned. Everything is meant to reach the fallback.",
        )
        state = "updated"
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        client.create_bot_locale(
            botId=bot_id,
            botVersion="DRAFT",
            localeId=LEX_LOCALE,
            nluIntentConfidenceThreshold=LEX_CONFIDENCE_THRESHOLD,
            description="Deliberately untuned. Everything is meant to reach the fallback.",
        )
        state = "created"
    _wait_locale(bot_id, ("NotBuilt", "Built", "ReadyExpressTesting"))
    return state


def _wait_locale(bot_id: str, targets: tuple[str, ...]) -> str:
    client = _models()
    for _ in range(POLL_LIMIT):
        locale = not_yet(
            client.describe_bot_locale, botId=bot_id, botVersion="DRAFT", localeId=LEX_LOCALE
        )
        if locale is not None:
            status = locale["botLocaleStatus"]
            if status in targets:
                return status
            if status == "Failed":
                raise RuntimeError(f"locale failed: {locale.get('failureReasons')}")
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"locale did not reach any of {targets}")


def _intents(bot_id: str) -> dict[str, str]:
    return {
        summary["intentName"]: summary["intentId"]
        for summary in pages(
            "list_intents",
            "intentSummaries",
            botId=bot_id,
            botVersion="DRAFT",
            localeId=LEX_LOCALE,
        )
    }


def ensure_placeholder_intent(bot_id: str) -> None:
    """The intent that exists so Lex will build, and must never match.

    Lex refuses to build a locale with no intent carrying a sample utterance. This is
    that intent. If a customer ever matched it the flow would branch on an intent name
    the fallback hook never saw, and the turn would run with no `user_text` -- which
    `agent_turn` raises `FlowConfigurationError` for rather than answering emptily. So
    the utterance is deliberately unpronounceable and the confidence threshold is
    deliberately high; two independent reasons it cannot win.
    """
    client = _models()
    existing = _intents(bot_id)
    payload = {
        "botId": bot_id,
        "botVersion": "DRAFT",
        "localeId": LEX_LOCALE,
        "intentName": LEX_UNUSED_INTENT,
        "description": "Required by Lex. Must never match. See connect/lexbot.py.",
        "sampleUtterances": [{"utterance": LEX_UNUSED_UTTERANCE}],
    }
    if LEX_UNUSED_INTENT in existing:
        client.update_intent(intentId=existing[LEX_UNUSED_INTENT], **payload)
    else:
        client.create_intent(**payload)


def ensure_fallback_hook(bot_id: str) -> None:
    """Turn on the fulfillment code hook for `AMAZON.FallbackIntent`.

    Created rather than looked up? No -- Lex adds the fallback intent automatically when
    a locale is created, so this updates it. That asymmetry is worth naming because the
    obvious `create_intent(parentIntentSignature="AMAZON.FallbackIntent")` fails with a
    conflict on a fresh bot and reads like a permissions problem.

    `enabled` and `active` are both set. They are not redundant: `enabled` lets the hook
    run at all, `active` says invoke it *at this point in the conversation*. With only
    `enabled`, Lex behaves as though the hook returned successfully and the transcript is
    silently dropped -- a failure with no error anywhere, which is the worst kind.

    No utterances, no slots, no confirmation prompt: the reference forbids all three on a
    fallback intent, so the only thing configurable here is fulfillment, which happens to
    be the only thing wanted.
    """
    client = _models()
    intent_id = _intents(bot_id).get(FALLBACK_INTENT)
    if intent_id is None:
        raise RuntimeError(
            f"{FALLBACK_INTENT} is missing from {bot_id}. Lex creates it with the locale, "
            "so this means the locale was created by something else or deleted."
        )
    client.update_intent(
        intentId=intent_id,
        intentName=FALLBACK_INTENT,
        botId=bot_id,
        botVersion="DRAFT",
        localeId=LEX_LOCALE,
        parentIntentSignature="AMAZON.FallbackIntent",
        description="Every customer message lands here. The hook copies it to a session attribute.",
        fulfillmentCodeHook={"enabled": True, "active": True},
    )


def build(bot_id: str) -> None:
    _models().build_bot_locale(botId=bot_id, botVersion="DRAFT", localeId=LEX_LOCALE)
    _wait_locale(bot_id, ("Built",))


def create_version(bot_id: str) -> str:
    """Freeze DRAFT into a numbered version. Returns the version.

    A new version on every `make connect` rather than reusing the last one. Lex versions
    are immutable and cost nothing, and the alternative -- deciding whether the DRAFT has
    changed enough to warrant one -- is a comparison this module would get wrong.

    `CreateBotVersion` returns a version number that `DescribeBotVersion` does not yet
    admit exists -- `ResourceNotFoundException`, "Failed to retrieve resource since it
    does not exist", for the first few seconds. So a 404 *during* the poll is treated as
    "not yet" rather than as fatal, which is the opposite of the usual reading and is only
    safe because the id being polled was just handed to us by the create call.

    It is bounded rather than tolerated forever. `seen` records whether the version ever
    materialised, so exhausting the loop reports which of the two failures happened: a
    version that never appeared at all, or one that appeared and never left `Creating`.
    Collapsing those into one timeout message would throw away the only clue.
    """
    client = _models()
    created = client.create_bot_version(
        botId=bot_id, botVersionLocaleSpecification={LEX_LOCALE: {"sourceBotVersion": "DRAFT"}}
    )
    version = created["botVersion"]
    seen = False
    for _ in range(POLL_LIMIT):
        described = not_yet(client.describe_bot_version, botId=bot_id, botVersion=version)
        if described is not None:
            seen = True
            status = described["botStatus"]
            if status == "Available":
                return version
            if status == "Failed":
                raise RuntimeError(f"bot version {version} failed")
        time.sleep(POLL_SECONDS)
    raise RuntimeError(
        f"bot version {version} "
        + ("never became Available" if seen else "never appeared in DescribeBotVersion")
    )


def _find_alias(bot_id: str) -> str | None:
    for summary in pages("list_bot_aliases", "botAliasSummaries", botId=bot_id):
        if summary["botAliasName"] == LEX_BOT_ALIAS:
            return summary["botAliasId"]
    return None


def ensure_alias(bot_id: str, version: str, lambda_arn: str) -> tuple[str, str]:
    """Point the alias at `version` with the transcribe Lambda attached.

    Returns `(alias_id, state)`. The Lambda ARN belongs to the *alias*, not the intent,
    which is why redeploying the function's code needs nothing here.

    `conversationLogSettings` is deliberately absent. Lex text logs would write every
    customer utterance to CloudWatch Logs, under that log group's retention rather than
    the 75-minute TTL `orchestrator/store.py` argues for -- so enabling them would move
    the customer's own words into a system with a different retention policy, in order
    to debug a component whose only job is to copy a string.
    """
    client = _models()
    settings = {
        LEX_LOCALE: {
            "enabled": True,
            "codeHookSpecification": {
                "lambdaCodeHook": {
                    "lambdaARN": lambda_arn,
                    "codeHookInterfaceVersion": CODE_HOOK_VERSION,
                }
            },
        }
    }
    alias_id = _find_alias(bot_id)
    if alias_id:
        client.update_bot_alias(
            botId=bot_id,
            botAliasId=alias_id,
            botAliasName=LEX_BOT_ALIAS,
            botVersion=version,
            botAliasLocaleSettings=settings,
            sentimentAnalysisSettings={"detectSentiment": False},
        )
        state = "updated"
    else:
        alias_id = client.create_bot_alias(
            botAliasName=LEX_BOT_ALIAS,
            botId=bot_id,
            botVersion=version,
            botAliasLocaleSettings=settings,
            description="What the Connect flow points at.",
            # Comprehend on every customer message, billed per message, to produce a
            # score nothing in this project reads. The flow branches on `escalation`,
            # which comes from the tool contract.
            sentimentAnalysisSettings={"detectSentiment": False},
            tags=TAGS,
        )["botAliasId"]
        state = "created"

    for _ in range(POLL_LIMIT):
        status = client.describe_bot_alias(botId=bot_id, botAliasId=alias_id)["botAliasStatus"]
        if status == "Available":
            return alias_id, state
        if status == "Failed":
            raise RuntimeError(f"bot alias {alias_id} failed")
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"bot alias {alias_id} did not become Available")


def alias_arn(bot_id: str, alias_id: str) -> str:
    account = aws.client("sts").get_caller_identity()["Account"]
    return f"arn:aws:lex:{aws.REGION}:{account}:bot-alias/{bot_id}/{alias_id}"


def allow_lex_to_invoke(function_arn: str, bot_alias_arn: str) -> None:
    """The resource policy Lex needs on the transcribe function.

    Scoped to this alias. Without a `SourceArn` the grant reads "any Lex bot in any
    account may invoke this", and the function's whole input is a customer utterance
    that it writes into a session attribute -- so a wider grant would let an unrelated
    bot put text into a map this flow reads.
    """
    try:
        aws.client("lambda").add_permission(
            FunctionName=function_arn,
            StatementId="northwind-lex-invoke",
            Action="lambda:InvokeFunction",
            Principal="lexv2.amazonaws.com",
            SourceArn=bot_alias_arn,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceConflictException":
            raise


def associate_with_connect(instance_id: str, bot_alias_arn: str) -> str:
    """`AssociateBot`, idempotently. Returns 'associated' or 'already'.

    Required in addition to naming the alias in the flow. A flow that references an
    unassociated bot fails at run time, not at `CreateContactFlow` time -- so the flow
    validates, deploys, and then breaks on the first customer message.
    """
    client = aws.client("connect")
    try:
        client.associate_bot(InstanceId=instance_id, LexV2Bot={"AliasArn": bot_alias_arn})
        return "associated"
    except ClientError as exc:
        if exc.response["Error"]["Code"] in (
            "ResourceConflictException",
            "DuplicateResourceException",
        ):
            return "already"
        raise


def disassociate_from_connect(instance_id: str, bot_alias_arn: str) -> None:
    client = aws.client("connect")
    try:
        client.disassociate_bot(InstanceId=instance_id, LexV2Bot={"AliasArn": bot_alias_arn})
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise


def ensure(*, instance_id: str, transcribe_arn: str) -> dict:
    """The whole bot, in order, from nothing. Returns ids for `.env.connect`."""
    role_arn = ensure_service_linked_role()
    bot_id, bot_state = ensure_bot(role_arn)
    print(f"  lex bot {LEX_BOT_NAME}: {bot_state} ({bot_id})")
    ensure_locale(bot_id)
    ensure_placeholder_intent(bot_id)
    ensure_fallback_hook(bot_id)
    build(bot_id)
    version = create_version(bot_id)
    alias_id, alias_state = ensure_alias(bot_id, version, transcribe_arn)
    arn = alias_arn(bot_id, alias_id)
    allow_lex_to_invoke(transcribe_arn, arn)
    print(f"  lex alias {LEX_BOT_ALIAS}: {alias_state} -> version {version}")
    print(f"  connect association: {associate_with_connect(instance_id, arn)}")
    return {"bot_id": bot_id, "alias_id": alias_id, "alias_arn": arn, "version": version}


def delete(bot_id: str) -> None:
    """`skipResourceInUseCheck` is not set. If Connect still references the alias the
    delete should fail loudly rather than leave a flow pointing at nothing."""
    try:
        _models().delete_bot(botId=bot_id)
        print(f"  deleted lex bot {bot_id}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
