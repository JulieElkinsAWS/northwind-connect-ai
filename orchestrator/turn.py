"""One turn of the conversation: Bedrock Converse, the tool loop, the transcript.

Transport-neutral, and deliberately so. Phase 4b calls this from an Amazon Connect
Lambda; Phase 5's eval harness calls it in a loop with a different `model` and a
different `prompt_key` and nothing else changed. If the model loop lived in the
Lambda, the eval would be measuring a reimplementation of the thing in production.

Three decisions in here that could go the other way:

**The identity gate becomes a tool result, not an exception.** `IdentityGate` means
the model called something too early -- a fact about the orchestration, which the
model can act on. It arrives as a `toolResult` with `status="error"` and a
`next_action`. An infrastructure fault does the opposite: it propagates out of
`run_turn` entirely, so the Connect flow takes its error branch and a human is
involved. Rule 2, one layer up: a throttle must not reach the customer as an answer.

**The tool loop is bounded.** `MAX_TOOL_ROUNDS` exists because an unbounded loop in a
contact centre is a cost incident and a latency incident at the same time, and
because the failure it prevents -- a model calling `lookup_customer` forever against
an AMBIGUOUS result -- is a real one that the two-attempt verify cap only partly
covers. Hitting the cap is reported honestly rather than smoothed into an answer.

**Model ids are inference profiles.** Every current Anthropic model in us-west-2
reports `inferenceTypesSupported: ['INFERENCE_PROFILE']` and nothing else, so a bare
foundation-model id raises ValidationException. The `us.` prefix is not a
nice-to-have for cross-region capacity -- it is the only way to call these models,
and it is the kind of thing that costs an afternoon if the first attempt copied a
model id out of a blog post.
"""

import json

from botocore.exceptions import ClientError

from agent_tools import contracts as c
from agent_tools.registry import BY_NAME
from load import aws
from orchestrator.binding import model_facing_specs, rejected_fields
from orchestrator.dispatch import invoke
from orchestrator.prompts import BY_KEY as PROMPTS
from orchestrator.prompts import DEFAULT as DEFAULT_PROMPT
from orchestrator.session import ALLOWED, REFUSED_NO_IDENTITY, IdentityGate, Session

# The three Phase 5 arms, as inference profile ids. Haiku is the default because
# this is a chat: a customer watching a typing indicator is a latency requirement,
# not a preference. Phase 5 swaps the key and changes nothing else.
MODELS = {
    "haiku": "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "sonnet": "us.anthropic.claude-sonnet-5",
    "opus": "us.anthropic.claude-opus-5",
}
DEFAULT_MODEL = "haiku"

MAX_TOOL_ROUNDS = 5
MAX_TOKENS = 1024

# Zero, not because deterministic output is more correct, but because two arms of an
# eval that differ by sampling noise differ by nothing anybody can act on.
TEMPERATURE = 0.0

# The models that refuse to be given one. Found by Phase 5: the first full grid run
# returned 144 identical ValidationExceptions -- "`temperature` is deprecated for this
# model" -- one for every sonnet and opus turn, while all 72 haiku turns succeeded.
# `topP` is rejected the same way; verified directly against Converse.
#
# This is a production defect and not only an eval one. `DEFAULT_MODEL` is haiku, so
# nothing shipped was broken -- but the model id is a one-line change in a Lambda
# environment variable, and before this the first Converse call after that change
# would have raised ValidationException on every single turn. A sampling parameter
# hard-coded for one model family is a latent outage in any project that expects to
# swap models, which is the entire premise of the Model Selection pillar.
#
# Named as a capability rather than caught as an exception: a try/except around
# Converse would retry every turn once and would hide the fact that the two arms are
# not sampled identically. They are not, it cannot be fixed from the client, and
# `docs/eval-results.md` says so rather than reporting "temperature 0" across a table
# where it was only true for a third of the cells.
TEMPERATURE_DEPRECATED = frozenset({"sonnet", "opus"})


def inference_config(model: str) -> dict:
    """The `inferenceConfig` for one model, and nothing it will reject."""
    config = {"maxTokens": MAX_TOKENS}
    if model not in TEMPERATURE_DEPRECATED:
        config["temperature"] = TEMPERATURE
    return config


class ModelUnavailable(RuntimeError):
    """Raised, not returned. Throttling and access denials are faults.

    A `ThrottlingException` that becomes "sorry, I'm having trouble" is a customer
    who was told a lie about capacity by a system that knew better. It belongs in the
    flow's error branch, where it becomes a transfer.
    """


def tool_config() -> dict:
    """`model_facing_specs()` in Converse's shape. No schema is authored here.

    The mapping is mechanical on purpose. The moment this function starts editing a
    description or adding a property, `orchestrator/binding.py` has stopped being the
    single description of the tool surface and there are two again.
    """
    return {
        "tools": [
            {
                "toolSpec": {
                    "name": spec["name"],
                    "description": spec["description"],
                    "inputSchema": {"json": spec["input_schema"]},
                }
            }
            for spec in model_facing_specs()
        ]
    }


def _converse(model: str, system: str, messages: list[dict]) -> dict:
    client = aws.client("bedrock-runtime")
    try:
        return client.converse(
            modelId=MODELS[model],
            system=[{"text": system}],
            messages=messages,
            toolConfig=tool_config(),
            inferenceConfig=inference_config(model),
        )
    except ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("ThrottlingException", "ServiceUnavailableException",
                    "ModelTimeoutException", "AccessDeniedException"):
            raise ModelUnavailable(f"{code}: {exc.response['Error']['Message']}") from exc
        raise


def _run_tool(
    name: str, arguments: dict, session: Session, *, caller_text: str | None = None
) -> tuple[dict, str, str]:
    """Return `(payload, status, decision)` for one tool use block.

    `status` is Converse's notion -- "success" or "error" -- and `decision` is the
    session audit's. They are not the same word for the same thing: a refusal is a
    successful tool call with a negative outcome, while an identity gate is an error
    the model must react to. Collapsing them would put "you called this too early"
    and "this customer has no orders" in the same bucket.
    """
    try:
        session.check(name)
    except IdentityGate as gate:
        payload = {
            "error": "identity_required",
            "next_action": gate.next_action,
            "detail": gate.detail,
        }
        session.record(name, REFUSED_NO_IDENTITY, supplied=sorted(arguments or {}),
                       rejected=[], writes=BY_NAME.get(name, {}).get("writes", False),
                       error=gate.detail)
        return payload, "error", REFUSED_NO_IDENTITY

    result = invoke(name, arguments, session, caller_text=caller_text)
    session.record(
        name,
        ALLOWED,
        supplied=sorted(arguments or {}),
        # Field names only. Same rule as the redaction pass: an audit trail that
        # records a spoofing attempt by quoting the value has stored the identifier.
        rejected=rejected_fields(name, arguments or {}),
        writes=BY_NAME[name]["writes"],
        resolution=result.get("resolution"),
    )
    return result, "success", ALLOWED


def run_turn(
    session: Session,
    user_text: str,
    *,
    transcript: list[dict] | None = None,
    model: str = DEFAULT_MODEL,
    prompt_key: str = DEFAULT_PROMPT,
) -> dict:
    """One customer message in, one assistant message out.

    `transcript` is the Converse `messages` list and is the only conversational
    state: the session holds identity and the audit, the transcript holds what was
    said. Both persist per contact (see `orchestrator/store.py`); neither is rebuilt
    from the other, because a transcript reconstructed from an audit log would let a
    replayed turn re-resolve identity.
    """
    if model not in MODELS:
        raise ValueError(f"unknown model {model!r}; choose from {sorted(MODELS)}")

    messages = list(transcript or [])
    messages.append({"role": "user", "content": [{"text": user_text}]})

    calls: list[dict] = []
    rounds = 0
    # Summed over every Converse call in the loop, not read off the last one. A turn
    # that retrieves a policy makes two calls, and the second carries the tool result
    # -- three policy chunks -- so it is the expensive one. Reporting only the final
    # response's usage would understate a two-round turn by more than half, and Phase
    # 5 divides these numbers by model to compare arms.
    usage = {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}

    while True:
        response = _converse(model, PROMPTS[prompt_key], messages)
        message = response["output"]["message"]
        messages.append(message)
        stop = response["stopReason"]
        for field, spent in (response.get("usage") or {}).items():
            if field in usage:
                usage[field] += spent

        if stop != "tool_use":
            break

        rounds += 1
        if rounds > MAX_TOOL_ROUNDS:
            # Stated, not smoothed. The caller decides whether to transfer; this
            # function does not get to invent a reply that hides the cap.
            return {
                "say": None,
                "next_action": c.OFFER_HUMAN_TRANSFER,
                "stop_reason": "tool_round_limit",
                "tools_called": calls,
                "transcript": messages,
                "usage": usage,
                "rounds": rounds - 1,
                "detail": f"exceeded {MAX_TOOL_ROUNDS} tool rounds without an answer",
            }

        results = []
        for block in message["content"]:
            use = block.get("toolUse")
            if not use:
                continue
            # `user_text` rather than the last message in `messages`: by this point the
            # transcript has the assistant's tool-use turn appended, and on a
            # multi-round turn the customer's words are several entries back. The
            # gate's input must be what the customer actually said on this turn, not
            # whatever happens to be last.
            payload, status, decision = _run_tool(
                use["name"],
                use.get("input") or {},
                session,
                caller_text=user_text,
            )
            calls.append({
                "name": use["name"],
                "decision": decision,
                "resolution": payload.get("resolution"),
                "next_action": payload.get("next_action"),
            })
            results.append({
                "toolResult": {
                    "toolUseId": use["toolUseId"],
                    # `json` rather than `text`, so the model is not parsing a string
                    # representation of a dict it could have had structurally.
                    "content": [{"json": json.loads(json.dumps(payload, default=str))}],
                    "status": status,
                }
            })
        messages.append({"role": "user", "content": results})

    say = "".join(b.get("text", "") for b in message["content"]).strip()
    return {
        "say": say or None,
        # The last refusal the tools emitted, if any. The flow uses it to decide
        # whether to route to a human without re-reading the model's prose.
        "next_action": next((cl["next_action"] for cl in reversed(calls) if cl["next_action"]), None),
        "stop_reason": stop,
        "tools_called": calls,
        "transcript": messages,
        "usage": usage,
        "rounds": rounds,
    }
