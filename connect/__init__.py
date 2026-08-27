"""Phase 4b — Amazon Connect, chat only, and where the identity actually comes from.

The tool layer has had a `Session` since Phase 3.4, and its docstring says the
verified selectors "come from the channel -- the Connect contact attributes, or
`NORTHWIND_CONTACT_ANI` when running locally -- and never from the conversation."
This module is where that sentence meets the API, and the API is less generous than
the sentence.

**Chat only.** Voice bills per minute, and claiming a phone number is a separate
quota request that can sit unfulfilled for days. Neither is on the critical path
for anything this project is trying to demonstrate, so both calls directions are
disabled on the instance: `InboundCallsEnabled=False, OutboundCallsEnabled=False`.
The cost of that choice is stated in `docs/connect.md` -- it removes the one channel
where a verified selector arrives for free.

**The finding this phase exists for.** On a voice contact the ANI is delivered by
the carrier: the caller cannot choose it, so it is evidence. On a chat contact
there is no carrier. `StartChatContact` accepts `Attributes`, `SegmentAttributes`
and a top-level `CustomerId`, and *all three are supplied by whoever signs the API
call*. Connect passes them through to the flow unchanged and does not tag them with
where they came from.

Two consequences follow, and they are the whole design:

1. **Contact attributes carry no provenance.** An attribute set by the contact flow
   and an attribute set by the client that started the chat arrive in the same map,
   indistinguishable. So provenance cannot be checked in the Lambda. It can only be
   established by controlling *who is allowed to start a contact*, which makes this
   an IAM problem wearing a contact-attributes costume.

2. **Therefore the chat is started server-side.** `lambdas/chat_start` is the only
   principal in the account with `connect:StartChatContact`. It authenticates the
   caller first and then stamps the verified selector. A browser holding
   unauthenticated Cognito credentials cannot start a contact at all, which is a
   stronger statement than any validation the flow could perform on the values.

This is the same shape as Phase 3.4's boundary, one layer out. There, `customer_id`
was not validated at the MCP boundary -- it was removed from it, so a spoofed id
could not be expressed. Here, the client does not get to assert an identity to
Connect, so a spoofed selector never enters the contact. In both cases the security
property is an absence rather than a check, and an absence cannot be refactored
away by someone who does not know why it was there.

What Connect *does* assert, and what the Lambda may therefore trust: `ContactId`,
`InitialContactId`, `PreviousContactId`, `Channel`, `InstanceARN`, and the
`InstanceId` in the invocation. Those are Connect's own facts about the contact.
Everything else in `ContactData` is a claim by someone.
"""
