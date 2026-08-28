# Phase 4c — A2A: exposing the agent instead of the tools

**Design only. Nothing in this document is built.** It is written before the code so
that the finding it expects can be argued with while changing it is still free, and so
that a reader can tell the difference between what this project has measured and what it
has merely reasoned about. Every other doc in `docs/` reports a phase that ran. This one
does not, and says so here rather than leaving it to be inferred from the absence of
numbers.

The short version. MCP exported the tool layer; A2A exports the agent.
`orchestrator/binding.py` exists because over MCP somebody else's model chooses the
arguments, so identity had to be stripped out of the advertised schema. Over A2A the
remote agent never sees a tool — it sends a message and polls a task — so there is
nothing to strip. What replaces it is a harder question with no code in this repository
yet: **when another organisation's agent says "this is customer C-1042", what makes that
evidence rather than a claim?**

## 1. What A2A is, in the terms this repo already uses

Worth pinning down, because "another agent protocol" invites the assumption that it is
MCP with a different wire format. It is not.

| | MCP (Phase 3.4) | A2A (Phase 4c) |
|---|---|---|
| what is advertised | tool schemas — `binding.model_facing_specs()` | *skills* on an Agent Card: id, name, description, tags, examples |
| who runs the turn loop | the caller's model | **mine** — `orchestrator/dispatch.py` |
| unit of work | one call, one result | a **task** with a lifecycle: `submitted` → `working` → `input-required` → `completed` / `failed` / `canceled` |
| transport | stdio; stdout is the channel | JSON-RPC 2.0 over HTTPS, plus SSE streaming and webhook push |
| latency budget | one call | none imposed — tasks are explicitly long-running |
| trust posture | a local lab process | **a remote party, possibly another company** |

The spec's own framing is that agents are **opaque**: they do not share tools, memory or
internal state. For this project that is a feature, and not a stylistic one. Rule 3 in
the README — *identity is bound out of the schema, not asked for* — was expensive over
MCP precisely because the remote model filled in arguments. Over A2A there are no
arguments to fill in. The remote agent states a goal; this orchestrator decides which
tools run, and with whose identity.

So the structural claim of the phase: **A2A is a safer surface than MCP for this
codebase, and the phase's job is to avoid throwing that away.**

## 2. The Agent Card is discovery metadata, not a security control

The card lives at a well-known HTTPS path — `/.well-known/agent-card.json`; older drafts
used `/.well-known/agent.json`, so check the spec version you build against — and
carries `securitySchemes` in OpenAPI style. It is tempting to read that as the auth
design. It is not: it is a *description* of the auth design, published by the thing being
authenticated. For a public agent the card itself is unauthenticated. Newer spec
revisions add JWS `signatures` on the card, which raises the bar for tampering in
transit, and still says nothing about the caller.

This is the same distinction Phase 4b spent itself on. `docs/connect.md` opens with
"`StartChatContact` is the trust boundary". The A2A restatement:

> **The token exchange is the trust boundary. The Agent Card is where you publish which
> one you accept.**

A card is where a partner learns *how* to authenticate. It is not where anything gets
authenticated.

## 3. Three answers to "who vouches for the customer", and the one to refuse

The centre of the phase. `lambdas/chat_start/handler.py` already wrote the criterion,
for a different transport, in a docstring that turns out to have been written for this
one:

> a request body is a claim, and a verified claim in a token signed by an identity
> provider is evidence.

**Option 1 — delegated identity (OIDC / on-behalf-of).** The partner agent forwards a
token issued by Northwind's own IdP, or by a federated provider Northwind trusts,
carrying the customer's claims. The selector is read from *the token's claims*, never
from the A2A message. This is the only option where evidence crosses the boundary, and
`_authenticate`'s docstring names it verbatim: "a Cognito ID token, an OIDC assertion
from the retailer's own login".

**Option 2 — partner-asserted identity.** The partner authenticates *itself* — mTLS, or
client-credentials — and asserts "this is customer C-1042". **Do not build this.**
`orchestrator/binding.py` already rejected the in-process version of exactly this, and
the reasoning transfers without modification:

> a model that can pass `customer_id` can open a session as anybody — which would make
> every downstream gate decorative.

Over A2A the sentence gets worse rather than better: it is no longer a model that can
open a session as anybody, it is a different company's agent. Option 2 makes every
partner a full identity provider for the entire customer base, so one partner compromise
is a total customer-data compromise. There is no partial version of it — an assertion
you accept for one customer is an assertion you accept for all of them.

**Option 3 — anonymous A2A.** No customer identity at all. `identity is None`,
`Session.check` refuses every `requires_identity` tool, and `search_policy` is the only
reachable skill. This is not a degraded mode bolted on afterwards; the codebase already
treats it as correct rather than as a misconfiguration. `orchestrator/session.py`, on
`from_env`:

> With no `NORTHWIND_CONTACT_ANI` the session has no verified selector, every
> identity-carrying tool refuses, and that is the correct behaviour for an
> unauthenticated contact rather than a misconfiguration to paper over.

**The recommendation: build 3 end to end, stub 1 with the same discipline `_authenticate`
used, and write 2 down as refused with the reason.**

The honesty constraint that follows belongs here rather than in a footnote, because a
reader will otherwise discover it by reading the code. **This project has no identity
provider.** `_authenticate` is a stub because Phase 4b had nothing to validate a token
against, and Phase 4c inherits that unchanged. So the delegated arm can only be a stub —
and it must be the same *kind* of stub, meaning the claims come from deployment
configuration and **no field of the A2A request can influence what it returns**. A stub
that read the selector out of the message body is precisely the vulnerability this layer
exists to prevent, wearing a TODO.

That leaves Option 3 as the arm that actually gets built, tested and probed. A phase that
shipped a delegated-identity path against a fake IdP and called it done would be claiming
a trust boundary it never stood up.

## 4. A2A offers a plausible `caller_text`, and it has to be refused

This is the finding the phase is worth building for, and the one that is not derivable
from reading the A2A spec.

`orchestrator/binding.py` already records the MCP case:

> **Only the Connect path can populate this.** Over MCP the caller *is* somebody else's
> model and there is no separate customer utterance to bind, so `caller_text` arrives as
> None and the gate falls back to `question` -- the pre-Phase-6 behaviour. That is a
> property of the transport rather than an oversight.

A2A looks like it fixes that. A partner agent handling a real end user will very often
relay something that reads exactly like the customer's own sentence — that is what an A2A
message part *is*. So the obvious move is to bind it, and the effective-date gate becomes
airtight on a second transport.

**That is the trap, and it is worse than the MCP case.** The gate exists because a
helpful model rephrases on the way in; Phase 5 watched 5 of 6 turns walk through it. Over
A2A there is no way to distinguish the customer's words from the partner agent's
paraphrase of them, because both arrive as text in the same field, from the same party,
with the same provenance: none. `binding.py` states the rule that decides this — "a
safety gate cannot take its input from" a helpful model — and over A2A the entire message
is authored by one.

The two failure modes are therefore not equivalent:

- **MCP fails loudly.** `caller_text` is `None`, `bind` injects nothing, the gate
  demonstrably runs on `question`, and `binding.py` says so in a comment.
- **A2A would fail silently.** `caller_text` is populated with something
  paraphrase-shaped, the gate reports as armed, and nothing on the outside can tell which
  string it read.

**Design decision: `TURN_BOUND` stays unpopulated over A2A, deliberately, even though the
transport offers a value.** With a test that asserts it — the sibling of the `_classify`
assertion that already refuses to let the *model* write that field through a schema. The
A2A version refuses to let a *transport* write it through plausibility.

There is a narrow exception worth designing for and not building. If the delegated token's
issuer also attests that a particular text span is verbatim end-user input, that is
evidence, and it could bind. Nobody issues such a token today. It is recorded here as the
shape the fix would have, not as future work that is close.

## 5. The task lifecycle changes the right answer to `VectorStoreResuming`

`agent_tools/kb_retriever.py` raises `VectorStoreResuming` and does not retry. That is
correct on the Connect arm, and the reason is the budget: `docs/connect.md` gives the
Lambda 8 seconds, `load/dataapi.py` budgets 60 (`attempts=12, delay=5.0`) for the
identical Aurora resume on the identical cluster, and no retry loop that fits in 8
seconds can span it. What actually spans a resume there is one layer up — Connect
retrying the invocation up to three times, made idempotent by `replayable()`.

**A2A has no 8-second budget.** A resuming vector store is a textbook `working` state:
the task stays open, the caller polls or streams, and retrieval retries on the server's
own schedule with the 60-second budget `DataAPI` already demonstrated is the right one.

So the same exception has two different correct handlings, one per transport — which is
the argument for it being a named exception class rather than a retry loop with a
constant. A loop bakes one transport's budget into a shared module.

| | Connect | A2A |
|---|---|---|
| on `VectorStoreResuming` | propagate; the flow's Error branch reaches a human | hold the task in `working`, retry to 60s |
| why | 8-second budget, live customer waiting | no budget, and the caller is a machine that polls |

`orchestrator/dispatch.py` — "There is no `except Exception` here, and that is the point"
— stays true. The A2A layer catches this one named class and nothing else. A bare
`except Exception` in a task runner turns every bug into a task that sits in `working`
forever, which is strictly worse than failing to a human.

## 6. A gate that goes decorative on a new transport: the verify-attempt cap

`orchestrator/session.py`: "Two attempts, then a human. An identity check the model can
retry is a guessing game." `verify_attempts` is a field on `Session`.

Over Connect it holds, and the mechanism is worth naming because it is what the A2A fix
would have to reproduce: `orchestrator/store.py` persists `verify_attempts` under a
`contact_id` that Connect asserts, and `lambdas/chat_start` is the only thing in the
account permitted to call `StartChatContact`. Turn two therefore inherits turn one's
count, and no caller can start over. The cap is real there because the *contact* is the
authentication unit and the caller does not get to mint one.

Over A2A **the caller controls task creation.** A partner agent that burns two
verification attempts can open a new task, get a fresh `Session`, and try again
indefinitely. The cap is per-session, and the caller now owns session creation.

Two things to say plainly:

1. **The hole is not new.** Over MCP stdio the session lives in memory for the life of a
   process the *client* spawns and nothing persists it, so restarting the server zeroes
   the counter. That has been true since Phase 3.4. It is now written down at
   `MAX_VERIFY_ATTEMPTS` in `orchestrator/session.py`, which is where a reader picking
   the number would look for its limits.
2. **A2A is the first transport where the caller is both untrusted and remote**, which is
   what turns a lab-only weakness into a real one.

The fix has a shape. The counter must key on something the caller does not mint — the
authenticated caller identity plus the asserted customer selector, held in a store rather
than on a fresh object. A2A's `contextId` groups related tasks and is the tempting
handle, but it is *caller-supplied*, so it is a grouping hint and not a rate-limit key.
Getting that backwards is how the fix ends up decorative in the same way the thing it
replaced was.

Scoping, so this stays honest: on the anonymous arm there is no selector, the
disambiguation path is unreachable, and the cap never fires. This finding matters only if
the delegated arm is ever real. It is written down because a reader building that arm
needs it before they build, not because Phase 4c will hit it.

## 7. `check_description`'s rule generalises to skill descriptions

Phase 4b's most expensive bug: `lookup_customer`'s schema was correctly reduced to
`verify_field` and `verify_value`, its *description* still said "from a phone number,
email or customer id", a live model read the prose, believed it, and asked the customer
for a field it had no parameter to carry — an unendable loop "produced entirely by a
schema and a sentence disagreeing".

The A2A card has no schema to disagree with. Nothing is filled in by the caller, so
`BANNED_PHRASES` has nothing to police. **The same bug reappears one layer up.** A skill
description reading "look up any customer's order status" on an anonymous deployment
produces exactly the Phase 4b loop between two *agents*: the partner keeps re-asking,
this side keeps refusing, and nothing terminates because neither party is wrong about its
own half.

So the check survives with a different subject. **Every skill description on the card must
be policed against what the deployment's identity mode can actually do.** An anonymous
deployment means no skill may promise customer-specific data. Same failure mode as
`_classify`, so it should have the same enforcement: **raise at import** if a declared
skill is unreachable under the configured identity mode. The dangerous default here is
"advertise it and hope", and a default is exactly what a newly added skill gets.

## 8. Proposed module shape

```
a2a_server/
  __init__.py    The rules, stated once, the way agent_tools/__init__.py does
  card.py        Agent Card: skills, securitySchemes, capabilities. Import-time
                 check that no skill exceeds the identity mode (section 7).
  identity.py    Credential -> verified selector. The only place that does this.
                 Sibling of chat_start._authenticate -- ideally the shared thing
                 both call, so there is one stub and not two.
  tasks.py       Task store and state machine. Where VectorStoreResuming becomes
                 `working` (section 5), and where the attempt counter would key
                 if the delegated arm is ever built (section 6).
  translate.py   A2A message parts <-> the orchestrator turn loop. Calls
                 orchestrator/dispatch.py. Contains no turn loop of its own.
  app.py         JSON-RPC: message/send, message/stream, tasks/get, tasks/cancel.
```

**The one structural rule: if this phase adds a second turn loop, the phase has failed.**
`orchestrator/binding.py` records why. It "started life inside `mcp_server/` and moved
out when Phase 4b added a second caller", because a copy of the identity rules next to
the Lambda "would have been exactly that forgetting". A2A is the third caller. Third
callers are where shared modules get copied instead of reused, and this particular one
holds the identity gate.

**The audit trail gains a principal.** `Session.record` stores field names and never
values. A2A introduces a party that has never existed before: the calling agent. So
`record` needs a caller dimension, under the rule `_attributes` already enforces —
"Nothing from the event reaches this dict". The caller identity comes from the
*authenticated* channel: an mTLS subject, a token `sub`, a client id. Never from the
self-asserted name on the card or in the message. A partner that can write its own name
into this audit log can write somebody else's.

**Hosting.** API Gateway and Lambda matches everything else here and costs nothing at
rest. Bedrock AgentCore Runtime is the managed alternative and is already on the
project's list; it moves inbound auth into AgentCore Identity, which is a different owner
for section 3 and worth evaluating on that basis rather than on convenience. Its current
A2A support and regional availability are unverified here — a check to run, not an
assumption to build on.

**Testing.** The whole layer is testable offline, which is the pattern the existing 260
tests set: card generation, the section 7 import-time check, the section 4 refusal to
bind `caller_text`, the state machine, and the `VectorStoreResuming` to `working`
transition need no AWS and no credentials. Then one probe per claim in
`tools/probe_a2a.py`, driving the real thing rather than a mock, whenever the estate is
next standing.

## 9. What this phase could honestly claim, and what it could not

**Could:** that A2A shifts the identity problem from the schema to the token; that
anonymous A2A is a complete, testable, fail-closed surface; that the task lifecycle makes
an Aurora resume survivable where Connect's 8 seconds cannot; and that two gates —
`caller_text` and `verify_attempts` — degrade over this transport, one of which was
already degraded over MCP and undocumented.

**Could not:** that delegated identity works. There is no IdP. A write-up would have to
say the delegated arm is a stub, and say it where a reader meets it, the same way
`_authenticate` labels itself in its own first line.

**Cost:** nothing at rest, and testable offline, so this phase does not depend on the
rebuild decision.

## 10. Decisions a reviewer should push on

- **Is refusing Option 2 too strict?** A large partner with mTLS and a contract is how a
  lot of real B2B integration works. The answer here is that a contract is a remedy after
  a breach and not a control that prevents one — but that is a business judgement dressed
  as an engineering one, and it should be named as such.
- **Should the anonymous arm exist at all?** A public agent that only answers policy
  questions is a FAQ with a task lifecycle. The argument for it is that it is the only arm
  whose trust story is real; the argument against is that it may not be worth a phase.
- **Section 4 gives up a real gate on a real transport.** Refusing a plausible
  `caller_text` means the effective-date gate reads the model's `question` on the A2A arm,
  exactly as it does on MCP. Is a knowingly weaker gate better than one that might be
  reading a paraphrase? The claim here is yes, because that failure is visible — and that
  is the whole argument, so it deserves a challenge.
- **`contextId` as a hint rather than a key.** If it turns out to be server-assignable in
  the spec version being built against, section 6's fix gets simpler.
- **Does A2A belong in this project at all?** The JD pillar is Tool Configuration and MCP
  already exercises it. The case for A2A is that it is the first transport where the
  caller is another organisation, which is where identity stops being a schema question.
  "It is on the roadmap" is not that case, and the phase should be able to state the
  finding it expects before it is built. Section 4 is the candidate.

## How to run it

Nothing to run. This document has no code behind it, and the `make` targets a built
version would add — `make a2a`, `make a2a-probe` — do not exist. That is the difference
between this file and the eleven write-ups beside it.
