"""Idempotency for write tools — remediation items 27 and 28 (F-18).

F-18's mechanism: a model that does not see a tool result -- timeout, dropped
turn, a retry inside the SDK -- re-issues the call. For a read that is free. For
`initiate_return` it is two RMAs, and the second one is invisible until a
warehouse receives two boxes.

The control is a claim-before-execute ledger in `northwind-agent-actions`,
keyed on a value the model cannot influence.
"""

import hashlib
import json
import os
import time

from botocore.exceptions import ClientError

from load import aws

from agent_tools import contracts as c

TTL_DAYS = 30

# Item 28: per-tool key derivation, because "what makes this the same action"
# differs per tool and there is no generic answer.
#
#   request_return_authorization  customer + order + reason. Two returns on one
#                                 order for different reasons are two actions;
#                                 the same reason twice is one.
#   update_address                needs no key at all. Writing the same address
#                                 twice leaves the same state, so the operation
#                                 is already idempotent and a ledger entry would
#                                 add a failure mode (a stale claim blocking a
#                                 legitimate correction) to protect nothing.
#   issue_credit                  out of pilot scope entirely under item 1 --
#                                 the agent grants nothing -- and it is the one
#                                 where a duplicate is money, so it also needs a
#                                 per-attempt token from the human who approves.
KEY_FIELDS = {
    "request_return_authorization": ("customer_id", "order_id", "reason"),
    "update_address": None,
}


def derive_key(tool: str, params: dict) -> str:
    """A key the model cannot choose and cannot vary between retries.

    Three ways this goes wrong, all of which look like working code:

    - letting the model supply the key: a retry re-rolls it and executes twice,
      which is the failure the ledger was built to prevent
    - including a timestamp: same
    - hashing the whole params dict: an irrelevant field the model phrases
      differently on the retry ("reason": "damaged" vs "item damaged") changes
      the key. Hence an explicit field list per tool.
    """
    fields = KEY_FIELDS.get(tool, "__unregistered__")
    if fields == "__unregistered__":
        raise KeyError(
            f"{tool} has no entry in KEY_FIELDS. Decide explicitly whether it needs "
            "a key; defaulting either way is how a write tool ships unprotected."
        )
    if fields is None:
        raise ValueError(f"{tool} is naturally idempotent and must not use the ledger")
    material = json.dumps(
        {"tool": tool, **{f: params.get(f) for f in fields}}, sort_keys=True
    )
    return hashlib.sha256(material.encode()).hexdigest()[:32]


def _table():
    return aws.resource("dynamodb").Table(os.environ["NORTHWIND_AGENT_ACTIONS_TABLE"])


def claim(key: str, tool: str, params: dict) -> tuple[str, dict | None]:
    """Reserve the key before doing the work. Returns (state, prior_record).

    States:
      CLAIMED    first time. Proceed, then call `record_result`.
      DUPLICATE  already executed. Return the stored result verbatim -- not a
                 fresh execution and not an error, because from the caller's
                 point of view the action succeeded and it did.
      INCOMPLETE claimed but never recorded: the process died between the write
                 and the result. This is the state that must not be guessed. The
                 action may or may not have taken effect, so the tool escalates
                 to a human rather than retrying (which risks a double) or
                 reporting success (which risks a silent nothing).

    Claim-then-execute, not execute-then-record. Recording afterwards leaves the
    window that matters unprotected: the crash between doing the work and
    remembering it is precisely when a retry doubles it.
    """
    table = _table()
    now = int(time.time())
    try:
        table.put_item(
            Item={
                "idempotency_key": key,
                "tool": tool,
                "claimed_at": now,
                "expires_at": now + TTL_DAYS * 86400,
                "params_digest": hashlib.sha256(
                    json.dumps(params, sort_keys=True, default=str).encode()
                ).hexdigest()[:16],
                "state": "CLAIMED",
            },
            ConditionExpression="attribute_not_exists(idempotency_key)",
        )
        return "CLAIMED", None
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise  # a throttle is not a duplicate; see rule 2 in __init__
        prior = c.plain(table.get_item(Key={"idempotency_key": key}).get("Item") or {})
        if prior.get("state") == "COMPLETED":
            return "DUPLICATE", prior
        return "INCOMPLETE", prior


def record_result(key: str, result: dict) -> None:
    table = _table()
    table.update_item(
        Key={"idempotency_key": key},
        UpdateExpression="SET #s = :s, #r = :r, completed_at = :t",
        ExpressionAttributeNames={"#s": "state", "#r": "result"},
        ExpressionAttributeValues={
            ":s": "COMPLETED",
            ":r": json.dumps(result, default=str),
            ":t": int(time.time()),
        },
    )
