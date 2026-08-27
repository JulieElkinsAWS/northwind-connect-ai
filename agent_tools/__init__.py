"""The tool layer — remediation items 1, 3, 4, 7, 25, 28.

Phase 3.2 fixed what was fixable in the data. This package handles the findings
that were never data problems: F-01 (a tracking number that does not exist),
F-02 (an order whose customer cannot be resolved), F-15 (a customer with no
email), F-17 (an outcome field whose meaning is undefined). None of those can be
backfilled. All of them can be *stated*, and stating them is this layer's job.

Three rules hold across every tool here.

1. **No bare nulls.** A null is a value the model has to guess the meaning of.
   Every field that can be absent is paired with a state the model can branch
   on: `tracking_status: UNAVAILABLE`, `status_confidence: unknown`,
   `outcome_available: false`, `effective_date: NOT_SUPPLIED`. The absence is
   the payload, not a gap in it.

2. **Business outcomes are return values; infrastructure faults are
   exceptions.** A customer who does not exist is `resolution: NOT_FOUND` with
   exit code success. A DynamoDB throttle is an exception that propagates. The
   tempting shortcut -- wrapping the call in `except Exception: return
   not_found` -- makes an outage indistinguishable from an empty database, and
   the agent then tells a real customer they have no orders.

3. **Every tool that carries customer data is gated on a resolved identity**
   (item 3), and the gate is evaluated on every call rather than read from a
   precomputed flag. A flag is a snapshot; it goes stale the moment the OMS
   reconciles one of the 28 orphans, after which the tool is trusting a cached
   judgement about who someone is.

Nothing in this package writes to a v1 store, and nothing in it reads one
either -- `northwind-tickets` still contains unredacted PII, so a tool pointed
at it would undo item 17 at query time.
"""
