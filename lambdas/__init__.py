"""The two Lambdas the Connect flow reaches, and nothing else.

Thin on purpose. `lambdas/agent_turn` parses a Connect event, calls
`orchestrator.turn.run_turn`, and flattens the result into the string map a flow can
read. `lambdas/chat_start` holds `connect:StartChatContact` and is the only thing in
the account that does. Neither contains a model loop, a tool, or a gate -- those are
in `orchestrator/`, where Phase 5's eval can exercise them without a contact centre.

The split between the two is the phase's whole security argument, so it is worth
stating in the one file that names both. `StartChatContact` lets its caller assert
`Attributes`, `SegmentAttributes` and `CustomerId`, and Connect forwards all three to
the flow untagged -- an attribute set by the flow and an attribute set by the client
arrive identical. So a contact attribute carries no provenance, and no amount of
checking inside `agent_turn` can create any. The only place provenance can come from
is control over who may start a contact, which makes `chat_start` the authentication
boundary and `connect:StartChatContact` the permission that matters. An IAM problem
wearing a contact-attributes costume.
"""
