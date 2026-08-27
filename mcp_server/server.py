"""The MCP server. Seven tools, one gate, one session.

The seven wrappers below are the model-facing surface, and their signatures are
the schema -- mcp 2.x derives the input schema from the function, so a parameter
that is not declared here cannot be advertised, cannot be validated, and cannot
be read. That is a stronger version of what `binding.py` describes: instead of
publishing a schema with `customer_id` removed and then remembering not to read
`arguments["customer_id"]`, the field has nowhere to arrive.

The cost is that the parameter lists are written twice -- once in
`agent_tools/registry.py` and once here -- so `tests/test_mcp_server.py` asserts
they agree. Drift is a test failure rather than a tool that quietly accepts a
field it should not.

Everything that could be got wrong lives in `binding.py` and `session.py`, where
it is testable without a protocol. What is left here is transport.
"""

import inspect
import json
import logging
import sys
from typing import Literal

import anyio
from mcp.server.mcpserver import MCPServer

from agent_tools import contracts as c
from agent_tools.registry import BY_NAME
from load.dataapi import DataAPI
from mcp_server.binding import bind, rejected_fields
from mcp_server.session import ALLOWED, REFUSED_NO_IDENTITY, IdentityGate, Session

SERVER_NAME = "northwind-tools"

# Read by the client and prepended to the model's context. The gate is stated here
# as well as enforced because a model that knows the order of operations makes
# fewer refused calls -- but the enforcement is what makes it true.
INSTRUCTIONS = """\
Northwind Outdoors customer service tools.

Call lookup_customer or get_customer_360 first. Nothing that carries customer data
will run until the contact is identified, and identity comes from the channel --
you cannot supply a phone number, email or customer id, and you do not need to.

Read the fields that describe what is missing. tracking_status UNAVAILABLE means no
tracking number exists and none will; answerable false on a policy search means do
not answer; outcome_available false means a past resolution is not precedent. These
are not transient. Do not tell a caller to check back later for something that does
not exist.
"""

# stderr, because stdout is the transport. A stray print() in an MCP stdio server
# corrupts the JSON-RPC stream and presents as a client-side parse error a long
# way from its cause.
log = logging.getLogger(SERVER_NAME)
logging.basicConfig(
    stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s %(message)s"
)

VerifyField = Literal["postal_code", "city", "state", "street", "email"]
Topic = Literal["returns", "warranty", "shipping", "pricing", "fit", "account"]


def build(session: Session | None = None) -> tuple[MCPServer, Session]:
    """A server bound to one session. Returned together so tests can inspect both."""
    session = session or Session.from_env()
    server = MCPServer(name=SERVER_NAME, instructions=INSTRUCTIONS)

    async def dispatch(name: str, arguments: dict) -> str:
        arguments = {k: v for k, v in arguments.items() if v is not None}
        supplied = sorted(arguments)
        rejected = rejected_fields(name, arguments)
        writes = BY_NAME[name]["writes"]

        if rejected:
            # Unreachable through a wrapper signature, and logged anyway: this is
            # the assertion that the two layers agree, evaluated at runtime.
            log.warning("session-bound fields reached dispatch for %s: %s", name, rejected)

        try:
            session.check(name)
        except IdentityGate as gate:
            session.record(
                name, REFUSED_NO_IDENTITY, supplied=supplied, rejected=rejected, writes=writes
            )
            # A refusal is a business outcome, so it is a normal result carrying a
            # next action -- not an error. The model has to be able to act on it.
            return _json(
                {
                    "ok": False,
                    "resolution": c.NO_SELECTOR,
                    "next_action": gate.next_action,
                    "detail": gate.detail,
                }
            )

        # boto3 blocks, and the RDS Data API call that resumes a paused Aurora
        # cluster blocks for seconds. Run it off the event loop or one cold resume
        # stalls every other request on this connection.
        try:
            result = await anyio.to_thread.run_sync(lambda: _invoke(name, arguments, session))
        except IdentityGate as gate:
            session.record(
                name,
                gate.next_action,
                supplied=supplied,
                rejected=rejected,
                writes=writes,
                error=gate.detail,
            )
            return _json(
                {
                    "ok": False,
                    "resolution": c.UNRESOLVABLE_REFERENCE,
                    "next_action": gate.next_action,
                    "detail": gate.detail,
                }
            )

        session.record(
            name,
            ALLOWED,
            supplied=supplied,
            rejected=rejected,
            writes=writes,
            resolution=result.get("resolution") if isinstance(result, dict) else None,
        )
        return _json(result)

    # -- the model-facing surface -----------------------------------------
    #
    # No identifying parameters anywhere. `lookup_customer` takes the caller's
    # answer to a verifying question and nothing else; the comparison happens in
    # `narrow_by_verification` against rows the model is never shown.

    async def lookup_customer(
        verify_field: VerifyField | None = None, verify_value: str | None = None
    ) -> str:
        return await dispatch(
            "lookup_customer", {"verify_field": verify_field, "verify_value": verify_value}
        )

    async def get_order_status(order_id: str) -> str:
        return await dispatch("get_order_status", {"order_id": order_id})

    async def list_orders(limit: int = 10) -> str:
        return await dispatch("list_orders", {"limit": limit})

    async def search_policy(
        question: str, topic: Topic | None = None, product_line: str | None = None
    ) -> str:
        return await dispatch(
            "search_policy",
            {"question": question, "topic": topic, "product_line": product_line},
        )

    async def get_ticket_history(limit: int = 5) -> str:
        return await dispatch("get_ticket_history", {"limit": limit})

    async def get_customer_360() -> str:
        return await dispatch("get_customer_360", {})

    async def request_return_authorization(order_id: str, reason: str) -> str:
        return await dispatch(
            "request_return_authorization", {"order_id": order_id, "reason": reason}
        )

    for fn in (
        lookup_customer,
        get_order_status,
        list_orders,
        search_policy,
        get_ticket_history,
        get_customer_360,
        request_return_authorization,
    ):
        # Descriptions come from the registry, so the text that tells the model
        # what each tool refuses has one source and Phase 5's eval scores the same
        # words the server advertises.
        server.add_tool(fn, name=fn.__name__, description=BY_NAME[fn.__name__]["description"])

    return server, session


def _json(payload: dict) -> str:
    return json.dumps(payload, indent=2, default=str)


def _invoke(name: str, arguments: dict, session: Session) -> dict:
    """Run one tool with server-bound arguments. Raises on infrastructure faults.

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
    kwargs = bind(name, arguments, session.canonical_id)

    # Filtered against the real signature rather than trusted, because the tools do
    # not all take the same infrastructure arguments -- `search_policy` reads S3 and
    # has no `db` parameter at all. Passing one anyway would turn a policy question
    # into a TypeError, which reaches the model as an infrastructure fault.
    parameters = inspect.signature(fn).parameters
    if "db" in parameters:
        kwargs["db"] = db
    return fn(**{k: v for k, v in kwargs.items() if k in parameters})


async def _serve() -> None:
    server, session = build()
    log.info(
        "%s ready: contact=%s channel=%s verified_selector=%s",
        SERVER_NAME,
        session.contact_id,
        session.channel,
        "present" if (session.ani or session.channel_email) else "none",
    )
    await server.run_stdio_async()


def main() -> None:
    anyio.run(_serve)
