"""`make connect-status` — what is actually deployed, read from AWS rather than `.env`.

Everything here comes from a describe call. `.env.connect` is used only to find things
by id where a list call would be ambiguous, and where a name lookup exists it is
preferred -- the point of a status command is to disagree with the local file when the
local file is stale.

Four checks earn their place by having failed, or being able to fail, silently:

* **the Lambda timeouts.** 8 seconds on `agent_turn` is load-bearing (see
  `connect/functions.py`) and a console edit to "fix a timeout" would raise it, turning a
  clean abandonment into a duplicated model call. Printed so it can be seen at a glance.
* **flow logging.** Printed from the flow content, because it is the one privacy-relevant
  setting a person can change in the designer in two clicks.
* **who holds `connect:StartChatContact`.** The whole trust model is that exactly one
  role does. This enumerates the account's own answer rather than trusting the claim.
* **Aurora's capacity.** `MinCapacity: 0` means a cold resume can spend the entire
  8-second budget before the first query returns. It is the most likely cause of a
  contact that works on the second message and not the first.
"""

import json
import os
import sys

from botocore.exceptions import ClientError
from dotenv import load_dotenv

from connect import flow, lexbot
from connect.config import (
    AGENT_TURN_FUNCTION,
    AGENT_TURN_ROLE,
    CHAT_START_FUNCTION,
    CHAT_START_ROLE,
    LEX_BOT_ALIAS,
    LEX_TRANSCRIBE_FUNCTION,
    LEX_TRANSCRIBE_ROLE,
)
from connect import instance as instance_module
from load import aws

STARTCHAT = "connect:StartChatContact"


def _print_instance() -> str | None:
    found = instance_module.find_instance()
    if found is None:
        print("instance: none. Run `make connect`.")
        return None
    described = instance_module.describe(found["Id"])
    print(f"instance {described['Id']}  {described['InstanceStatus']}")
    print(f"  alias    {described.get('InstanceAlias')}")
    print(f"  channels inbound={described['InboundCallsEnabled']} outbound={described['OutboundCallsEnabled']}")
    return described["Id"]


def _print_functions() -> None:
    client = aws.client("lambda")
    print("\nfunctions")
    for name in (AGENT_TURN_FUNCTION, CHAT_START_FUNCTION, LEX_TRANSCRIBE_FUNCTION):
        try:
            config = client.get_function(FunctionName=name)["Configuration"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            print(f"  {name}: not deployed")
            continue
        note = ""
        if name == AGENT_TURN_FUNCTION and config["Timeout"] != 8:
            # Not a warning about the function failing -- it will not. A warning that the
            # retry behaviour described in `connect/functions.py` is now in play.
            note = "  <-- expected 8; Connect abandons the invoke at 8 either way"
        print(
            f"  {name}: {config['Runtime']} {config['Architectures'][0]} "
            f"timeout={config['Timeout']}s memory={config['MemorySize']}MB{note}"
        )
        print(f"    role {config['Role'].rsplit('/', 1)[-1]}")
        print(f"    last modified {config['LastModified']}")


def _print_associations(instance_id: str) -> None:
    client = aws.client("connect")
    print("\nassociations")
    functions = [
        arn
        for page in client.get_paginator("list_lambda_functions").paginate(
            InstanceId=instance_id
        )
        for arn in page["LambdaFunctions"]
    ]
    for arn in functions:
        print(f"  lambda {arn.rsplit(':', 1)[-1]}")
    if not functions:
        print("  lambda: none -- the flow cannot invoke anything")

    bots = [
        bot
        for page in client.get_paginator("list_bots").paginate(
            InstanceId=instance_id, LexVersion="V2"
        )
        for bot in page["LexBots"]
    ]
    for bot in bots:
        # A bot-alias ARN ends `.../bot-alias/<botId>/<botAliasId>`, so the last two
        # segments are one bot, not two. Labelled rather than printed as a list because
        # the unlabelled version reads as a second associated bot, which is precisely the
        # duplicate `find_bot` is written to avoid -- an alarm that fires on the healthy
        # state is worse than no alarm.
        bot_id, alias_id = bot["LexV2Bot"]["AliasArn"].rsplit("/", 2)[-2:]
        print(f"  lex    bot {bot_id} alias {alias_id}")
    if not bots:
        print("  lex: none -- the collect block fails on the first message")


def _print_flow(instance_id: str) -> None:
    print("\nflow")
    flow_id = flow.find_flow(instance_id)
    if flow_id is None:
        print("  not created")
        return
    described = aws.client("connect").describe_contact_flow(
        InstanceId=instance_id, ContactFlowId=flow_id
    )["ContactFlow"]
    print(f"  {described['Name']}  {described.get('State')}  {flow_id}")

    document = json.loads(described["Content"])
    actions = {a["Identifier"]: a for a in document["Actions"]}
    print(f"  {len(actions)} actions, start={document['StartAction']}")

    start = actions.get(document["StartAction"], {})
    behaviour = (start.get("Parameters") or {}).get("FlowLoggingBehavior")
    if behaviour == "Disabled":
        print("  flow logging Disabled (the customer's words stay out of CloudWatch)")
    else:
        print(
            f"  flow logging {behaviour or 'not set in the first action'}"
            "  <-- block inputs and outputs, including $.External.say, are being logged"
        )

    invoke = actions.get("invoke", {}).get("Parameters") or {}
    if invoke:
        print(f"  invoke: {invoke.get('InvocationTimeLimitSeconds')}s "
              f"{invoke.get('InvocationType')} "
              f"{(invoke.get('ResponseValidation') or {}).get('ResponseType')}")

    try:
        flow.validate(described["Content"])
        print("  invariants hold")
    except ValueError as exc:
        print(f"  INVARIANT BROKEN: {exc}")


def _print_lex(instance_id: str) -> None:
    print("\nlex")
    bot_id = lexbot.find_bot()
    if bot_id is None:
        print("  no bot")
        return
    models = aws.client("lexv2-models")
    bot = models.describe_bot(botId=bot_id)
    print(f"  {bot['botName']}  {bot['botStatus']}  {bot_id}")

    alias_id = lexbot._find_alias(bot_id)
    if alias_id:
        alias = models.describe_bot_alias(botId=bot_id, botAliasId=alias_id)
        print(f"  alias {LEX_BOT_ALIAS} -> version {alias.get('botVersion')} "
              f"{alias['botAliasStatus']}")
        for locale, settings in (alias.get("botAliasLocaleSettings") or {}).items():
            hook = (settings.get("codeHookSpecification") or {}).get("lambdaCodeHook") or {}
            print(f"    {locale}: enabled={settings.get('enabled')} "
                  f"hook={hook.get('lambdaARN', 'none').rsplit(':', 1)[-1]}")

    locale = models.describe_bot_locale(botId=bot_id, botVersion="DRAFT", localeId="en_US")
    print(f"  DRAFT en_US {locale['botLocaleStatus']} "
          f"threshold={locale.get('nluIntentConfidenceThreshold')} "
          f"(high on purpose: the fallback is the destination)")
    print(f"  conversation logs: "
          f"{'configured' if (alias_id and alias.get('conversationLogSettings')) else 'none'}")


def _print_startchat() -> None:
    """Enumerate the roles that can start a contact. The claim, checked.

    Inline policies only. A managed policy granting `connect:*` attached to some other
    role would not show up here, and that is a real limitation rather than an oversight --
    the honest scope is "the roles this project creates, and what they hold", and it is
    printed as such.
    """
    print(f"\nwho holds {STARTCHAT}")
    iam = aws.client("iam")
    for name in (AGENT_TURN_ROLE, CHAT_START_ROLE, LEX_TRANSCRIBE_ROLE):
        try:
            policies = iam.list_role_policies(RoleName=name)["PolicyNames"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchEntity":
                raise
            print(f"  {name}: role does not exist")
            continue
        holds = False
        for policy in policies:
            document = iam.get_role_policy(RoleName=name, PolicyName=policy)["PolicyDocument"]
            for statement in document["Statement"]:
                actions = statement["Action"]
                actions = [actions] if isinstance(actions, str) else actions
                if any(a == STARTCHAT or a in ("connect:*", "*") for a in actions):
                    holds = True
        print(f"  {name}: {'YES' if holds else 'no'}"
              f"{'  (inline policies: none)' if not policies else ''}")


def _print_aurora() -> None:
    """The finding, not a decoration. Printed last so it is the last thing read."""
    print("\ncustomer data readiness")
    try:
        cluster = aws.client("rds").describe_db_clusters(
            DBClusterIdentifier="northwind-customers"
        )["DBClusters"][0]
    except ClientError as exc:
        print(f"  aurora: {exc.response['Error']['Code']}")
        return
    scaling = cluster.get("ServerlessV2ScalingConfiguration") or {}
    minimum = scaling.get("MinCapacity")
    print(f"  aurora {cluster['Status']} capacity={cluster.get('Capacity')} "
          f"min={minimum} max={scaling.get('MaxCapacity')}")
    if minimum == 0:
        print(
            "  MinCapacity is 0. A paused cluster resumes in seconds, and the flow's "
            "whole synchronous budget is 8 -- so the first identified turn after an idle "
            "period can time out while every later turn succeeds. This is a data "
            "readiness finding, not a bug: a database that scales to zero is "
            "incompatible with a synchronous contact-centre budget."
        )
        # Measured, and it did not pause: 0.5 ACU flat across 40 idle minutes at a
        # 300-second auto-pause, including 23 consecutive minutes with no connections.
        # Both Bedrock knowledge bases use this same cluster as their pgvector store, and
        # keep-alive connections from that side are the likely reason. Printed because the
        # configuration above is the dangerous one and the behaviour below is what makes it
        # look safe -- `make kb-teardown` removes the accident without touching this phase.
        # `docs/connect.md` §5 has the evidence.
        print(
            "  It has not been observed pausing, though. Two knowledge bases share this "
            "cluster and appear to keep it warm, so the cliff above is currently un-armed "
            "by accident rather than by design -- and re-arms if they move."
        )


def main() -> int:
    load_dotenv()
    load_dotenv(".env.connect")
    print(f"account {aws.client('sts').get_caller_identity()['Account']} region {aws.REGION}\n")

    instance_id = _print_instance()
    _print_functions()
    if instance_id:
        _print_associations(instance_id)
        _print_flow(instance_id)
    _print_lex(instance_id or "")
    _print_startchat()
    _print_aurora()

    if not os.environ.get("NORTHWIND_CONNECT_FLOW_ID"):
        print("\nno .env.connect -- `make connect` has not completed in this checkout")
    return 0


if __name__ == "__main__":
    sys.exit(main())
