"""The identity gate, the parameter binding and the dispatch — once, for every caller.

Phase 3.4 built these inside the MCP server because the MCP server was the only
caller. Phase 4b added a second: an Amazon Connect chat contact, reaching the same
six tools through a Lambda. `agent_tools/registry.py` had already written down what
happens if that second caller gets its own copy --

    "Declaring them once means the identity gate cannot be enforced in the MCP
     server and forgotten in the Connect flow -- which is the normal way a control
     ends up half-applied."

-- so the honest response to a second transport was to move the shared parts out
rather than to duplicate fifteen lines and hope.

Nothing in here knows what a transport is. `mcp_server/` is stdio, `lambdas/` is
Connect, and both are thin: they build a `Session`, they call `invoke`, they format
the result. Everything that decides *whether a call is allowed* is in this package.
"""
