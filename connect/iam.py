"""The three execution roles. This file is the security model of Phase 4b.

Everything the design documents claim about provenance reduces to one line in here:
`connect:StartChatContact` appears in `chat_start_policy` and nowhere else. The
namespaced attributes, the `CONNECT_ASSERTS` filter, the docstring in
`lambdas/agent_turn/handler.py` explaining why reading a contact attribute is sound --
all of it is bookkeeping on top of that grant. Widen it and `agent_turn` is trusting a
field any client can set, with no code change anywhere to signal that anything moved.

So the roles are split, and the split is the point. Two Lambdas that could share one
role would be simpler to deploy and would erase the boundary: the function that talks
to the model and the function that decides who the customer is would hold the same
permissions, and the sentence above would stop being true.

The third role is the argument in miniature. `lambdas/lex_transcribe` copies a string
from one map to another and therefore holds `AWSLambdaBasicExecutionRole` and no inline
policy at all -- see `ensure_lex_transcribe_role`. It would have been easier to hang the
transcriber off `AGENT_TURN_ROLE`, and the result would be that the function handling
raw, unauthenticated customer text held Bedrock and database credentials it never calls.

Read alongside `kb/iam.py`, which makes the same argument for the knowledge base role.
Nothing here says `Resource: "*"` either, with one exception that is called out where it
occurs.
"""

import json
import time

from botocore.exceptions import ClientError

from connect.config import AGENT_TURN_ROLE, CHAT_START_ROLE, LEX_TRANSCRIBE_ROLE
from load import aws
from orchestrator.turn import MODELS

# Lambda's own managed policy, used for the log group and nothing else. Attached rather
# than inlined because writing a CloudWatch Logs statement by hand is a way to get it
# subtly wrong, and because a reader who sees this name knows exactly what it grants.
BASIC_EXECUTION = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"

TAGS = [
    {"Key": "project", "Value": "northwind-connect-ai"},
    {"Key": "purpose", "Value": "lab"},
]

# Where a `us.` inference profile can actually run. An inference profile is not a
# model -- it is a routing decision, and invoking one requires `bedrock:InvokeModel`
# on *both* the profile ARN in this region and the underlying foundation model in
# every region the profile may route to. Grant only the profile and the call fails
# with an AccessDenied naming a region nobody configured, at whatever hour the
# capacity shifted. This list is the cost of the `us.` prefix that
# `orchestrator/turn.py` explains is mandatory.
PROFILE_REGIONS = ("us-east-1", "us-east-2", "us-west-2")


def lambda_trust() -> dict:
    """No confused-deputy conditions here, unlike `kb/iam.py`, and deliberately not.

    `lambda.amazonaws.com` assumes an execution role on behalf of a function in the
    same account by definition -- there is no cross-account `aws:SourceArn` to
    constrain, so a condition would be decoration. The knowledge base role is the
    opposite case and gets the conditions.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "lambda.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }


def _model_resources(account: str, region: str) -> list[str]:
    profiles = [f"arn:aws:bedrock:{region}:{account}:inference-profile/{m}" for m in MODELS.values()]
    bases = [
        f"arn:aws:bedrock:{r}::foundation-model/{m.removeprefix('us.')}"
        for m in MODELS.values()
        for r in PROFILE_REGIONS
    ]
    return sorted(profiles + bases)


def agent_turn_policy(
    account: str,
    region: str,
    *,
    tables: dict[str, str],
    bucket: str,
    cluster_arn: str,
    secret_arn: str,
    knowledge_base_ids: list[str],
) -> dict:
    """What one turn of the conversation needs, and not a permission more.

    Two absences are the interesting content:

    **No `connect:*` at all.** Not `StartChatContact`, and not `UpdateContactAttributes`
    either. The handler returns its decision to the flow as a return value; a Lambda that
    could write contact attributes could also write `northwind_verified_phone`, which
    would make the trust boundary a loop.

    **No write to the v1 tables.** The remediated estate is the only one this role can
    reach, so a regression that pointed a tool back at the dirty data would fail with an
    AccessDenied rather than serving stale rows -- which is the same argument
    `remediate/` makes about never writing to v1, enforced by IAM instead of by care.
    """
    statements = [
        {
            "Sid": "ContactStateAndIdempotency",
            "Effect": "Allow",
            "Action": [
                "dynamodb:GetItem",
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:DeleteItem",
                "dynamodb:Query",
            ],
            # **The indexes are separate resources, and a table ARN does not cover them.**
            # `agent_tools/order.py` and `agent_tools/ticket.py` both reach a customer's
            # rows through a GSI, and granting only the table produced a runtime
            # AccessDeniedException naming
            # `table/northwind-orders-v2/index/customer-orders-index` -- on a request the
            # handler turns into "something went wrong on my side", so the contact
            # escalated and the flow looked slow rather than misconfigured.
            #
            # `/index/*` rather than the two index names. Unusual for this file, and sound
            # here specifically: a secondary index is a projection of the table this
            # statement already grants `Query` on, so the wildcard cannot reach a row the
            # line above does not already reach. It buys nothing to enumerate
            # `status-index` and `tracking-index` -- which no tool queries today -- at the
            # price of a future tool failing in production instead of in review.
            "Resource": sorted(
                arn
                for name in tables.values()
                for arn in (
                    f"arn:aws:dynamodb:{region}:{account}:table/{name}",
                    f"arn:aws:dynamodb:{region}:{account}:table/{name}/index/*",
                )
            ),
        },
        {
            "Sid": "ReadTheRemediatedPolicyCorpus",
            "Effect": "Allow",
            "Action": ["s3:GetObject"],
            "Resource": f"arn:aws:s3:::{bucket}/*",
            "Condition": {"StringEquals": {"aws:ResourceAccount": account}},
        },
        {
            "Sid": "ListTheCorpusToEnumerateIt",
            "Effect": "Allow",
            "Action": "s3:ListBucket",
            "Resource": f"arn:aws:s3:::{bucket}",
        },
        {
            "Sid": "CustomerRecordsViaTheDataApi",
            "Effect": "Allow",
            "Action": ["rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement"],
            "Resource": cluster_arn,
        },
        {
            "Sid": "TheDataApiLoginOnly",
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": secret_arn,
        },
        {
            "Sid": "ThreeModelsAndTheirProfiles",
            "Effect": "Allow",
            # `Converse` and `ConverseStream` are authorized by `bedrock:InvokeModel`
            # and `bedrock:InvokeModelWithResponseStream` -- there is no
            # `bedrock:Converse` action, which is a five-minute detour the first time.
            "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
            "Resource": _model_resources(account, region),
        },
    ]
    if knowledge_base_ids:
        statements.append(
            {
                "Sid": "RetrieveFromTheTwoArms",
                "Effect": "Allow",
                # Retrieve, not RetrieveAndGenerate. `agent_tools/kb_retriever.py`
                # returns passages for `search_policy` to rank and cite; letting Bedrock
                # generate the answer would move the prompt out of `orchestrator/` and
                # out of Phase 5's reach.
                "Action": "bedrock:Retrieve",
                "Resource": sorted(
                    f"arn:aws:bedrock:{region}:{account}:knowledge-base/{kb}"
                    for kb in knowledge_base_ids
                ),
            }
        )
    return {"Version": "2012-10-17", "Statement": statements}


def chat_start_policy(instance_arn: str, flow_id: str) -> dict:
    """One action, one resource. The whole trust boundary, in eleven lines.

    **The resource is the flow, not the contact.** This started as
    `{instance_arn}/contact/*`, which reads plausibly -- the call creates a contact -- and
    is wrong. Connect authorizes `StartChatContact` against the flow being started:

        User: .../northwind-chat-start is not authorized to perform:
        connect:StartChatContact on resource:
        arn:aws:connect:us-west-2:...:instance/<id>/contact-flow/<flow-id>

    Worth recording because the failure is a runtime AccessDenied on a policy that no
    review would flag: it names the right action, it is scoped to one instance, and it is
    not `*`. Guessing a resource ARN from the shape of the object the call *creates* is
    the mistake, and the only reliable source is the denial message or the service
    authorization reference.

    Narrowed to the specific flow id rather than `contact-flow/*` now that the correct
    resource type is known. `connect/main.py` creates the flow before this role for an
    unrelated reason -- `chat_start` needs the flow id in its environment -- so the id is
    already in hand, and "this role may start a contact in exactly one flow" is a
    stronger sentence than "in exactly one instance". A second flow in this instance,
    added later without its own reasoning, does not inherit the grant.

    No `connectparticipant:*`. The participant credentials this Lambda returns are used
    by the *browser*, against an endpoint that authenticates with the participant token
    itself rather than with SigV4. A grant here would be a permission nothing uses,
    which is the kind of thing that survives a review because it looks related.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "TheOnlyStartChatContactInTheAccount",
                "Effect": "Allow",
                "Action": "connect:StartChatContact",
                "Resource": f"{instance_arn}/contact-flow/{flow_id}",
            }
        ],
    }


def _ensure(name: str, description: str, policy_name: str, policy: dict | None) -> str:
    """`policy=None` means an inline policy is not merely empty but absent.

    That distinction is the one `docs/policy-remediation.md` keeps making about prose
    denial: a policy document with an empty `Statement` list is rejected by IAM anyway,
    and a policy saying "this function may do nothing" would be a claim about intent
    rather than a control. Not calling `PutRolePolicy` is the control."""
    iam = aws.client("iam")
    trust = json.dumps(lambda_trust())
    try:
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=trust)
        state = "updated"
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(
            RoleName=name,
            AssumeRolePolicyDocument=trust,
            Description=description,
            Tags=TAGS,
        )["Role"]["Arn"]
        state = "created"

    iam.attach_role_policy(RoleName=name, PolicyArn=BASIC_EXECUTION)
    if policy is not None:
        iam.put_role_policy(
            RoleName=name, PolicyName=policy_name, PolicyDocument=json.dumps(policy)
        )
    print(f"  iam role {name}: {state}{'' if policy else ' (logs only)'}")
    if state == "created":
        # Same reason as `kb/iam.py`: IAM is eventually consistent and CreateFunction
        # validates the role by assuming it. A fresh role fails for a few seconds with
        # "The role defined for the function cannot be assumed by Lambda", which reads
        # like a trust policy error and is not.
        time.sleep(12)
    return arn


def ensure_agent_turn_role(**kwargs) -> str:
    return _ensure(
        AGENT_TURN_ROLE,
        "One turn of the Northwind agent: Bedrock, the remediated estate, contact state",
        "northwind-agent-turn-access",
        agent_turn_policy(*_account_and_region(), **kwargs),
    )


def ensure_chat_start_role(instance_arn: str, flow_id: str) -> str:
    return _ensure(
        CHAT_START_ROLE,
        "The authentication boundary. The only holder of connect:StartChatContact.",
        "northwind-chat-start-access",
        chat_start_policy(instance_arn, flow_id),
    )


def ensure_lex_transcribe_role() -> str:
    """Logs, and nothing else. The absence of a second argument is the whole design.

    This function's entire input is text an unauthenticated participant typed into a chat
    window. It has no reason to reach Bedrock, DynamoDB, S3, the Data API, or Connect, so
    it cannot: a prompt injection that fully controls the code path here controls a role
    that can write a log line.

    Note also what is *not* granted to Lex itself. The bot invokes this function through a
    resource policy on the function -- `lexbot.allow_lex_to_invoke`, scoped to one alias
    ARN -- rather than through a role, so there is no place where "Lex may call things"
    could quietly become "Lex may call other things too".
    """
    return _ensure(
        LEX_TRANSCRIBE_ROLE,
        "Copies a chat message into a Lex session attribute. Needs nothing but a log group.",
        "unused",
        None,
    )


def _account_and_region() -> tuple[str, str]:
    return aws.client("sts").get_caller_identity()["Account"], aws.REGION


def delete_role(name: str) -> None:
    """For `make connect-teardown`. Detach and delete inline policies first."""
    iam = aws.client("iam")
    try:
        for policy in iam.list_role_policies(RoleName=name)["PolicyNames"]:
            iam.delete_role_policy(RoleName=name, PolicyName=policy)
        for attached in iam.list_attached_role_policies(RoleName=name)["AttachedPolicies"]:
            iam.detach_role_policy(RoleName=name, PolicyArn=attached["PolicyArn"])
        iam.delete_role(RoleName=name)
        print(f"  deleted role {name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
