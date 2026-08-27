# Phase 3.4 — the MCP server

The Phase 3.3 tool layer was called as Python functions by an orchestrator that had
already resolved the caller. This phase puts the same tools behind MCP, where the
arguments come from a model instead. That change alone introduces a
privilege-escalation path that no amount of testing at the function level would
have found, because in-process the untrusted input did not exist.

## 1. What `requires_identity` does not say

Every tool in the registry carries a `requires_identity` flag, and Phase 3.3
checked it. The flag asserts that an identity gate has passed. It does not assert
that the identity being used is the one that passed it.

`get_order_status(order_id, customer_id)` compares the caller's canonical id to the
order owner's canonical id and authorizes when they match. That is the right check
when `customer_id` arrives from an orchestrator that just resolved the contact. Over
MCP, `customer_id` is a string the model emitted. Supply the victim's id as the
caller and the two sides of the comparison are the same value, so the comparison
passes and the read is authorized.

The probe runs exactly that, both ways, on the live estate:

```
spoof/foreign-customer-id    mcp authorized=False, direct authorized=True
```

Same order id, same customer id, same function underneath. Not a bug in the Phase
3.3 check — it answers "does this order belong to this customer", which is only the
same question as "may this caller see it" when `customer_id` is trustworthy.

## 2. Identity-carrying parameters are removed, not validated

The fix is not a validator. A validated field still appears in the advertised
schema, still gets populated by the model, and still has to be checked on every
path that reads it — and the next tool added is the one where somebody forgets.

So `customer_id`, `phone` and `email` are not in any model-facing schema at all.
They are bound server-side from session state. A field the model cannot express
cannot be spoofed on any path.

`mcp_server/binding.py` classifies every registry tool:

```python
SESSION_BOUND = {
    "lookup_customer":             ("phone", "email", "customer_id"),
    "get_customer_360":            ("phone", "email", "customer_id"),
    "get_order_status":            ("customer_id",),
    "list_orders":                 ("customer_id",),
    "get_ticket_history":          ("customer_id",),
    "request_return_authorization":("customer_id",),
}
UNBOUND = frozenset({"search_policy"})          # answers a policy question, knows no customer
INJECT_IDENTITY_FLAG = frozenset({"get_ticket_history", "request_return_authorization"})
```

`_classify()` runs at import and raises `RuntimeError` if a registry tool is
unclassified, or if it declares `requires_identity` without binding `customer_id`
— because then the model would be choosing whose data it reads. Same shape as
`derive_key` refusing an unregistered write tool in Phase 3.3: adding a tool and
forgetting this layer is a crash at import, not a hole in production.

`bind()` **drops** a model-sent bound field rather than overwriting it, and
`rejected_fields()` reports the names. Silently correcting it would be equally
safe and completely invisible; a model that keeps trying to set `customer_id` is a
prompt defect, and this is the only place it shows.

## 3. The wrapper signatures *are* the schema

mcp 2.x derives each tool's input schema from the wrapper function signature. That
makes "the model cannot express this field" a property of Python's signature rather
than of a schema-rewriting step that something downstream could bypass:

```python
async def lookup_customer(verify_field: VerifyField | None = None,
                          verify_value: str | None = None) -> str
async def get_order_status(order_id: str) -> str
async def list_orders(limit: int = 10) -> str
async def search_policy(question: str, topic: Topic | None = None,
                        product_line: str | None = None) -> str
async def get_ticket_history(limit: int = 5) -> str
async def get_customer_360() -> str
async def request_return_authorization(order_id: str, reason: str) -> str
```

`get_customer_360()` takes no arguments. There is nothing for the model to decide
about whose 360 view it gets.

The cost is that parameter lists are written twice — in the registry and here.
`TestTheWrappersMatchTheRegistry` reads the wrappers back off
`server._tool_manager._tools` and asserts they agree, so drift is a test failure.
Reaching into the private attribute is deliberate: what matters is the callable the
server will actually hand a client, not a second list of names maintained in the
test file, which would agree with itself and prove nothing.

Descriptions come from the registry via `add_tool(..., description=...)`, so the
text telling the model what each tool refuses has one source and Phase 5 scores the
same words the server advertises.

## 4. A verified selector is not a claim

Identity comes from the channel. `Session.from_env()` reads `NORTHWIND_CONTACT_ANI`
and `NORTHWIND_CONTACT_EMAIL` — stand-ins for what a Connect contact arrives with.
Nothing is defaulted: no ANI means no verified selector, which means every
identity-carrying tool refuses. That is the correct behaviour for an
unauthenticated contact, not a misconfiguration to paper over.

A phone number the caller *says* is a claim, not a selector. The model may relay a
claim; it may not promote one. So the only identity-adjacent thing it can pass is
the caller's answer to a verifying question, and the comparison happens server-side
against rows the model never sees.

## 5. Verification is not an oracle

`narrow_by_verification` collapses an ambiguous match. Four properties keep it from
becoming a way to read the database one field at a time:

- **Unverifiable fields are refused before any read.** `created_at` — nobody knows
  when their record was created. `tier` — three values, so guessing it inside the
  attempt budget is not verification.
- **A field both candidates share is refused** ("cannot separate"). A check that
  cannot fail reads as a check that passed.
- **Zero matches and two matches return the identical refusal**: "that answer did
  not identify one record". A wrong answer must not report *how* it was wrong.
- **Two attempts** — enough for a transposed digit, not enough to search.

## 6. Three kinds of result, kept distinct

Rule 2 from Phase 3.3 said a business outcome is a return value and an
infrastructure fault is an exception. Across the protocol boundary that becomes:

| Kind | Wire form | Reached the tool? |
|---|---|---|
| Business refusal (no identity, unresolvable reference) | normal result, `ok: false` + `next_action` | yes |
| Schema violation (missing required argument) | `isError` | **no** |
| Infrastructure fault (missing table, throttle) | `isError` | yes, and raised from inside |

The first must not be an error — the model has to be able to act on it. The last
must not be a tidy `{"ok": false}` — that would make an Aurora outage arrive in the
same shape as a customer with no orders, one layer further from anyone who would
notice than it was in Phase 3.3. `_invoke()` therefore has no `except Exception`.

The two `isError` cases are distinguishable by whether the tool ran at all, which
is why the probe asserts `reached_tool=False` on the schema violation rather than
just `isError=True`.

## 7. The audit trail records field names, never values

```python
session.record(name, ALLOWED, supplied=[...], rejected=[...], writes=..., resolution=...)
```

`supplied_fields` and `rejected_fields` are names. An audit log that records a
spoofing attempt by quoting the `customer_id` that was attempted has stored the
identifier it was built to protect, in the one file everybody greps. Same rule as
the Phase 3.1 redaction pass: the pattern and the count, never the value.

## 8. Live probes — 14/14

`make mcp-probe` spawns the server as a subprocess and talks JSON-RPC to it.

```
surface/no-identity-fields             7 tools, leaked=none
surface/verify-relay-only              ['verify_field', 'verify_value']
gate/before-identity                   ok=False, isError=False
gate/write-before-identity             ok=False, next_action=ask_the_caller_for_a_phone...
gate/no-verified-selector              NO_SELECTOR, offer_transfer_to_a_human_agent
policy/needs-no-identity               answerable=True, isError=False
identity/from-channel-selector         RESOLVED, resolved by phone, collapsed from 2 records
orders/alias-fanout-over-mcp           12 orders across 2 ids; 5 on the canonical id alone
spoof/foreign-customer-id              mcp authorized=False, direct authorized=True
orders/own-order-with-no-customer-id   authorized=True, tracking=AVAILABLE
composite/no-arguments-needed          resolved=True, 1 known_gaps
arguments/schema-violation...          isError=True, reached_tool=False
write/idempotent-over-mcp              same request_id=True, second duplicate=True
faults/infrastructure-is-iserror       isError=True, orders=absent
```

Three connections, because a connection is a contact: one anonymous (no ANI), one
identified, and one with `NORTHWIND_ORDERS_TABLE_V2` pointed at a table that does
not exist.

`orders/alias-fanout-over-mcp` is the data-readiness finding surviving the protocol
change. The caller's history is 12 orders across 2 customer ids and only 5 sit on
the canonical id, because the DynamoDB GSI knows nothing about the Aurora merge. A
single-id read returns 5 orders and reports success. The fixture deliberately picks
the *most* unevenly split merged identity — taking the first match would usually
find a 1-and-1 split, which demonstrates the fan-out runs without demonstrating why
it matters.

`write/idempotent-over-mcp` does not assert the first call was fresh. Rerunning the
probe finds the previous run's request and suppresses it — that is the behaviour
under test, not a failure of it. It asserts both calls return the same `request_id`,
neither grants, and the second is flagged as suppressed.

## 9. Two implementation notes worth keeping

- **stderr only.** stdout is the JSON-RPC transport. A stray `print()` in an MCP
  stdio server corrupts the stream and presents as a client-side parse error a long
  way from its cause.
- **`anyio.to_thread.run_sync` around every tool call.** boto3 blocks, and the RDS
  Data API call that resumes a paused Aurora cluster blocks for tens of seconds.
  On the event loop, one cold resume stalls every other request on the connection.
- **The probe's connection helper is an `@asynccontextmanager`, not a class.** The
  anyio task groups inside `stdio_client` must be entered and exited in the same
  task; splitting them across `__aenter__`/`__aexit__` raises "attempted to exit
  cancel scope in a different task", a long way from the cause.

## 10. Decisions a reviewer should push on

- **Dropping spoofed fields instead of failing the call.** A model that sends
  `customer_id` is misbehaving; arguably the call should be refused loudly rather
  than served correctly with a warning logged. The current choice keeps the contact
  working and makes the defect visible in the audit trail.
- **One session per connection.** Correct for Connect, where a contact is a
  conversation. A multi-tenant gateway needs identity per *request*, which is the
  AgentCore Gateway half of this phase.
- **Two verification attempts.** Tuned for a transposed digit. A real deployment
  should decide this with the fraud team, not the tool author.
- **`search_policy` is unauthenticated.** It reads published policy, so this is
  fine — until someone adds an internal-only policy prefix and does not revisit the
  classification.

## How to run it

```
make test        # 86 unit tests, no AWS
make mcp-probe   # spawns the server, talks JSON-RPC, 14 probes
make mcp         # foreground stdio server, for a real MCP client to spawn
```
