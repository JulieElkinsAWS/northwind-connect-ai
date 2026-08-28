"""Server-side contact state: the verified selector, the gate, the audit trail.

One session per contact, whatever the transport: a stdio MCP connection in Phase
3.4, an Amazon Connect chat contact in Phase 4b. The gate lives here rather than in
either transport so that both get it, and neither can be the one that forgot.

The session exists because `requires_identity` needed somewhere to point. A flag
saying "identity must be resolved" is meaningless unless something outside the
model holds *which* identity resolved, and holds it for the life of the contact.
"""

import os
from dataclasses import dataclass, field

from agent_tools import contracts as c
from agent_tools.customer import lookup_customer, narrow_by_verification
from agent_tools.registry import BY_NAME
from load.dataapi import DataAPI

# Two attempts, then a human. An identity check the model can retry is a guessing
# oracle with a helpful assistant reading out the prompts: `verify_with` names the
# field, the caller supplies a value, and an uncapped loop turns "confirm your
# postal code" into an enumeration of one. Two is enough for a transposed digit
# and not enough to search.
MAX_VERIFY_ATTEMPTS = 2

# What the two attempts are counted against, which is a property of the transport and
# not of this number. A per-session cap is exactly as strong as the transport's ability
# to stop the caller minting a fresh session.
#
# Over Connect it holds. `orchestrator/store.py` persists `verify_attempts` under a
# `contact_id` Connect asserts, and `lambdas/chat_start` is the only thing in the
# account permitted to call `StartChatContact` -- so turn two inherits turn one's count
# and a caller cannot start over.
#
# Over MCP stdio it does not, and this is the first place in the repo that says so. The
# session lives in memory for the life of a process the *client* spawns, so restarting
# the server zeroes the counter. That is the same observation as `from_env` reading
# `NORTHWIND_CONTACT_ANI` from an environment the client also supplies: stdio is a lab
# transport, `from_env` is labelled "the local stdio equivalent of a Connect contact"
# rather than an authenticated one, and the bypass costs nothing while the client is
# the person running the lab.
#
# It stops being free on the first transport where the caller is remote, untrusted and
# owns session creation -- see section 6 of `docs/a2a-design.md`. The fix there is not
# a smaller number; it is keying the count on something the caller does not mint, which
# rules out A2A's caller-supplied `contextId`.

ALLOWED = "allowed"
REFUSED_NO_IDENTITY = "refused_no_identity"
REFUSED_UNKNOWN_TOOL = "refused_unknown_tool"
REFUSED_ATTEMPTS_EXHAUSTED = "refused_verification_attempts_exhausted"


class IdentityGate(Exception):
    """A tool was called before the caller was identified.

    Raised, not returned, and then converted to a tool result by the server. It is
    not a business outcome -- "you called this too early" is a fact about the
    orchestration, and the model needs it phrased as a next action rather than as
    something to relay to the caller.
    """

    def __init__(self, tool: str, next_action: str, detail: str):
        super().__init__(detail)
        self.tool = tool
        self.next_action = next_action
        self.detail = detail


@dataclass
class Session:
    """One contact. Created per stdio connection, or per Connect contact id.

    `ani` and `channel_email` are the verified selectors. They come from the
    channel -- the Connect contact attributes, or `NORTHWIND_CONTACT_ANI` when
    running locally -- and never from the conversation. That distinction is the
    whole reason this class exists: a phone number the caller *says* is a claim,
    and a phone number the carrier delivered is evidence. The model can relay a
    claim; it cannot promote one.
    """

    contact_id: str
    channel: str = "test"
    ani: str | None = None
    channel_email: str | None = None

    # Which policy corpus this contact reads, and how it is retrieved. Both are
    # None in production and the tool's own defaults apply -- `policies-v2/` and
    # keyword scoring. Phase 5 sets them per eval cell, which is why they live on
    # the session rather than in a module global: two cells reading two different
    # corpora run at the same time, and a global would make the corpus a race.
    #
    # Configuration, not state. Nothing below this line ever writes to them.
    policy_prefix: str | None = None
    policy_retriever: str | None = None

    identity: dict | None = None
    # Masked candidate ids from an AMBIGUOUS lookup. Ids only: the full rows stay
    # in Aurora and are re-read at verification time, so nothing about the
    # candidates is held in server memory for the length of the contact.
    pending_candidates: list[str] = field(default_factory=list)
    verify_attempts: int = 0
    audit: list[dict] = field(default_factory=list)

    @classmethod
    def from_env(cls) -> "Session":
        """The local stdio equivalent of a Connect contact.

        Nothing is defaulted. With no `NORTHWIND_CONTACT_ANI` the session has no
        verified selector, every identity-carrying tool refuses, and that is the
        correct behaviour for an unauthenticated contact rather than a
        misconfiguration to paper over.
        """
        return cls(
            contact_id=os.environ.get("NORTHWIND_CONTACT_ID", "local-stdio"),
            channel=os.environ.get("NORTHWIND_CHANNEL", "test"),
            ani=os.environ.get("NORTHWIND_CONTACT_ANI") or None,
            channel_email=os.environ.get("NORTHWIND_CONTACT_EMAIL") or None,
        )

    # -- the gate ---------------------------------------------------------

    @property
    def canonical_id(self) -> str | None:
        return self.identity["canonical_customer_id"] if self.identity else None

    @property
    def deployment(self) -> dict:
        """The arguments this deployment supplies, for `binding.bind`.

        Empty unless something set them, so the production path is byte-identical
        to what it was before Phase 5 existed: an empty dict injects nothing and
        `search_policy` runs on its own defaults.
        """
        chosen = {"prefix": self.policy_prefix, "retriever": self.policy_retriever}
        return {k: v for k, v in chosen.items() if v is not None}

    def check(self, name: str) -> None:
        """Raise unless `name` may run in this session's current state."""
        tool = BY_NAME.get(name)
        if tool is None:
            raise IdentityGate(name, c.OFFER_HUMAN_TRANSFER, f"no tool named {name}")

        if tool["requires_identity"] and self.identity is None:
            raise IdentityGate(
                name,
                c.ASK_FOR_SELECTOR,
                f"{name} carries customer data and this contact is not identified yet; "
                "call lookup_customer or get_customer_360 first",
            )

    # -- identity ---------------------------------------------------------

    def resolve(self, *, verify_field: str | None = None, verify_value: str | None = None,
                db: DataAPI | None = None) -> dict:
        """Establish or narrow this session's identity.

        Called for both `lookup_customer` and `get_customer_360`, because from the
        session's point of view they are the same event. Idempotent once resolved:
        a second call returns the same identity rather than re-running the lookup,
        so a model that calls it twice cannot accidentally land on a different
        person mid-contact.
        """
        db = db or DataAPI()

        if self.identity is not None:
            return {
                "identity_resolved": True,
                "resolution": c.RESOLVED,
                "customer": self.identity,
                "candidates": [],
                "next_action": c.PROCEED,
                "detail": "already identified on this contact",
            }

        if self.pending_candidates and verify_value:
            if self.verify_attempts >= MAX_VERIFY_ATTEMPTS:
                raise IdentityGate(
                    "lookup_customer",
                    c.OFFER_HUMAN_TRANSFER,
                    "identity could not be confirmed within the attempt limit for "
                    "this contact",
                )
            self.verify_attempts += 1
            result = narrow_by_verification(
                self.pending_candidates, verify_field or "", verify_value, db
            )
        else:
            if not (self.ani or self.channel_email):
                # No verified selector on the contact at all. Distinct from
                # NOT_FOUND: the caller is not missing from the database, the
                # channel did not give us anything to look them up by.
                return {
                    "identity_resolved": False,
                    "resolution": c.NO_SELECTOR,
                    "customer": None,
                    "candidates": [],
                    "next_action": c.OFFER_HUMAN_TRANSFER,
                    "detail": (
                        "this contact arrived with no verified phone number or email; "
                        "identity cannot be established in this channel"
                    ),
                }
            result = lookup_customer(phone=self.ani, email=self.channel_email, db=db)

        if result["identity_resolved"]:
            self.identity = result["customer"]
            self.pending_candidates = []
        elif result["resolution"] == c.AMBIGUOUS:
            self.pending_candidates = [cand["customer_id"] for cand in result["candidates"]]
            result = dict(result, attempts_remaining=MAX_VERIFY_ATTEMPTS - self.verify_attempts)

        return result

    # -- audit ------------------------------------------------------------

    def record(self, name: str, decision: str, *, supplied: list[str],
               rejected: list[str], writes: bool, resolution: str | None = None,
               error: str | None = None) -> dict:
        """One line per tool call.

        `supplied` and `rejected` are field *names*. The same rule the redaction
        pass ran under in Phase 3.1 -- copy the pattern and the count, never the
        value -- applies here for the same reason: an audit log that records a
        spoofing attempt by quoting the customer_id that was attempted has stored
        the identifier it was built to protect, in the one file everybody greps.
        """
        entry = {
            "seq": len(self.audit) + 1,
            "contact_id": self.contact_id,
            "channel": self.channel,
            "tool": name,
            "decision": decision,
            "identity": self.canonical_id,
            "supplied_fields": supplied,
            "rejected_fields": rejected,
            "writes": writes,
        }
        if resolution:
            entry["resolution"] = resolution
        if error:
            entry["error"] = error
        self.audit.append(entry)
        return entry
