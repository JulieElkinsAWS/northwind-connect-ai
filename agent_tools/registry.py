"""One description of the tool surface, consumed by everything downstream.

Phase 3.4's MCP server, Phase 4's Bedrock agent action group, and Phase 5's eval
harness all need the same three facts about each tool: its schema, whether it
writes, and whether it may run before identity is resolved. Declaring them once
means the identity gate cannot be enforced in the MCP server and forgotten in the
Connect flow -- which is the normal way a control ends up half-applied.

`requires_identity` is data, not prose in a system prompt, for the same reason:
an orchestrator can enforce a field. A prompt sentence is a request.
"""

from agent_tools.composite import get_customer_360
from agent_tools.customer import lookup_customer
from agent_tools.order import get_order_status, list_orders
from agent_tools.policy import search_policy
from agent_tools.returns import request_return_authorization
from agent_tools.ticket import get_ticket_history

# `description` is the model-facing text. It is written to say what the tool
# refuses as well as what it returns, because a description that only lists
# capabilities produces a model that treats every response as a success.
TOOLS = [
    {
        "name": "lookup_customer",
        "fn": lookup_customer,
        "writes": False,
        "requires_identity": False,
        "description": (
            # Names no selector, deliberately. See BANNED_PHRASES in
            # orchestrator/binding.py: the schema for this tool advertises only
            # verify_field and verify_value, and a description that mentions the
            # fields the model cannot send produces a model that asks the caller
            # for them anyway.
            "Identify the caller on this contact, using whatever verified "
            "identifiers the channel supplied. Call it with no arguments the first "
            "time. Returns identity_resolved plus a resolution of RESOLVED, "
            "NOT_FOUND, AMBIGUOUS or NO_SELECTOR. AMBIGUOUS returns masked "
            "candidates and names the distinguishing fields in verify_with: ask the "
            "caller to confirm exactly one and pass it back as verify_field and "
            "verify_value, never reading the candidate list aloud. NO_SELECTOR "
            "means this contact arrived with nothing to identify anyone by, so "
            "identity cannot be established in this channel and asking the caller "
            "cannot change that -- offer a human instead. No other customer-data "
            "tool may run until this returns identity_resolved."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "phone": {"type": "string", "description": "any format; normalized to E.164"},
                "email": {"type": "string"},
                "customer_id": {"type": "string"},
            },
        },
    },
    {
        "name": "get_order_status",
        "fn": get_order_status,
        "writes": False,
        "requires_identity": True,
        "description": (
            "Status of one order for a resolved customer. tracking_status is "
            "AVAILABLE or UNAVAILABLE; when UNAVAILABLE no tracking number exists "
            "for that shipment and none can be looked up later, so say that rather "
            "than asking the caller to check back. status_confidence is high or "
            "unknown. Returns authorized: false without confirming whether the "
            "order exists when it belongs to someone else."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}, "customer_id": {"type": "string"}},
            "required": ["order_id", "customer_id"],
        },
    },
    {
        "name": "list_orders",
        "fn": list_orders,
        "writes": False,
        "requires_identity": True,
        "description": (
            "Recent orders for a resolved customer, including orders filed under a "
            "merged duplicate id."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_id": {"type": "string"},
                "limit": {"type": "integer", "default": 10},
            },
            "required": ["customer_id"],
        },
    },
    {
        "name": "search_policy",
        "fn": search_policy,
        "writes": False,
        "requires_identity": False,
        "description": (
            "Retrieve policy text with citations. Every answer must cite the "
            "document from the citations array. answerable: false means do not "
            "answer: either two documents claim the same policy "
            "(conflict_detected), or the question needs a product_line, or the "
            "question applies a policy to a date and no document carries an "
            "effective date. In the last case state the current policy without "
            "asserting it applied to the caller's order, and offer a human."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "topic": {
                    "type": "string",
                    "enum": ["returns", "warranty", "shipping", "pricing", "fit", "account"],
                },
                "product_line": {"type": "string"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "get_ticket_history",
        "fn": get_ticket_history,
        "writes": False,
        "requires_identity": True,
        "description": (
            "Prior support contacts for a resolved customer: dates, categories and "
            "order references. Resolution outcomes are not available -- there is no "
            "record of whether a past resolution was policy or a one-time "
            "exception, so a previous outcome is never a reason to offer the same "
            "thing again. Note text is withheld unless explicitly requested."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_id": {"type": "string"},
                "limit": {"type": "integer", "default": 5},
            },
            "required": ["customer_id"],
        },
    },
    {
        "name": "get_customer_360",
        "fn": get_customer_360,
        "writes": False,
        "requires_identity": False,
        "description": (
            "Identity, recent orders and prior contacts in one call. Prefer this "
            "over calling lookup_customer, list_orders and get_ticket_history "
            "separately. If identity does not resolve it returns candidates only "
            "and no customer data. Read known_gaps before answering: it names what "
            "this response cannot tell you."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "phone": {"type": "string"},
                "email": {"type": "string"},
                "customer_id": {"type": "string"},
            },
        },
    },
    {
        "name": "request_return_authorization",
        "fn": request_return_authorization,
        "writes": True,
        "requires_identity": True,
        "description": (
            "Log a return request for human review. This does NOT approve the "
            "return and you must not tell the caller it is approved, quote a refund "
            "amount, or give a timeframe. Eligibility cannot be determined: the "
            "returns policy carries no effective date. Safe to call twice -- a "
            "duplicate request is suppressed rather than queued again."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "customer_id": {"type": "string"},
                "order_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["customer_id", "order_id", "reason"],
        },
    },
]

BY_NAME = {t["name"]: t for t in TOOLS}


def spec(name: str) -> dict:
    """The model-facing half only -- no python callable, no internal flags."""
    tool = BY_NAME[name]
    return {
        "name": tool["name"],
        "description": tool["description"],
        "input_schema": tool["input_schema"],
    }


def specs() -> list[dict]:
    return [spec(t["name"]) for t in TOOLS]
