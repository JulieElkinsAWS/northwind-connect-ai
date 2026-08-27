"""Phase 3.4 — the tool layer behind MCP, and the control that only matters here.

Phase 3.3 built seven tools that refuse. `agent_tools/registry.py` declared, as
data, which of them may not run before identity is resolved. That flag was written
so the MCP server, the Connect flow and the eval could not each enforce the gate
differently.

Putting the tools behind a protocol exposed the thing the flag does not say.

`requires_identity: True` asserts that a gate has passed. It does not assert that
the identity being used is the one that passed it. In Phase 3.3 that gap was
closed by assumption: `get_order_status(order_id, customer_id=...)` was called by
an orchestrator that had just resolved the caller, so `customer_id` was
trustworthy by construction. Over MCP nothing is trustworthy by construction. An
MCP client may call any advertised tool, in any order, with any arguments the
model emits -- and `customer_id` is an advertised string field.

Follow that through. `get_order_status` resolves the *supplied* customer_id to a
canonical id, resolves the order's owner to a canonical id, and compares them. If
the model supplies the victim's customer_id as the caller, the two canonical ids
are equal and the tool authorizes the read. The ownership check is not broken; it
is answering a different question than the one that matters. It verifies that the
order belongs to the customer named in the call. It cannot verify that the caller
is that customer, because nothing in the call says who the caller is.

So this package holds one rule, applied in two directions:

**Identity-carrying parameters are bound by the server, never accepted from the
model.** `orchestrator/binding.py` strips them from the schemas the model is shown
and injects them from server-side session state on the way in. Not validated --
removed. A field that is validated still appears in the tool schema, still gets
populated by the model, and still has to be checked correctly on every path. A
field the model cannot express cannot be spoofed on any path.

The consequence is that a session is a real object with real state, so
`orchestrator/session.py` also owns:

  * where a verified selector comes from (the channel, not the conversation)
  * how an AMBIGUOUS identity gets narrowed without the model choosing
  * a cap on verification attempts, because a retryable identity check is a
    guessing oracle
  * an audit trail that records which fields were supplied and never their values

One more thing survives the protocol boundary only if it is deliberate. Rule 2
from Phase 3.3 -- business outcomes are return values, infrastructure faults are
exceptions -- has a direct MCP equivalent in the `isError` flag on a tool result.
A handler written as `except Exception: return {...}` collapses them again, and
this time it collapses them one layer further from anyone who would notice.
"""
