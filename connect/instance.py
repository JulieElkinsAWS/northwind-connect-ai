"""Find or create the instance, idempotently, and report what it can do.

The instance for this project was first created by hand while testing whether an SCP
would block it. That test is worth keeping -- `SimulatePrincipalPolicy` does not
evaluate SCPs, so an IAM "allow" is not evidence that the create succeeds -- but a
resource that exists only because somebody ran a command once is not reproducible.
This module is the same call, written down, so `make connect` on an empty account
produces the same instance.
"""

import time

from botocore.exceptions import ClientError

from connect.config import INBOUND_CALLS, INSTANCE_ALIAS, OUTBOUND_CALLS
from load import aws

POLL_SECONDS = 10
POLL_LIMIT = 60  # instance creation is usually well under two minutes


def _client():
    return aws.client("connect")


def find_instance(alias: str = INSTANCE_ALIAS) -> dict | None:
    """By alias, because the id is generated and the alias is the name we chose.

    `list_instances` returns summaries only; the caller usually wants the full
    description, so this returns the summary and `describe` is a separate call.
    """
    client = _client()
    for page in client.get_paginator("list_instances").paginate():
        for summary in page["InstanceSummaryList"]:
            if summary.get("InstanceAlias") == alias:
                return summary
    return None


def describe(instance_id: str) -> dict:
    return _client().describe_instance(InstanceId=instance_id)["Instance"]


def wait_active(instance_id: str) -> dict:
    client = _client()
    for _ in range(POLL_LIMIT):
        instance = client.describe_instance(InstanceId=instance_id)["Instance"]
        status = instance["InstanceStatus"]
        if status == "ACTIVE":
            return instance
        if status == "CREATION_FAILED":
            raise RuntimeError(
                f"{instance_id} is CREATION_FAILED: {instance.get('StatusReason')}"
            )
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"{instance_id} did not become ACTIVE")


def ensure_instance() -> tuple[str, str]:
    """Return `(instance_id, state)` where state is 'created' or 'reused'.

    Chat only: both call directions are disabled. Connect requires both booleans, so
    "chat only" is not a channel setting -- it is the absence of the other two, which
    is why it is spelled out in `connect/config.py` rather than left implicit.
    """
    existing = find_instance()
    if existing is not None:
        wait_active(existing["Id"])
        return existing["Id"], "reused"

    try:
        created = _client().create_instance(
            IdentityManagementType="CONNECT_MANAGED",
            InstanceAlias=INSTANCE_ALIAS,
            InboundCallsEnabled=INBOUND_CALLS,
            OutboundCallsEnabled=OUTBOUND_CALLS,
            Tags={"project": "northwind-connect-ai", "purpose": "lab"},
        )
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code == "AccessDeniedException":
            # Worth distinguishing in the message. An IAM denial is a policy this
            # project controls; an SCP denial is an organisational one it cannot.
            raise RuntimeError(
                "connect:CreateInstance was denied. SimulatePrincipalPolicy does not "
                "evaluate SCPs, so an IAM allow does not rule this out -- check the "
                "organisation's service control policies before editing the role."
            ) from exc
        raise

    wait_active(created["Id"])
    return created["Id"], "created"


def defaults(instance_id: str) -> dict:
    """The resources Connect creates for a new instance and this project reuses.

    A new instance arrives with a queue, an hours-of-operation and a routing profile
    already made. Creating a second set would be a more realistic contact centre and
    a worse experiment: none of them is what this phase is about, and each one is
    another resource `make connect-teardown` has to know to remove.
    """
    client = _client()
    queues = client.list_queues(InstanceId=instance_id, QueueTypes=["STANDARD"])
    hours = client.list_hours_of_operations(InstanceId=instance_id)
    profiles = client.list_routing_profiles(InstanceId=instance_id)
    return {
        "queue": next(iter(queues["QueueSummaryList"]), None),
        "hours": next(iter(hours["HoursOfOperationSummaryList"]), None),
        "routing_profile": next(iter(profiles["RoutingProfileSummaryList"]), None),
    }
