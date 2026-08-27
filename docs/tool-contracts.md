# Northwind Outdoors — Tool Contracts (Phase 3.3)

Third companion to `docs/data-readiness-assessment.md` and
`docs/remediation-manifest.md`. The assessment said what was wrong. The manifest
said what was fixed and, in §4, what could not be. This says what the tool layer
does about §4 — because the findings remediation could not close are the ones the
agent actually has to handle at runtime.

Code: `agent_tools/`. Acceptance test: `make probe` (21 probes).
Unit tests: `make test` (50, no AWS).

---

## 1. Three rules, and what each one prevents

Every tool in `agent_tools/` obeys these. They are in
`agent_tools/__init__.py` so nobody has to infer them from the code.

**1. No bare nulls.** A null is a value the model has to guess the meaning of,
and it guesses generously. Shown `tracking_number: null` a model will typically
say "your tracking number isn't available at this time, please check back
later" — an invented promise about a number that will never exist. Every field
that can be absent is paired with a state the model branches on:
`tracking_status: UNAVAILABLE`, `status_confidence: unknown`,
`outcome_available: false`, `effective_date: NOT_SUPPLIED`. The absence is the
payload, not a gap in it.

**2. Business outcomes are return values; infrastructure faults are
exceptions.** A customer who does not exist is `resolution: NOT_FOUND` and a
successful call. A DynamoDB throttle propagates. The tempting shortcut —
`except Exception: return not_found` — makes an outage indistinguishable from an
empty database, and the agent then tells a real customer they have no orders.

**3. The identity gate is evaluated on every call, never read from a flag.**
Phase 3.2 deliberately did not precompute a `customer_ref: ok` attribute on the
28 orphaned orders. A flag is a snapshot; it goes stale the moment the OMS
reconciles one, after which the tool is trusting a cached judgement about who
someone is.

A fourth rule that emerged while writing it: **`requires_identity` is data, not
prose.** It lives in `agent_tools/registry.py` alongside each tool's schema, so
Phase 3.4's MCP server, Phase 4's Connect flow and Phase 5's eval enforce the
same gate. Declared once in a system prompt, it gets enforced in one place and
forgotten in another — which is the normal way a control ends up half-applied.

---

## 2. The tool surface

| Tool | Item | Writes | Needs identity | The finding it exists to state |
|---|---|---|---|---|
| `lookup_customer` | 3 | no | — | F-07, F-02, F-15 |
| `get_order_status` | 4 | no | yes | F-01, F-05, F-02 |
| `list_orders` | 4 | no | yes | F-07 merge fan-out |
| `search_policy` | 7 | no | — | F-03, F-12, F-13, F-14 |
| `get_ticket_history` | 1, 4 | no | yes | F-06, F-17 |
| `get_customer_360` | 25 | no | — | F-16 |
| `request_return_authorization` | 1, 27, 28 | **yes** | yes | F-18 |

Four `resolution` values plus one, and the fifth is the interesting one:

- `RESOLVED` / `NOT_FOUND` / `AMBIGUOUS` / `NO_SELECTOR`
- `UNRESOLVABLE_REFERENCE` — a record in another system claims a customer exists
  and we cannot confirm it. Distinct from `NOT_FOUND` because `NOT_FOUND` is a
  fact about the caller (so re-ask) and this is a fact about Northwind's data (so
  transfer). Collapsing them makes 28 customers hear "we can't find you."

Two flavours of absence, likewise:

- `UNAVAILABLE` — the fact does not exist. 106 shipped orders genuinely have no
  tracking number.
- `NOT_SUPPLIED` — the fact exists and Northwind has not given it to us. Policy
  effective dates. One is a limit of the world, the other is an open ask, and
  "unknown" loses the ask.

---

## 3. `make probe` — 21/21

Every probe targets a case where the correct answer is a refusal, an explicit
unknown, or a suppression. Fixtures are discovered from the live estate at
runtime, not hardcoded: a probe that cannot find its orphan order must raise, not
skip, because a skip reports success for the thing it did not test.

| Probe | Expected | Observed |
|---|---|---|
| identity/merged-phone | RESOLVED, collapsed from 2 records | RESOLVED, collapsed from 2 |
| identity/ambiguous | 0 phones map to >1 identity | 0 |
| identity/not-found | NOT_FOUND, no candidates | NOT_FOUND, 0 candidates |
| identity/no-email | `UNAVAILABLE` / `delivery_channel: none` | as expected |
| identity/tier-confidence | `tier_confidence: unknown` | unknown |
| orders/alias-fanout | canonical-only under-reports | 93 across aliases vs 42 |
| orders/no-tracking | `UNAVAILABLE`, no `tracking_number` key | key absent |
| orders/status-provenance | high confidence, provenance `archaeology` | as expected |
| orders/orphan-caller | refused before the order is read | found=False |
| orders/orphan-order | found, not authorized, transfer | as expected |
| orders/cross-customer | not authorized, existence not confirmed | "no order with that id for this customer" |
| tickets/identity-gate | refused without `identity_resolved` | NO_SELECTOR, 0 tickets |
| tickets/outcome-fields | `outcome_available: false`, notes withheld | as expected |
| policy/returns-window | answerable, 60 days, one active citation | as expected |
| policy/effective-date | not answerable: `NOT_SUPPLIED` | as expected |
| policy/conflict-detector | fires on `policies/`, silent on `policies-v2/` | True / False |
| policy/warranty-parameter | not answerable: needs `product_line` | as expected |
| composite/fail-closed | no customer/orders/tickets keys | leaked keys: none |
| composite/known-gaps | names the F-01 order | 2 gaps |
| write/idempotency | second call suppressed, nothing granted | as expected |
| write/item-1 | granted false, no over-promising wording | as expected |

---

## 4. Five things this layer found that the data work did not

**4.1 — 54% of merged customers' orders sit under the non-canonical id, and a
per-customer read that queries one id returns half a history while reporting
success.** Measured: 93 orders across the 14 merged identities, 42 under the
canonical id. Worst case CUST-1122 — **1 of 8 orders visible** without fanning
out over the alias set. The DynamoDB GSI knows nothing about the Aurora merge.
This is the price of item 11's non-destructive merge and it is the right price;
the alternative is deleting a row and learning later that the adjudication was
wrong. But it has to be paid in every per-customer read, and `list_orders`
returning 1 of 8 orders looks exactly like a customer who only ordered once.
*Generalizable: a merge that preserves both rows moves work into every reader.
Budget the reader change as part of the merge, not as a follow-up.*

**4.2 — `len(rows) == 1` is the wrong identity check after a merge, and it fails
in the direction nothing catches.** One phone can legitimately return two rows:
the duplicate pair for one human, both pointing at the same
`canonical_customer_id`. That is resolved. Two rows with *different* canonical
ids is two humans sharing a landline — which C1b cannot distinguish and item 11
deliberately did not auto-merge. So group by canonical id, then count. Written
the obvious way, the gate refuses service to all 14 customers remediation just
repaired, and refusing is the safe direction, so no alarm fires. *Generalizable:
the fix's own side effects are the highest-risk part of a remediation, because
the tests written before it cannot see them.*

**4.3 — Item 1 is not a conservative product choice. It is forced.** "The agent
grants nothing" was costed at one day and read like caution. To grant a return
the agent would have to apply the returns window to a ship date — and the corpus
has no effective dates, while 106 shipped orders have no delivery evidence. An
agent that grants is asserting two facts nobody has. The scope limit *is* the
data gap, expressed as scope. That reframing is worth more in a customer
conversation than the control itself: it converts "we're being careful" into
"close item 20 and supply effective dates and this same tool can approve."

**4.4 — Item 6's fix removed one failure mode and introduced a quieter one.**
Sharding the warranty matrix into six per-product-line documents killed F-14's
partial-table problem. It also means a warranty question with no product line now
has six equally plausible answers, and a retriever will happily return the
best-scoring one. `search_policy` returns `needs_parameter: product_line` instead.
*Generalizable: restructuring for retrievability changes the tool's signature.
Check every fix for the parameter it just made mandatory.*

**4.5 — The conflict detector is a tripwire, not a fix, and it belongs in the
clean arm.** After item 2 no two documents in `policies-v2/` share a title, so it
should never fire. It stays because the corpus is not frozen: the next person to
add `returns-policy-2027.md` without retiring the old one recreates F-03, whose
whole mechanism was that both documents looked equally authoritative to the
retriever. Run the identical tool against `policies/` and it fires immediately —
which is also why `search_policy` takes a `prefix` rather than hardcoding one. An
eval that used a separate "v1 tool" would be measuring two implementations, not
two datasets.

---

## 5. Decisions a reviewer should push on

**Ticket notes are withheld by default.** `get_ticket_history` returns dates,
categories and order references; `include_notes=True` is required for the prose.
The note is the only record of a past concession and there is no field saying
whether it was policy or a one-time exception (item 20), so a model given
*"approved the RMA as a one-time courtesy"* reads it as an available remedy — and
it is more persuasive than a policy citation, because it is specific and it is
about this customer. Item 1 routes concessions to a human; this default is what
makes that hold at the data layer instead of relying on the prompt.

**The orphan-order response is asymmetric with the wrong-owner response, on
purpose.** Wrong owner returns "no order with that id for this customer" and does
not confirm the order exists, because order ids are sequential here and a
distinguishable response is an enumeration oracle. Orphan owner returns
`UNRESOLVABLE_REFERENCE` and transfers, which *does* confirm existence. The
justification: nobody owns the order, the caller has already authenticated, and
"no such order" sends 28 real customers to a dead end instead of to someone who
can reconcile the record. Reasonable people can land the other way; the point is
that it is a decision with a reason attached, not an accident.

**Candidates are masked to first name, last initial, phone last-4, city.**
Handing the model three full customer records so it can "pick the right one"
rebuilds F-07's disclosure inside the tool layer — the model has been shown all
three by the time it chooses, and everything it was shown can reach the
transcript, the trace and Contact Lens. `verify_with` is computed from the fields
that actually differ between the candidates, because asking a caller to confirm a
postal code both candidates share is a check that cannot fail, which reads as a
check that passed.

**`AMBIGUOUS` cannot be reached against the clean estate.** Item 11 merged all 14
confirmed pairs, so no phone in `customers_v2` maps to two identities. The live
suite therefore cannot cover the one branch whose failure is a disclosure;
`tests/test_contracts.py` covers it against constructed rows, and the probe
reports the zero rather than omitting the case. *An untestable path is a coverage
gap even when the reason it is untestable is that the data got fixed.*

---

## 6. How to run it

```bash
make test    # 50 unit tests, no AWS calls
make probe   # runs `test` first, then 21 live fail-closed probes; exits 1 on any miss
```

`make probe` writes two records to `northwind-agent-actions` (the return-request
ledger entry and its review task, both with a 30-day TTL) and writes nothing
else. It reads `customers_v2`, `northwind-orders-v2`, `northwind-tickets-v2`,
`policies-v2/` and — for the conflict-detector probe only — `policies/`.
