"""Package both Lambdas and deploy them. Idempotent by function name.

**The zip contains whole packages, not a computed import closure.** Six of them, listed
in `PACKAGES`. Working out the minimal set is possible -- `lambdas.agent_turn.handler`
transitively imports `agent_tools`, `orchestrator`, `load`, `connect`, plus `kb.arms` for
the retriever arms and `remediate.normalize` for the E.164 and email normalizers that
`agent_tools/customer.py` reuses -- and it would be a deploy step that breaks when
somebody adds an import. Six directories at a few hundred kilobytes is not a size
problem worth solving with cleverness.

`kb/vectorstore.py` ships too and cannot import in Lambda: it needs `psycopg2`, which is
not in the zip because nothing in a turn uses it. That is deliberate rather than
overlooked. The alternative -- vendoring a compiled binary wheel to make an unused
module importable -- adds 4 MB and a manylinux/aarch64 decision to a deploy that has no
reason to care.

**`python-dotenv` is the one vendored dependency.** `load/aws.py` calls `load_dotenv()`
at import, which finds no `.env` in Lambda and does nothing, but the import has to
resolve. boto3 is not vendored: the runtime's own copy is current enough for
`bedrock-runtime.converse`, and vendoring it would add ~50 MB to every deploy to pin a
version this project has no requirement about.
"""

import io
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from botocore.exceptions import ClientError

from connect.config import (
    AGENT_TURN_FUNCTION,
    CHAT_START_FUNCTION,
    CHAT_DURATION_MINUTES,
    LEX_TRANSCRIBE_FUNCTION,
    USER_TEXT_ATTRIBUTE,
)
from load import aws

RUNTIME = "python3.13"

# ARM. Cheaper per millisecond, and nothing in the zip is compiled, so the usual
# reason to stay on x86 does not apply.
ARCHITECTURE = "arm64"

PACKAGES = ("agent_tools", "connect", "kb", "lambdas", "load", "orchestrator", "remediate")

VENDORED = ("python-dotenv",)

BUILD_DIR = Path(".build")

# Connect's synchronous flow block waits a maximum of 8 seconds, so the function is
# given exactly 8 and not one more. The temptation is to set 29 (API Gateway's number,
# which is the one everybody remembers) and let Lambda finish its work even after the
# flow has stopped listening. That is worse, and specifically:
#
# a 20-second function that Connect abandoned at 8 seconds is still running when
# Connect's first retry arrives. The retry finds no replay record -- the original has
# not saved yet -- so it runs the turn a second time against the model, and then one of
# the two `save` calls loses the revision guard and raises `ConcurrentTurn`. Two model
# calls, one exception, and a transcript whose history depends on which invocation won.
#
# At 8 seconds the function dies when Connect gives up, having written nothing, and the
# retry starts from a clean revision. Still a duplicated model call, but no divergence,
# and the timeout appears in the log as a timeout rather than as a race.
AGENT_TURN_TIMEOUT = 8

# Memory buys CPU, and the whole budget is 8 seconds of which a cold start can be two.
# 1024 MB is where the import of botocore's model files stops dominating; below that the
# function spends its budget parsing JSON service definitions.
AGENT_TURN_MEMORY = 1024

# No flow block waits on this one -- the browser does, and it is not on the 8-second
# clock. `StartChatContact` is a single API call, so this is generous.
CHAT_START_TIMEOUT = 15
CHAT_START_MEMORY = 512

# The transcriber does a dict copy. Its whole latency is cold start, and it is *inside*
# the 8-second budget rather than beside it -- Lex is invoked by the flow block before the
# Lambda block, so a slow hook here spends the contact's time, not its own. 3 seconds is
# a ceiling that turns a hung hook into a fast error instead of a timed-out contact, and
# 512 MB is bought for the import speed rather than for the work.
LEX_TRANSCRIBE_TIMEOUT = 3
LEX_TRANSCRIBE_MEMORY = 512


def _lambda():
    return aws.client("lambda")


def _install_vendored(target: Path) -> None:
    subprocess.run(
        ["uv", "pip", "install", "--quiet", "--target", str(target), *VENDORED],
        check=True,
    )


def build_zip() -> bytes:
    """One zip, both handlers. Returns the bytes rather than writing a file.

    Both functions get the same archive and differ only by handler path. Two archives
    would mean two answers to "which code is deployed", and the difference between the
    two -- a few unused modules in `chat_start` -- is not worth being able to get that
    question wrong.
    """
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
    BUILD_DIR.mkdir()
    _install_vendored(BUILD_DIR)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for root in [*(Path(p) for p in PACKAGES), BUILD_DIR]:
            for path in sorted(root.rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts:
                    continue
                if path.suffix in (".pyc", ".pyo"):
                    continue
                arcname = path.relative_to(BUILD_DIR) if root is BUILD_DIR else path
                archive.write(path, arcname)
    shutil.rmtree(BUILD_DIR)
    return buffer.getvalue()


def agent_turn_environment() -> dict[str, str]:
    """Every name the tool layer resolves from the environment, passed explicitly.

    Read out of the local process, which is `.env` and `.env.kb` via `load/aws.py`, so
    the Lambda is configured from the same source of truth as `make probe`. A name
    missing locally is a `KeyError` here at deploy time rather than a `KeyError` inside a
    live contact.

    The four Phase 5 knobs -- model, prompt, retriever, and the corpus prefix -- are
    passed through with their local values so an eval arm can be reproduced in the
    contact centre by redeploying rather than by editing code. `AWS_REGION` is not set:
    Lambda reserves it and rejects an environment that contains it.
    """
    required = (
        "NORTHWIND_CONTACT_SESSIONS_TABLE",
        "NORTHWIND_AGENT_ACTIONS_TABLE",
        "NORTHWIND_ORDERS_TABLE_V2",
        "NORTHWIND_TICKETS_TABLE_V2",
        "NORTHWIND_POLICY_BUCKET",
        "NORTHWIND_AURORA_CLUSTER_ARN",
        "NORTHWIND_AURORA_SECRET_ARN",
        "NORTHWIND_AURORA_DATABASE",
    )
    env = {name: os.environ[name] for name in required}
    for optional in (
        "NORTHWIND_KB_V1",
        "NORTHWIND_KB_V2",
        "NORTHWIND_MODEL",
        "NORTHWIND_PROMPT",
        "NORTHWIND_POLICY_RETRIEVER",
    ):
        if os.environ.get(optional):
            env[optional] = os.environ[optional]
    return env


def chat_start_environment(instance_id: str, flow_id: str) -> dict[str, str]:
    """Two ids, and the test identity if one is configured.

    `NORTHWIND_TEST_IDENTITY` is the stub selector `_authenticate` reads. It lives in
    function configuration precisely so no request can influence it -- see that
    docstring. Absent, and every non-anonymous `StartChatContact` fails closed.
    """
    env = {
        "NORTHWIND_CONNECT_INSTANCE_ID": instance_id,
        "NORTHWIND_CONNECT_FLOW_ID": flow_id,
    }
    if os.environ.get("NORTHWIND_TEST_IDENTITY"):
        env["NORTHWIND_TEST_IDENTITY"] = os.environ["NORTHWIND_TEST_IDENTITY"]
    return env


def deploy(
    name: str,
    *,
    handler: str,
    role_arn: str,
    zip_bytes: bytes,
    environment: dict[str, str],
    timeout: int,
    memory: int,
    description: str,
) -> str:
    """Create or update, and return the function ARN.

    Configuration is updated before code so that a function whose new code needs a new
    environment variable never runs without it, even in the seconds between the two
    calls. The reverse order has a window where the deployed code reads a name that is
    not there yet.
    """
    client = _lambda()
    config = {
        "Role": role_arn,
        "Handler": handler,
        "Timeout": timeout,
        "MemorySize": memory,
        "Environment": {"Variables": environment},
        "Description": description,
    }
    try:
        arn = client.get_function(FunctionName=name)["Configuration"]["FunctionArn"]
        client.update_function_configuration(FunctionName=name, **config)
        client.get_waiter("function_updated_v2").wait(FunctionName=name)
        client.update_function_code(FunctionName=name, ZipFile=zip_bytes)
        state = "updated"
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        arn = client.create_function(
            FunctionName=name,
            Runtime=RUNTIME,
            Architectures=[ARCHITECTURE],
            Code={"ZipFile": zip_bytes},
            Tags={"project": "northwind-connect-ai", "purpose": "lab"},
            **config,
        )["FunctionArn"]
        state = "created"

    client.get_waiter("function_updated_v2").wait(FunctionName=name)
    print(f"  lambda {name}: {state} ({len(zip_bytes) // 1024} KB)")
    return arn


def allow_connect_to_invoke(function_arn: str, instance_arn: str) -> None:
    """The resource policy Connect needs, scoped to this instance.

    `AssociateLambdaFunction` records that a flow *may* reference the function;
    `lambda:AddPermission` is what lets the service actually invoke it. Both are
    required and neither implies the other, which is the sort of two-call requirement
    that produces an "access denied" at the moment a customer types something.

    `SourceArn` is the instance, not the flow. A flow ARN would be tighter and is not
    available -- Connect invokes with the instance as the source -- so the constraint is
    "some flow in this instance", and that is stated rather than left to `Principal`
    alone. Without any condition the grant would be "any Connect instance in any
    account", which is a genuinely different thing.
    """
    try:
        _lambda().add_permission(
            FunctionName=function_arn,
            StatementId="northwind-connect-invoke",
            Action="lambda:InvokeFunction",
            Principal="connect.amazonaws.com",
            SourceArn=instance_arn,
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceConflictException":
            raise


def associate(instance_id: str, function_arn: str) -> str:
    """`AssociateLambdaFunction`, idempotently. Returns 'associated' or 'already'.

    The association is per instance and caps at a documented number of functions, which
    is why `make connect-teardown` disassociates rather than leaving them: an instance
    that accumulates associations from repeated experiments eventually refuses a new one
    for a reason that has nothing to do with the code being deployed.
    """
    client = aws.client("connect")
    try:
        client.associate_lambda_function(InstanceId=instance_id, FunctionArn=function_arn)
        return "associated"
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("ResourceConflictException", "DuplicateResourceException"):
            return "already"
        raise


def disassociate(instance_id: str, function_arn: str) -> None:
    client = aws.client("connect")
    try:
        client.disassociate_lambda_function(InstanceId=instance_id, FunctionArn=function_arn)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise


def delete(name: str) -> None:
    try:
        _lambda().delete_function(FunctionName=name)
        print(f"  deleted lambda {name}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise


def deploy_agent_turn(role_arn: str, zip_bytes: bytes) -> str:
    return deploy(
        AGENT_TURN_FUNCTION,
        handler="lambdas.agent_turn.handler.handler",
        role_arn=role_arn,
        zip_bytes=zip_bytes,
        environment=agent_turn_environment(),
        timeout=AGENT_TURN_TIMEOUT,
        memory=AGENT_TURN_MEMORY,
        description="One customer message: load contact state, run the turn, return a flat map",
    )


def deploy_lex_transcribe(role_arn: str, zip_bytes: bytes) -> str:
    """The same zip, a third handler path, and an empty environment.

    Nothing is passed in: `USER_TEXT_ATTRIBUTE` is imported from `connect/config.py`,
    which ships in the archive. It could have been an environment variable, and then the
    attribute name the hook *writes* would be configured in one place while the name the
    flow *reads* is baked into flow JSON generated from the same constant -- two sources
    for one string, which is exactly how a silently-empty `user_text` happens.
    """
    return deploy(
        LEX_TRANSCRIBE_FUNCTION,
        handler="lambdas.lex_transcribe.handler.handler",
        role_arn=role_arn,
        zip_bytes=zip_bytes,
        environment={},
        timeout=LEX_TRANSCRIBE_TIMEOUT,
        memory=LEX_TRANSCRIBE_MEMORY,
        description=(
            f"Lex fulfillment hook: inputTranscript -> {USER_TEXT_ATTRIBUTE}. "
            "Exists because chat has no free-text input block."
        ),
    )


def deploy_chat_start(role_arn: str, zip_bytes: bytes, *, instance_id: str, flow_id: str) -> str:
    return deploy(
        CHAT_START_FUNCTION,
        handler="lambdas.chat_start.handler.handler",
        role_arn=role_arn,
        zip_bytes=zip_bytes,
        environment=chat_start_environment(instance_id, flow_id),
        timeout=CHAT_START_TIMEOUT,
        memory=CHAT_START_MEMORY,
        description=(
            f"Authenticate, then StartChatContact for {CHAT_DURATION_MINUTES} minutes. "
            "The only holder of connect:StartChatContact."
        ),
    )
