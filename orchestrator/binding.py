"""Which parameters the model may express, and where the others come from.

Transport-neutral. This started life inside `mcp_server/` and moved out when Phase
4b added a second caller: an Amazon Connect contact flow reaching the same tools
through a Lambda. `agent_tools/registry.py` says the reason out loud -- declaring
the identity rules once "means the identity gate cannot be enforced in the MCP
server and forgotten in the Connect flow" -- and a copy of this file next to the
Lambda would have been exactly that forgetting.

Both directions of one rule live here on purpose. `model_facing_specs` removes
the session-bound fields from the advertised schemas; `bind` puts them back from
session state. Splitting those across two modules is how a field ends up removed
from the schema and still read from `arguments` because some path forgot.
"""

from agent_tools.registry import BY_NAME, TOOLS

# Parameters that identify a person. The model never supplies these; the server
# fills them from the session.
#
# `lookup_customer` and `get_customer_360` lose all three selectors, not just
# `customer_id`. A model that can pass `phone` can enumerate the customer base one
# number at a time, and a model that can pass `customer_id` can open a session as
# anybody -- which would make every downstream gate decorative.
SESSION_BOUND: dict[str, tuple[str, ...]] = {
    "lookup_customer": ("phone", "email", "customer_id"),
    "get_customer_360": ("phone", "email", "customer_id"),
    "get_order_status": ("customer_id",),
    "list_orders": ("customer_id",),
    "get_ticket_history": ("customer_id",),
    "request_return_authorization": ("customer_id",),
}

# Tools that take no identifying parameter at all. Listed explicitly rather than
# inferred from "absent from SESSION_BOUND", so that adding a tool and forgetting
# to classify it raises at import instead of silently defaulting to unbound.
UNBOUND: frozenset[str] = frozenset({"search_policy"})

# Parameters the *deployment* chooses. Not the model, and not the caller either --
# so this is a third category rather than a special case of SESSION_BOUND, which is
# about one person's identity.
#
# Which policy corpus answers a question has to be server-bound for the same reason
# the selectors do, and not merely for tidiness. `policies/` still contains the
# superseded 30-day returns policy, and it still reads as authoritative; a model
# that could name the corpus could ask the question that gets the answer it
# expected. `_classify` asserts none of these fields is advertised.
#
# Phase 5 is the only caller that sets them, once per eval cell. That is the point:
# "the same code, the same prompt, the dirty corpus" is a configuration change here,
# not a second implementation of `search_policy` written to be worse.
DEPLOYMENT_BOUND: dict[str, tuple[str, ...]] = {
    "search_policy": ("prefix", "retriever", "bucket"),
}

# The customer's own words for this turn. A fourth category, and it earns one for the
# same reason DEPLOYMENT_BOUND did: it is not the model's, not the deployment's, and
# not an identifier, so filing it under any of the other three would make one of them
# mean two things.
#
# It exists because of a measured hole. `search_policy`'s effective-date gate keys on
# a `question` string the *model* writes, and Phase 5 watched 5 of 6 turns walk
# through it: the customer asks "is that still within your returns window", the model
# calls the tool with "what is the returns window", and the word the gate looks for
# never arrives. Rephrasing on the way in is not adversarial behaviour, it is what a
# helpful model does -- which is exactly why a safety gate cannot take its input from
# one.
#
# The model still supplies `question`, and must: it is the retrieval query, and the
# model's paraphrase is often a *better* query than the customer's sentence. What
# moves server-side is only the text the gate reads. Retrieval and adjudication want
# different inputs, and the bug was one string doing both jobs.
#
# **Only the Connect path can populate this.** Over MCP the caller *is* somebody
# else's model and there is no separate customer utterance to bind, so `caller_text`
# arrives as None and the gate falls back to `question` -- the pre-Phase-6 behaviour.
# That is a property of the transport rather than an oversight, and it is stated here
# because the alternative is a reader assuming the gate is airtight everywhere.
TURN_BOUND: dict[str, tuple[str, ...]] = {
    "search_policy": ("caller_text",),
}

# `get_ticket_history` and `request_return_authorization` take `identity_resolved`
# as an explicit argument -- Phase 3.3 made the orchestrator pass it rather than
# letting the tool assume, and both default to False so an unbound call refuses.
# The server is that orchestrator now, and it is the only thing entitled to say
# yes. Note this is derived state, not a second source of truth: it is `identity
# is not None` on the session, computed at call time.
INJECT_IDENTITY_FLAG: frozenset[str] = frozenset(
    {"get_ticket_history", "request_return_authorization"}
)

# Replaces the selectors on `lookup_customer`. The model's entire role in
# disambiguation is to relay one answer; the comparison happens server-side
# against records the model is never shown.
VERIFY_PROPERTIES = {
    "verify_field": {
        "type": "string",
        "enum": ["postal_code", "city", "state", "street", "email"],
        "description": (
            "Only when a previous call returned AMBIGUOUS: which field the caller "
            "was asked to confirm. Choose one from verify_with."
        ),
    },
    "verify_value": {
        "type": "string",
        "description": "The caller's answer, verbatim. Do not guess or complete it.",
    },
}


# The phrases a description must not contain for a field that was stripped from its
# schema. Phase 4b found this the expensive way: `lookup_customer`'s schema was
# correctly reduced to verify_field and verify_value, and its description still
# opened "Resolve a caller to one customer record from a phone number, email or
# customer id." A live model read the prose, believed it, and asked the customer for
# a phone number it had no parameter to carry -- an unendable loop produced entirely
# by a schema and a sentence disagreeing.
#
# Phase 3.4's claim was "the wrapper signatures *are* the schema". True, and not
# enough: the signature is what the model may send, the description is what the model
# believes it should send, and only one of those was being derived.
BANNED_PHRASES: dict[str, tuple[str, ...]] = {
    "customer_id": ("customer id", "customer_id"),
    "phone": ("phone number", "phone"),
    "email": ("email",),
}


def check_description(name: str, description: str) -> None:
    """Raise if a description names a field the model has no parameter for.

    A function rather than an inline loop so a test can call the guard itself. A test
    that rebuilds the check asserts that two copies of a rule agree, which is the
    failure mode this whole module exists to avoid.
    """
    lowered = description.lower()
    for field in SESSION_BOUND.get(name, ()):
        for phrase in BANNED_PHRASES.get(field, (field,)):
            if phrase in lowered:
                raise RuntimeError(
                    f"{name} binds {field} server-side but its description still "
                    f"mentions {phrase!r}. The model cannot send that field and "
                    "will ask the caller for it anyway. Describe what the tool "
                    "does, not what the caller must provide."
                )


def _classify() -> None:
    """Fail at import if a tool was added without deciding what binds.

    Same shape as `derive_key` raising for an unregistered write tool: the
    dangerous default here is "unbound", and a default is exactly what a new tool
    would get.
    """
    for tool in TOOLS:
        name = tool["name"]
        if name not in SESSION_BOUND and name not in UNBOUND:
            raise RuntimeError(
                f"{name} is in the registry but not classified in orchestrator.binding; "
                "add it to SESSION_BOUND or UNBOUND"
            )
        if tool["requires_identity"] and "customer_id" not in SESSION_BOUND.get(name, ()):
            raise RuntimeError(
                f"{name} declares requires_identity but does not bind customer_id "
                "server-side, so the model would choose whose data it reads"
            )
        # The prose has to be derived too, or at least policed. Policed rather than
        # rewritten: a generated description reads like one, and this layer should not
        # be in the business of authoring model-facing text.
        check_description(name, tool["description"])

    # Checked against the rewritten schema rather than the registry's, because the
    # question is what the *model* can send. `search_policy` takes `prefix` in its
    # Python signature and must never take it from a tool call, and those two facts
    # are only compatible if something asserts the second one.
    for name, fields in DEPLOYMENT_BOUND.items():
        advertised = set(model_facing_spec(BY_NAME[name])["input_schema"]["properties"])
        leaked = sorted(advertised & set(fields))
        if leaked:
            raise RuntimeError(
                f"{name} advertises {leaked} to the model, but those are deployment "
                "decisions. A model that can choose the policy corpus can choose the "
                "one that agrees with it."
            )

    # Same assertion, and it is the whole point of the category rather than tidiness.
    # A `caller_text` the model could set is a `caller_text` the model could set to
    # the paraphrase -- which is precisely the hole Phase 6 closed, reopened through
    # a schema.
    for name, fields in TURN_BOUND.items():
        advertised = set(model_facing_spec(BY_NAME[name])["input_schema"]["properties"])
        leaked = sorted(advertised & set(fields))
        if leaked:
            raise RuntimeError(
                f"{name} advertises {leaked} to the model. That field is the "
                "customer's own words, and a model that can write them can route "
                "around every gate that reads them."
            )


def model_facing_spec(tool: dict) -> dict:
    """One tool as the model sees it: session-bound fields deleted."""
    bound = SESSION_BOUND.get(tool["name"], ())
    schema = tool["input_schema"]
    properties = {k: v for k, v in schema.get("properties", {}).items() if k not in bound}
    required = [r for r in schema.get("required", []) if r not in bound]

    if tool["name"] == "lookup_customer":
        properties |= VERIFY_PROPERTIES

    return {
        "name": tool["name"],
        "description": tool["description"],
        "input_schema": {"type": "object", "properties": properties, "required": required},
    }


def model_facing_specs() -> list[dict]:
    return [model_facing_spec(t) for t in TOOLS]


def bind(
    name: str,
    arguments: dict,
    canonical_id: str | None,
    *,
    deployment: dict | None = None,
    caller_text: str | None = None,
) -> dict:
    """The arguments the tool actually runs with.

    Anything the model sent for a session-bound field is dropped rather than
    overwritten, so an attempt is visible to the caller of this function instead
    of being silently corrected into a valid call.

    `deployment` is keyword-only and defaults to nothing, so a caller that has not
    heard of Phase 5 gets exactly the previous behaviour: no deployment argument is
    injected, and `search_policy` runs on its own defaults. `caller_text` follows the
    same rule for the same reason -- the MCP transport has no customer utterance to
    supply and must keep working without one.
    """
    bound = SESSION_BOUND.get(name, ())
    chosen = DEPLOYMENT_BOUND.get(name, ())
    spoken = TURN_BOUND.get(name, ())
    clean = {
        k: v
        for k, v in (arguments or {}).items()
        if k not in bound and k not in chosen and k not in spoken
    }

    if "customer_id" in bound and canonical_id:
        clean["customer_id"] = canonical_id
    if name in INJECT_IDENTITY_FLAG:
        clean["identity_resolved"] = canonical_id is not None
    for field in chosen:
        if deployment and field in deployment:
            clean[field] = deployment[field]
    # Injected only when there is something to inject. Passing `caller_text=None`
    # explicitly and passing nothing must stay indistinguishable, or the tool grows a
    # third case for "bound, but empty".
    if "caller_text" in spoken and caller_text:
        clean["caller_text"] = caller_text
    return clean


def rejected_fields(name: str, arguments: dict) -> list[str]:
    """Fields the model tried to set that it is not entitled to. Names only.

    Names only because the session-bound ones are PII. The deployment-bound ones are
    not, and they are audited beside them anyway: a model reaching for `prefix` is
    trying to choose which version of the truth it answers from, which is worth a
    line in the audit whether or not it succeeded.
    """
    not_the_models = (
        set(SESSION_BOUND.get(name, ()))
        | set(DEPLOYMENT_BOUND.get(name, ()))
        # A model reaching for `caller_text` is trying to write the customer's words
        # for them. It cannot -- `bind` drops it -- but it is the single most
        # interesting thing that could appear in this audit, so it is named here
        # rather than discarded silently.
        | set(TURN_BOUND.get(name, ()))
    )
    return sorted(k for k in (arguments or {}) if k in not_the_models)


def missing_required(name: str, arguments: dict) -> list[str]:
    """Required model-facing fields the call did not supply.

    Checked against the rewritten schema, not the registry's, so the server never
    complains about a field it just removed from the tool the model was shown.
    """
    required = model_facing_spec(BY_NAME[name])["input_schema"]["required"]
    return [r for r in required if not (arguments or {}).get(r)]


# Runs at import, and at the bottom rather than beside its definition because it
# checks `model_facing_spec` -- the question "is this field advertised" can only be
# asked of the function that decides what is advertised.
_classify()
