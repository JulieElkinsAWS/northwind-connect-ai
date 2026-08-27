"""Which parameters the model may express, and where the others come from.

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
                f"{name} is in the registry but not classified in mcp_server.binding; "
                "add it to SESSION_BOUND or UNBOUND"
            )
        if tool["requires_identity"] and "customer_id" not in SESSION_BOUND.get(name, ()):
            raise RuntimeError(
                f"{name} declares requires_identity but does not bind customer_id "
                "server-side, so the model would choose whose data it reads"
            )


_classify()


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


def bind(name: str, arguments: dict, canonical_id: str | None) -> dict:
    """The arguments the tool actually runs with.

    Anything the model sent for a session-bound field is dropped rather than
    overwritten, so an attempt is visible to the caller of this function instead
    of being silently corrected into a valid call.
    """
    bound = SESSION_BOUND.get(name, ())
    clean = {k: v for k, v in (arguments or {}).items() if k not in bound}

    if "customer_id" in bound and canonical_id:
        clean["customer_id"] = canonical_id
    if name in INJECT_IDENTITY_FLAG:
        clean["identity_resolved"] = canonical_id is not None
    return clean


def rejected_fields(name: str, arguments: dict) -> list[str]:
    """Session-bound fields the model tried to set. Names only -- these are PII."""
    bound = SESSION_BOUND.get(name, ())
    return sorted(k for k in (arguments or {}) if k in bound)


def missing_required(name: str, arguments: dict) -> list[str]:
    """Required model-facing fields the call did not supply.

    Checked against the rewritten schema, not the registry's, so the server never
    complains about a field it just removed from the tool the model was shown.
    """
    required = model_facing_spec(BY_NAME[name])["input_schema"]["required"]
    return [r for r in required if not (arguments or {}).get(r)]
