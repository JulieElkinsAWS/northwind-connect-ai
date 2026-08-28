# Phase 4b — Amazon Connect

Phase 3.4 put the tool layer behind MCP, where the arguments came from a model. This
phase puts the whole agent behind Amazon Connect, where the *conversation* comes from a
member of the public. Nothing about the tools changed. What changed is that there is now
a caller, the caller is anonymous by default, and something has to decide who they are.

The short version of the whole phase: **`StartChatContact` is the trust boundary, and
one IAM grant is the entire control.** Everything else in this document is either a
consequence of that or a platform constraint that had to be worked around to get there.

---

## 1. The architecture

```
browser ──► chat_start Lambda ──► StartChatContact ──► contact flow
  (opens the      (authenticates,      (the only holder      │
   websocket,      asserts the            of the grant)      │
   §4.1)           verified selector)                        │
                                                             ▼
                                            ┌──── collect (Lex bot) ────┐
                                            │   PROMPTS, then collects  │
                                            │   customer types text     │
                                            │   fulfillment hook copies │
                                            │   it to a session attr    │
                                            └───────────┬───────────────┘
                                                        ▼
                                             check intent (Compare)
                                                        ▼
                                        invoke agent_turn (SYNCHRONOUS, 8s)
                                          ├─ Bedrock Converse + tools
                                          ├─ contact state in DynamoDB
                                          └─ returns a flat STRING_MAP
                                                        ▼
                                         check escalation (Compare)
                                          ├─ none/offered ──► collect_reply, whose
                                          │                   PROMPT is $.External.say
                                          └─ required ──────► say_final ──► queue, human
```

Fifteen actions, one loop, three Lambdas, one Lex bot — and **two** places the model can
speak, which is a platform constraint rather than a choice. A chat input block must carry a
prompt, so the model's reply is delivered *as* the next prompt; the escalating branch leaves
the loop and needs its own speaker or the answer is dropped mid-sentence. See §4.2.

| Component | File | Timeout | Why that number |
|---|---|---|---|
| `northwind-chat-start` | `lambdas/chat_start/` | 15s | Outside the contact. Not on any customer's clock. |
| `northwind-lex-transcribe` | `lambdas/lex_transcribe/` | 3s | Inside the 8-second budget — Lex runs before the Lambda block. |
| `northwind-agent-turn` | `lambdas/agent_turn/` | 8s | Connect's own ceiling. See §6. |

### The three roles, and why there are three

`connect/iam.py` is the security model of this phase, and it reduces to one line:
`connect:StartChatContact` appears in `chat_start_policy` and nowhere else.

* **`northwind-chat-start-lambda`** — one action, one resource, scoped to the *contact
  flow* ARN (§4.3). This is the authentication boundary.
* **`northwind-agent-turn-lambda`** — Bedrock, the *remediated* estate only, contact
  state. No `connect:*` at all, not even `UpdateContactAttributes`: a function that
  could write `northwind_verified_phone` would make the trust boundary a loop.
* **`northwind-lex-transcribe-lambda`** — `AWSLambdaBasicExecutionRole` and **no inline
  policy at all**. This is the one function whose entire input is text an
  unauthenticated participant typed into a chat window. A prompt injection that fully
  controls the code path there controls a role that can write a log line.

Hanging the transcriber off the turn role would have been one fewer role and would have
given the function handling raw customer text a set of Bedrock and database credentials
it never calls.

---

## 2. Finding: contact attributes carry no provenance

`StartChatContact` accepts `Attributes`, `SegmentAttributes` and `CustomerId`, all
asserted by whoever signs the call. Connect forwards them into the flow **untagged**.
There is no field in the Lambda invocation event that says who set an attribute, so a
verified phone number and a claimed one are byte-identical by the time `agent_turn`
reads them.

This is an IAM problem wearing a contact-attributes costume. The controls are:

1. `connect:StartChatContact` is granted to exactly one role, scoped to one *flow* ARN
   (§4.3). `make connect-status` enumerates the account's own answer rather than trusting
   the claim.
2. `CONNECT_ASSERTS` in `connect/config.py` lists the six fields Connect populates
   itself (`ContactId`, `InitialContactId`, `PreviousContactId`, `Channel`,
   `InstanceARN`, `InitiationMethod`). `_asserted()` in the handler filters to those.
   Anything else in the event arrived from a participant or from a flow block, and the
   event does not say which.
3. `NAMESPACE = "northwind_"` on the verified selectors. **This is hygiene, not a
   control** — a caller who could set a contact attribute could set a namespaced one.
   It exists so a reader of the flow can see which values this project put there.

`make connect-probe` demonstrates the negative case directly: it starts a contact
asserting `northwind_verified_phone` for a number nothing verified, and shows the agent
honouring it. Correctly, given its inputs. A reader who has seen that output will not
later mistake the prefix for a control.

> Underscore, not colon. `StartChatContact`'s reference says attribute keys "can include
> only alphanumeric, dash, and underscore characters", so the `northwind:` prefix this
> started as would have been rejected at the API. Worth recording because the obvious
> namespace separator is the one Connect reserves for itself — `connect:Subtype` is a
> *SegmentAttribute*, a different map with a different rule.

---

## 3. Finding: Connect chat cannot collect free text, so a Lex bot is mandatory scaffolding

Three facts from the reference, in the order they close off the alternatives:

1. `GetParticipantInput` — the block that collects typed input — is documented as "only
   supported on the voice channel".
2. The only participant action that collects text on chat is
   `ConnectParticipantWithLexBot`.
3. The Lex data a flow can read is intent name, confidence, alternative intents,
   sentiment, slots and session attributes. **Not the raw utterance.**

And `AMAZON.FreeFormInput`, the slot type built to capture an utterance verbatim, is
documented as "currently not supported in the Amazon Connect Chat channel" and "cannot
be used in intent sample utterances", which closes the obvious workaround.

So an LLM chat agent on Connect requires a Lex V2 bot, and **the bot exists to be bad at
understanding.** `connect/lexbot.py` builds it that way on purpose:

* `AMAZON.FallbackIntent` with a **fulfillment code hook** — the only component in the
  chain handed `inputTranscript`. It copies the text into
  `sessionAttributes["northwind_user_text"]` and closes the intent.
* One unused custom intent with a deliberately unmatchable sample utterance, because Lex
  will not build a locale with no intent that has one.
* `nluIntentConfidenceThreshold = 0.90`, not Lex's default 0.40. The threshold is turned
  **up** rather than down: the fallback is the destination, not the failure case.
* No conversation logs on the alias. They would move customer utterances into CloudWatch
  under a retention unrelated to the 75-minute TTL.

### The silent failure to know about

The fulfillment hook has both `enabled` and `active`, and they are not redundant.
`enabled` lets the hook run at all; `active` says invoke it *at this point in the
conversation*. With only `enabled` set, **Lex behaves as though the hook returned
successfully**, the session attribute is never written, and the Lambda block receives an
empty `user_text`. No error is logged anywhere. `make connect-probe` checks both flags
first, before it checks anything else, for exactly this reason.

The flow also **blanks `northwind_user_text` on every iteration** of the loop
(`LexSessionAttributes` on all three collect blocks). If the hook silently does not run, an
empty string reaches the handler and raises `FlowConfigurationError`. Without the
blanking, last turn's text would still be sitting in the session and the agent would
confidently re-answer the previous question as though the customer had repeated it.

---

## 4. Finding: four places the reference and the API disagree

Each of these cost real time, each produced either no error or an error that named the
wrong thing, and none of them is discoverable by reading the page that documents the call.
They are collected here because the *shape* is the lesson: on this service, the failure
mode to expect is an absence, and the only reliable sources are the denial message and the
service authorization reference.

### 4.1 The flow does not run until a client opens the websocket — and nothing says so

`CreateParticipantConnection` takes a `Type` list. Asking for `CONNECTION_CREDENTIALS`
alone gets a connection token that `GetTranscript` and `SendMessage` both accept, which
reads like a complete, if minimal, chat client. It is not. From the reference:

> Clients must manually connect to the WebSocket URL and subscribe to the desired topic
> **"aws/chat"** to create the chat participant's connection.

**Until something opens that socket and sends
`{"topic":"aws/subscribe","content":{"topics":["aws/chat"]}}`, the flow executes zero
actions.** Not "runs slowly", not "runs and cannot deliver" — zero. What this looks like
from the outside, all at once:

* `StartChatContact` succeeds and returns a contact id and participant token.
* `describe_contact` shows `Channel=CHAT`, `InitiationMethod=API`, the right contact
  attributes, and a `LastUpdateTimestamp` ~130 ms after `InitiationTimestamp`.
* `GetTranscript` accepts the token and returns an **empty list** — no error.
* `SendMessage` accepts customer messages, which appear in the transcript as
  `MESSAGE | CUSTOMER` and go nowhere.
* No `SYSTEM` message ever appears, so a probe waiting for the flow's reply waits forever.
* `northwind-agent-turn` and `northwind-lex-transcribe` have **no CloudWatch log group at
  all**, because they were never invoked once.
* With flow logging on, `/aws/connect/northwind-connect-ai` exists at **0 stored bytes**.

Every one of those is consistent with "my flow is broken", which is where the time went.
The bisect that settled it: a two-block flow (`MessageParticipant` → `DisconnectParticipant`)
was equally silent, and so was the stock **Sample inbound flow** that ships with a new
instance. A stock flow failing is what moves the fault off the authored flow and onto the
client.

`ConnectParticipant=True` is not the workaround. The reference scopes it to "customer
participant in message streaming, as well as … agent or manager participant in
non-streaming chats" — a customer on a plain chat is neither, and passing it returns
`ValidationException: Specified request parameter(s) are invalid`, which names no
parameter, **with or without `WEBSOCKET` in `Type`**. Subscribing over the socket is what
marks a customer participant connected; the flag is for the cases where there is no socket.

The consequence for this repo is that **the chat client is part of the architecture, not
test scaffolding.** `tools/probe_connect.py` carries a `Chat` class whose constructor opens
the socket, so there is no way to obtain a connection token from it without the socket
coming along. It also reads replies *off the socket* rather than polling `GetTranscript`,
for two reasons: push removes the poll-interval pessimism from every timing number, and
`DisconnectParticipant` revokes the connection token — so on the two branches that end in
a disconnect, the last reply can be delivered and then become unreadable, with
`GetTranscript` answering `AccessDeniedException` for a reason no caller could distinguish
from a permissions bug.

### 4.2 A chat input block must carry a prompt, so the flow has two speakers

`ConnectParticipantWithLexBot` documents `PromptId`, `Text`, `SSML` and `Media` as
"Required: No" — all four. The API rejects a block with none of them:

```
At least one of the following properties must be set. Properties:
[Parameters.PromptId, Parameters.Text, Parameters.SSML, Parameters.Media,
 Parameters.LexInitializationData]
```

The same page says `Text` "May be defined statically or dynamically", so `$.External.say`
is legal there. That closes off the design this flow started with — a separate
`MessageParticipant` that speaks, followed by a bare collect block — and leaves two
options: the model answers and then a canned line repeats itself once per turn, or **the
model's answer *is* the next prompt.** This flow takes the second.

Hence two speakers rather than one, enforced by `flow.validate()` against
`SPEAKERS = ["collect_reply", "say_final"]`. Both branches of `check_escalation` need to
carry `$.External.say`: a turn that escalates *leaves* the loop, and a single in-loop
speaker would drop the answer the model had just written — handing the customer to a queue
mid-sentence. `validate()` also rejects any collect block with nothing to say, which is
the invariant the reference does not state.

### 4.3 `StartChatContact` authorizes against the flow, not the contact

`chat_start_policy` began life scoped to `{instance_arn}/contact/*`, which reads plausibly
— the call creates a contact — and is wrong:

```
User: .../northwind-chat-start is not authorized to perform: connect:StartChatContact
on resource: arn:aws:connect:us-west-2:...:instance/<id>/contact-flow/<flow-id>
```

Worth recording because **no review would flag the broken version.** It names one action,
it is scoped to one instance, and it is not `*`. Guessing a resource ARN from the shape of
the object the call *creates* is the mistake. It is now narrowed further, to the specific
flow id rather than `contact-flow/*`: `connect/main.py` already creates the flow before
this role for an unrelated reason, so the id is in hand, and "this role may start a contact
in exactly one flow" is a stronger sentence than "in exactly one instance".

---

## 5. Finding: a database that scales to zero is incompatible with a synchronous contact-centre budget

`infra/data-estate.yaml` sets Aurora Serverless v2 to `MinCapacity: 0` with
`SecondsUntilAutoPause: 3600`. That is the correct cost posture for a lab and the wrong
one for this flow.

A synchronous Lambda block in a Connect flow gets **8 seconds, maximum** — the parameter
is documented as "must be greater than 0, no larger than 8". A cold Aurora resume can
consume most of that before the first `rds-data:ExecuteStatement` returns. The symptom
is not a broken contact centre; it is a contact centre that fails on the **first
identified turn after an idle hour** and works on every turn after it. Unidentified
turns are unaffected, because they never touch the cluster.

**Policy retrieval is not exempt, and an earlier version of this section said it was.**
That was true only of the `keyword` arm, which reads the corpus from S3. On the `kb` arm
`search_policy` goes through Bedrock to a pgvector store that lives *in this same
cluster*, so a policy question is exposed to the identical resume latency — which is why
`agent_tools/kb_retriever.py` has a `VectorStoreResuming` path at all. The two arms have
different blast radii for the same finding, and the one the eval scored higher is the one
that is exposed.

This is a customer data readiness finding, not a bug. Stated as it would be to a
customer: *a data store whose scale-to-zero saves money at rest cannot also serve a
real-time channel with a hard sub-10-second budget; pick one per store, or put a warm
read path in front of the cold one.*

`make connect-status` prints the cluster's current capacity as the last thing it reads.
`make connect-probe` times four turns separately — no tools, customer lookup, policy
retrieval, order lookup — so a blown budget can be attributed to a component rather
than to "the agent".

### What measurement actually found: the cliff is real but currently un-armed

**The cold resume could not be reproduced, and the reason is more interesting than the
finding was.** To force it without waiting an idle hour, `SecondsUntilAutoPause` was
temporarily dropped to its 300-second floor and the cluster left alone for 40 minutes.
It never paused:

* `ServerlessDatabaseCapacity` held **0.5 ACU, flat**, for the entire window — never 0.
* `DatabaseConnections` at 1-minute resolution showed a **23-minute stretch with zero
  connections**, which is more than four consecutive auto-pause intervals.
* Nothing blocks scale-to-zero on paper: `aurora-postgresql 16.14` (the feature needs
  16.3+), `MinCapacity: 0.0`, Performance Insights off, one `db.serverless` member.

Connections also appeared at times when nothing in this project was querying. The likely
explanation is the one visible in the estate: **both Bedrock knowledge bases use this same
cluster as their pgvector store** — `NORTHWIND_KB_V1` and `NORTHWIND_KB_V2` both resolve to
`cluster:northwind-customers` — and brief keep-alive connections from that side reset the
idle timer, too short to register at 1-minute `Maximum` granularity. That attribution is
inference from the connection pattern, not something the API will confirm, and it is
recorded as such.

So the honest statement of the finding is sharper than the original, not weaker:

> The real-time path is currently protected from the scale-to-zero latency cliff **by
> accident** — a side effect of co-locating a vector store with the operational database.
> Nobody decided that, nothing documents it, and no test asserts it. `make kb-teardown`,
> or moving the knowledge bases to their own cluster for perfectly good reasons, re-arms
> the cliff without touching the contact centre at all.

Which is the customer-readiness point in its strongest form: the dangerous configuration is
not the one that is failing, it is the one that is passing for a reason nobody chose. The
mitigation in §6 stands regardless — a warm read path in front of the cold store, decided
deliberately rather than inherited from an unrelated component.

---

## 6. The 8-second budget, and the escape hatch if it does not fit

Connect gives a synchronous flow Lambda 8 seconds and **retries a failing or timed-out
invocation up to three times.** So the same customer message can arrive four times for
one thing the customer said, and the visible symptom of getting that wrong is not an
error — it is a transcript in which the customer said one thing and appears to have said
it twice, with two model answers, the second of which was paid for.

Three things address it:

* `AGENT_TURN_TIMEOUT` is **8**, matching the block. A function allowed to outlive the
  block it was invoked from gets a retry running beside it.
* `ContactState.replayable()` in `orchestrator/store.py` returns the stored answer if
  the same input digest arrives within `RETRY_WINDOW_SECONDS = 30`. Bounded by time
  rather than by a nonce because the Connect event carries no per-invocation id —
  `$.LambdaInvocation.InvocationId` exists in the flow, not in the payload.
* `save()` writes conditionally on the revision read by `load()`, raising
  `ConcurrentTurn` rather than merging two divergent transcripts into a conversation
  neither party had.

### If measurement says a turn cannot fit

**Escape hatch: make `agent_turn` itself the Lex fulfillment hook.** That removes the
Connect Lambda block entirely and raises the ceiling from Connect's 8 seconds to Lex's
30. It is a real gain on a tool-using turn, and it is not the default for a reason worth
paying attention to before taking it:

> **The Lex event does not contain `ContactData`.** No `Attributes`, no
> `InitiationMethod`, no `Channel`. So `_asserted()` and the whole
> asserted-versus-claimed separation in `lambdas/agent_turn/handler.py` would have
> nothing to operate on, and the verified selector would arrive as a session attribute
> the *flow* had copied there. The trust chain would still terminate at
> `StartChatContact` — but the code that makes the distinction visible would be gone,
> replaced by a flow configuration nobody reviews.

Take the hatch only with a measured number to justify it. `make connect-probe` produces
that number.

### The measurement, on a warm cluster

`us-west-2`, Sonnet 5, warm Aurora, four turns in one contact, wall-clock from before
`SendMessage` to the reply reaching the customer:

| turn | what it exercises | seconds |
| --- | --- | --- |
| no tools | model only | 4.21 |
| customer lookup | Aurora via the Data API | 5.92 |
| policy retrieval | Bedrock knowledge base | 6.00 |
| order lookup | DynamoDB GSI | 5.74 |

Every turn fits, with **2.0 s of headroom at worst**. The escape hatch is therefore not
taken. Two things about that margin are worth stating rather than leaving implied:

**The Lambda is not where the time goes.** Over the same run, `northwind-agent-turn`'s own
`REPORT` durations peaked at **5.53 s** with zero `Task timed out`. So roughly 0.5–2.5 s of
each turn is Lex's hop plus the flow's dispatch and delivery — overhead outside the
function, inside the budget. The function's *effective* ceiling is nearer 5.5 s than 8.

**A warm number is the easy half.** §5 is the tail, and it is measured separately.

### The failure that looks like latency and is not

The first clean run of this probe reported 8.40 s and 8.10 s on the last two turns, one of
them landing on the `apologise` branch. The obvious reading — a turn that does not fit —
was wrong. The Lambda logs showed no invocation over 5.53 s and no timeout, and instead:

```
AccessDeniedException ... not authorized to perform: dynamodb:Query on resource:
arn:aws:dynamodb:us-west-2:...:table/northwind-orders-v2/index/customer-orders-index
```

**A DynamoDB table ARN does not authorize a `Query` against that table's index.**
`agent_tools/order.py` and `agent_tools/ticket.py` both reach a customer's rows through a
GSI, `agent_turn_policy` named only the tables, and the handler correctly converted the
exception into "something went wrong on my side" and escalated — per Rule 2, infra faults
are exceptions. The contact therefore *looked slow*, and nothing in the flow, the contact
record, or the timing pointed at IAM.

The grant is now `table/<name>` **and** `table/<name>/index/*` per table. The wildcard is
deliberate and, unusually for `connect/iam.py`, defensible: a secondary index is a
projection of a table this statement already grants `Query` on, so it cannot reach a row the
table grant does not. Enumerating `status-index` and `tracking-index` — which no tool
queries — would buy nothing at the price of a future tool failing in production rather than
in review. `tests/test_flow.py` asserts the pairing over every granted table.

---

## 7. Flow logging: how to turn it on for one test contact, and why not to leave it on

The **first** action in the flow is `UpdateFlowLoggingBehavior` → `Disabled`. This is not
a cost decision. With logging enabled, Connect writes each block's input and output to
CloudWatch Logs, and this flow's blocks carry:

* `$.Lex.SessionAttributes.northwind_user_text` — the customer's own words, and
* `$.External.say` — the model's reply.

That places a copy of the conversation in a log group whose retention has nothing to do
with the 75-minute TTL that `orchestrator/store.py` argues for, and it does it by
default.

**Flow logging needs two switches, not one.** The flow's own
`UpdateFlowLoggingBehavior: Enabled` is a no-op unless the *instance* attribute
`CONTACTFLOW_LOGS` is also `true`, and a programmatically created instance arrives with it
`false`. Flip only the flow and you get exactly what you get with logging off — no log
group, or an existing one at zero bytes — which reads as "the flow ran nothing" and sent
this project chasing §4.1 for longer than it should have.

To debug one contact:

```bash
# 1. Flip the first action to Enabled and redeploy the flow, and turn on the instance
#    attribute the flow-level setting depends on.
#    Note `load_dotenv(".env")` with an explicit path: bare `load_dotenv()` raises an
#    AssertionError inside find_dotenv() when the script is fed on stdin like this,
#    because there is no __file__ to walk up from.
uv run python - <<'PY'
import json, os
from dotenv import load_dotenv
from connect import flow
from load import aws
load_dotenv(".env"); load_dotenv(".env.connect")
connect = aws.client("connect")
instance_id = os.environ["NORTHWIND_CONNECT_INSTANCE_ID"]
flow_id = flow.find_flow(instance_id)
document = json.loads(connect.describe_contact_flow(
    InstanceId=instance_id, ContactFlowId=flow_id)["ContactFlow"]["Content"])
for action in document["Actions"]:
    if action["Type"] == "UpdateFlowLoggingBehavior":
        action["Parameters"]["FlowLoggingBehavior"] = "Enabled"
connect.update_contact_flow_content(
    InstanceId=instance_id, ContactFlowId=flow_id, Content=json.dumps(document))
connect.update_instance_attribute(
    InstanceId=instance_id, AttributeType="CONTACTFLOW_LOGS", Value="true")
print("logging ENABLED (flow + instance) -- debug one contact, then revert. Both.")
PY

# 2. Run the one contact you need.
make connect-probe

# 3. Read it.
aws logs tail /aws/connect/northwind-connect-ai --since 10m

# 4. Put it back — both halves. `make connect` rewrites the flow from connect/flow.py,
#    which is authored with logging Disabled. Nothing in the codebase reverts the
#    instance attribute, so it is done by hand or it stays on.
make connect
uv run python - <<'PY'
import os
from dotenv import load_dotenv
from load import aws
load_dotenv(".env"); load_dotenv(".env.connect")
aws.client("connect").update_instance_attribute(
    InstanceId=os.environ["NORTHWIND_CONNECT_INSTANCE_ID"],
    AttributeType="CONTACTFLOW_LOGS", Value="false")
print("CONTACTFLOW_LOGS -> false")
PY
```

`make connect-status` prints the flow's logging behaviour on every run, and
`flow.validate()` **fails the deploy** if the first action is not
`UpdateFlowLoggingBehavior` → `Disabled`. So the enabled state cannot survive a normal
deploy, which is the intended property: it is a debugging mode you have to re-enter
deliberately, not a setting that drifts on.

Debugging without it is done from the Lambda's own logs, which log lengths and names
rather than values — `lambdas/lex_transcribe/handler.py` logs
`"transcribed %d characters"`, never the characters.

---

## 8. Known gaps

These are real, they are not oversights, and each one is named where it bites.

**No disconnect flow, so nothing calls `store.forget()`.** Deleting a DynamoDB item is
not a flow primitive; it would take a second flow of type `CONTACT_FLOW_DISCONNECT` and
a fourth Lambda whose only job is that one line. As built, **the TTL is the retention
mechanism, not a backstop.** The honest reading of `TTL_SECONDS = 75 * 60` is "how long a
transcript lives after the last turn", not "how long it lives if something goes wrong".
A transcript kept for 75 minutes because nothing deleted it is a different claim from one
kept for 75 minutes on purpose, and in a data-handling review only the first claim is
currently true. Recorded in `orchestrator/store.forget`'s docstring and in the
`ContactSessionsTable` comment in `infra/data-estate.yaml`.

**No agents are staffed, so an escalated contact sits in the queue.** The escalation
branch sets the working queue and transfers; there is nobody to receive it. The
`QueueAtCapacity` and `NoMatchingError` branches produce an authored apology and
disconnect, so the customer is told something either way — but "escalated" means "queued
and abandoned" in this lab, and any demo should say so out loud.

**Chat only; no voice.** `INBOUND_CALLS = False`. Voice would bring a real `ANI` that
Connect asserts itself, which is a *stronger* identity signal than anything in this
phase — and would therefore make the trust-boundary argument in §2 less visible rather
than more. The lab is deliberately configured for the harder case.

**The flow has no `Metadata` block.** Canvas coordinates are generated content and are
not committed. The cost is real: opened in the flow designer, this flow renders as a pile
of unpositioned blocks.

**`connect-status` only enumerates inline policies on the three roles this project
creates.** A managed policy granting `connect:*` to some other role would not appear. The
honest scope is printed with the output.

**There is no real login, so the identified path runs on a stubbed identity.**
`chat_start` fails closed — with no verified identity it returns `NotAuthenticated` and
starts no contact, which is the correct behaviour and also means the identified path cannot
be exercised at all until something supplies one. In this lab that something is
`NORTHWIND_TEST_IDENTITY` in `.env` (gitignored), a JSON object read from **function
configuration** rather than from the request, so no caller can influence it:

```
NORTHWIND_TEST_IDENTITY={"phone": "+1...", "verified_by": "lab_stub_session_token"}
```

It stands in for a validated session token. Two properties are deliberate: it is a customer
that exists in the synthetic estate, so the identified path returns real rows; and it is
**not** the number `tools/probe_connect.py` forges, so the forgery demonstration in §2 shows
one identity's history being read back under another's claim rather than a self-consistent
lookup. Without it set, every probe turn reports `NotAuthenticated` and nothing about the
flow has been tested.

**The probe needs a websocket client, so `websockets` is a dev dependency.** Not a runtime
one: §4.1 is a fact about *clients*, and nothing the agent does opens a socket. It lives in
`[dependency-groups] dev` in `pyproject.toml` and stays out of the Lambda zip, which
`connect/functions.py` builds from an explicit package list rather than an import closure.

---

## 9. Commands

```bash
make connect            # instance, roles, Lambdas, Lex bot, flow — in dependency order
make connect-status     # what is deployed, read from AWS rather than from .env
make connect-probe      # drive a real chat end to end, time it, forge a selector
make connect-teardown   # flow, bot, Lambdas, roles. The instance stays.
make test               # flow invariants, the Lex hook, the IAM policies. No AWS.
```

`make connect`'s order is not cosmetic. Three steps cannot move:

1. `agent_turn` must be **associated with the instance** before the flow that names it is
   created. Connect validates flow content against the instance's associations, and
   rejects an unassociated reference with a message about the flow rather than about the
   association. Note that `lambda:AddPermission` and `connect:AssociateLambdaFunction`
   are two different calls and neither implies the other: the first lets Connect invoke
   the function, the second lets a flow *name* it.
2. The Lex alias must likewise be associated first — `lexbot.ensure` does that as its
   last step for this reason.
3. `chat_start` is deployed **after** the flow, because the flow id is what it passes to
   `StartChatContact`.

`make connect-teardown` deliberately leaves the instance in place: creation is the slow
step (minutes), the alias is a scarce name, and an idle instance is free.
