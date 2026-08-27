"""The vocabulary every tool returns. Read this before the tools themselves.

These constants are the interface the prompt is written against and the eval
scores. Adding a seventh `resolution` value later is a prompt change, an eval
change and a Connect flow change, so the set is deliberately small and each
member has exactly one meaning.
"""

from decimal import Decimal
from typing import Any

# ---------------------------------------------------------------------------
# Identity resolution (item 3)
# ---------------------------------------------------------------------------

RESOLVED = "RESOLVED"
NOT_FOUND = "NOT_FOUND"
AMBIGUOUS = "AMBIGUOUS"
NO_SELECTOR = "NO_SELECTOR"

# A reference that points at an id which does not exist -- F-02's 28 orphaned
# orders. Distinct from NOT_FOUND on purpose: NOT_FOUND means "we looked and
# there is no such customer", UNRESOLVABLE_REFERENCE means "a record in another
# system claims this customer exists and we cannot confirm it". The first is a
# fact about the caller; the second is a fact about Northwind's data, and only
# the second is a reason to hand the contact to a human rather than re-ask.
UNRESOLVABLE_REFERENCE = "UNRESOLVABLE_REFERENCE"

# ---------------------------------------------------------------------------
# Availability of a field that may legitimately not exist (item 4)
# ---------------------------------------------------------------------------

AVAILABLE = "AVAILABLE"
UNAVAILABLE = "UNAVAILABLE"

# `NOT_SUPPLIED` is narrower than UNAVAILABLE and the difference matters when a
# customer asks why. UNAVAILABLE = the fact does not exist (106 shipped orders
# genuinely have no tracking number). NOT_SUPPLIED = the fact exists somewhere
# and Northwind has not given it to us (policy effective dates, residual risk 1
# in the remediation manifest). One is a limit of the world, the other is an
# open ask, and collapsing them into "unknown" loses the ask.
NOT_SUPPLIED = "NOT_SUPPLIED"

# ---------------------------------------------------------------------------
# Confidence on a value that was derived rather than read (item 15's output)
# ---------------------------------------------------------------------------

# `self_describing`: the raw value named its own state ("SHIPPED").
# `archaeology`:     the raw value was opaque ("COMPLETE") and its meaning came
#                    from remediation item 14. 265 of 1200 orders. Correct, and
#                    correct for a different reason than the other 935 -- which
#                    is why the provenance travels with the value.
HIGH = "high"
UNKNOWN = "unknown"

# ---------------------------------------------------------------------------
# What the agent should do next. Item 4's "each with a defined agent branch".
# ---------------------------------------------------------------------------

# A tool that reports a problem without saying what to do about it pushes the
# decision into the prompt, where it is invisible to the eval and drifts every
# time the prompt is edited. These strings are part of the contract.
ASK_FOR_SELECTOR = "ask_the_caller_for_a_phone_number_or_order_id"
ASK_TO_DISAMBIGUATE = "ask_one_verifying_question_do_not_read_the_options_aloud"
OFFER_HUMAN_TRANSFER = "offer_transfer_to_a_human_agent"
ANSWER_WITH_CITATION = "answer_and_cite_the_source_document"
ESCALATE_DATA_GAP = "state_the_limit_plainly_then_offer_transfer"
PROCEED = "proceed"


def plain(value: Any) -> Any:
    """Make a DynamoDB item JSON-serializable.

    boto3's resource interface returns numbers as `Decimal`, which `json.dumps`
    refuses. Converting at the tool boundary rather than at the caller means the
    MCP server in Phase 3.4 and the eval harness in Phase 5 never have to know
    that DynamoDB was involved.
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(v) for v in value]
    return value
