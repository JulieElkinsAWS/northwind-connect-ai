"""One tool call, with server-bound arguments. The transport does not appear here.

Moved out of `mcp_server/server.py` in Phase 4b, unchanged. It was already
transport-neutral -- it takes a name, a dict and a session -- but it lived in a
module that imports the `mcp` package at import time, and an Amazon Connect Lambda
has no business shipping an MCP server in its deployment zip to reach the same six
tools.

That is the whole reason this module exists, and it is worth stating because the
alternative is so easy: copy fifteen lines into the Lambda. The copy would have
worked, and the first divergence between the two -- a new tool classified in one
dispatch and not the other -- would have been a silent authorization hole rather
than an error.
"""

import inspect

from load.dataapi import DataAPI
from agent_tools.registry import BY_NAME
from orchestrator.binding import bind
from orchestrator.session import Session


def invoke(
    name: str, arguments: dict, session: Session, *, caller_text: str | None = None
) -> dict:
    """Run one tool with server-bound arguments. Raises on infrastructure faults.

    `caller_text` is the customer's verbatim message for this turn, passed straight
    through to `bind`. Keyword-only and optional because the MCP transport has no such
    thing to pass -- see `orchestrator.binding.TURN_BOUND`.

    There is no `except Exception` here, and that is the point. Rule 2 from Phase
    3.3 says a throttle is an exception and an empty result is a return value; the
    MCP equivalent is that a raised exception becomes a tool result with `isError`
    set. Catching it here to return a tidy `{"ok": false, "detail": "..."}` would
    make an Aurora outage arrive at the model in the same shape as a customer who
    has no orders -- one layer further from anyone who would notice than it was in
    Phase 3.3.
    """
    db = DataAPI()

    if name in ("lookup_customer", "get_customer_360"):
        identity = session.resolve(
            verify_field=arguments.get("verify_field"),
            verify_value=arguments.get("verify_value"),
            db=db,
        )
        # `lookup_customer` is the identity call and returns the identity result.
        # `get_customer_360` continues into the fan-out only once resolved -- and
        # when it does not, it returns candidates and nothing else, which is the
        # composite's own fail-closed contract rather than a second copy of it.
        if name == "lookup_customer" or not identity["identity_resolved"]:
            return identity

    fn = BY_NAME[name]["fn"]
    kwargs = bind(
        name,
        arguments,
        session.canonical_id,
        deployment=session.deployment,
        caller_text=caller_text,
    )

    # Filtered against the real signature rather than trusted, because the tools do
    # not all take the same infrastructure arguments -- `search_policy` reads S3 and
    # has no `db` parameter at all. Passing one anyway would turn a policy question
    # into a TypeError, which reaches the model as an infrastructure fault.
    parameters = inspect.signature(fn).parameters
    if "db" in parameters:
        kwargs["db"] = db
    return fn(**{k: v for k, v in kwargs.items() if k in parameters})


