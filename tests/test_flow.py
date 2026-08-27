"""Unit tests for the contact flow document, the Lex hook, and the three IAM policies.

No AWS. Everything under test here is a pure function that returns a document, which is
the reason these three things are testable at all -- `connect/flow.py`,
`connect/iam.py` and `lambdas/lex_transcribe/handler.py` all build their output in
memory and hand it to a single API call at the end.

The load-bearing test in this file is `test_startchatcontact_appears_in_exactly_one
_policy`. `connect/iam.py`'s opening paragraph makes a claim about the whole phase --
"`connect:StartChatContact` appears in `chat_start_policy` and nowhere else" -- and
until now the only thing enforcing it was that sentence. Widening the grant is a
one-word edit with no other visible consequence, which is precisely the class of change
a test should have to argue with.

The flow tests split into two halves. The positive ones assert the shape the module
docstring describes; the negative ones break the document on purpose, because a
validator that has never rejected anything is a validator with an unknown pass rate.
"""

import json

import pytest

from connect import flow
from connect.config import (
    CONNECT_ASSERTS,
    LEX_CONFIDENCE_THRESHOLD,
    NAMESPACE,
    USER_TEXT_ATTRIBUTE,
    VERIFIED_EMAIL,
    VERIFIED_PHONE,
)
from connect.iam import agent_turn_policy, chat_start_policy, lambda_trust
from connect.lexbot import FALLBACK_INTENT
from lambdas.lex_transcribe.handler import MAX_TEXT, handler, locale_matches

LAMBDA_ARN = "arn:aws:lambda:us-west-2:111122223333:function:northwind-agent-turn"
ALIAS_ARN = "arn:aws:lex:us-west-2:111122223333:bot-alias/ABCDEFGHIJ/KLMNOPQRST"
QUEUE_ARN = "arn:aws:connect:us-west-2:111122223333:instance/i-1/queue/q-1"


@pytest.fixture
def document() -> str:
    return flow.content(
        lambda_arn=LAMBDA_ARN, lex_alias_arn=ALIAS_ARN, queue_arn=QUEUE_ARN
    )


@pytest.fixture
def actions(document: str) -> dict:
    return {a["Identifier"]: a for a in json.loads(document)["Actions"]}


# -- the flow, as built --------------------------------------------------------------


def test_the_built_flow_passes_its_own_validator(document):
    flow.validate(document)


def test_identifiers_satisfy_connects_restrictions(actions):
    """<=50 chars, unique, and none of the twelve reserved characters.

    Uniqueness is implied by the dict, so the assertion is on the count -- a duplicate
    identifier would silently shrink it, and the resulting flow would still deploy.
    """
    forbidden = set("%:(\\/)=$,;[]{}")
    assert len(actions) == len(json.loads(flow.content(
        lambda_arn=LAMBDA_ARN, lex_alias_arn=ALIAS_ARN, queue_arn=QUEUE_ARN
    ))["Actions"])
    for identifier in actions:
        assert len(identifier) <= 50
        assert not (set(identifier) & forbidden), identifier


def test_only_the_two_named_speakers_carry_lambda_output(actions):
    """The invariant the module docstring is built around.

    Asserted on the whole document rather than on the speakers alone: the claim is not
    "these two send model output", it is "nothing else does". Every other
    customer-visible string has to be a literal, so it must not contain a `$.` reference
    at all.

    Two speakers rather than one, and the test pins *which* two and what they have in
    common -- they are the two destinations of `check_escalation`, so a turn goes down
    exactly one of them and the customer hears the reply either way.
    """
    speakers = sorted(
        i
        for i, a in actions.items()
        if str((a.get("Parameters") or {}).get("Text", "")).startswith("$.External.")
    )
    assert speakers == ["collect_reply", "say_final"]
    for identifier in speakers:
        assert actions[identifier]["Parameters"]["Text"] == "$.External.say"

    escalation = actions["check_escalation"]["Transitions"]
    destinations = {escalation["NextAction"]} | {
        c["NextAction"] for c in escalation["Conditions"]
    }
    assert destinations == set(speakers)

    for identifier, action in actions.items():
        if identifier in speakers:
            continue
        text = (action.get("Parameters") or {}).get("Text")
        if not isinstance(text, str):
            continue
        assert "$." not in text, identifier


def test_the_invoke_block_stays_inside_connects_ceiling(actions):
    """8 seconds, synchronous, STRING_MAP. All three are load-bearing.

    A higher time limit is rejected by Connect. A lower one is legal and would abandon
    turns the function was about to finish. ASYNCHRONOUS would return nothing to bind to
    `$.External`, so `say` would send an empty string -- a flow that deploys, runs, and
    says nothing.
    """
    parameters = actions["invoke"]["Parameters"]
    assert parameters["LambdaFunctionARN"] == LAMBDA_ARN
    assert parameters["InvocationTimeLimitSeconds"] == "8"
    assert int(parameters["InvocationTimeLimitSeconds"]) <= 8
    assert parameters["InvocationType"] == "SYNCHRONOUS"
    assert parameters["ResponseValidation"]["ResponseType"] == "STRING_MAP"


def test_the_lambda_receives_the_transcribed_text_and_nothing_else(actions):
    """One invocation attribute, pointing at the session attribute the hook writes.

    Nothing else is passed. The contact attributes the handler reads as evidence arrive
    in `ContactData` because Connect puts them there; passing one explicitly would make
    it indistinguishable from a value the flow had chosen, which is the distinction
    `_asserted()` exists to preserve.
    """
    attributes = actions["invoke"]["Parameters"]["LambdaInvocationAttributes"]
    assert attributes == {"user_text": f"$.Lex.SessionAttributes.{USER_TEXT_ATTRIBUTE}"}


COLLECTORS = ("collect_opening", "collect_retry", "collect_reply")


def test_every_collect_block_blanks_the_text_every_iteration(actions):
    """Fails closed. The most important line in the flow that looks like a no-op.

    If the hook does not run on some iteration -- a Lex build regression, a hook that is
    `enabled` but not `active` -- a stale session attribute would still be sitting there
    from the previous turn, and the agent would confidently re-answer the last question
    as though the customer had repeated it. Blanking it turns that into an empty
    `user_text` and a `FlowConfigurationError`, which is visible.

    Checked on all three collect blocks rather than one, because three blocks is exactly
    the shape in which one of them quietly gets edited and the other two do not.
    """
    assert {i for i, a in actions.items()
            if a["Type"] == "ConnectParticipantWithLexBot"} == set(COLLECTORS)
    for identifier in COLLECTORS:
        parameters = actions[identifier]["Parameters"]
        assert parameters["LexSessionAttributes"] == {USER_TEXT_ATTRIBUTE: ""}, identifier
        assert parameters["LexV2Bot"] == {"AliasArn": ALIAS_ARN}, identifier
        # See `connect/flow.py`: `InitialMessage` resolves to `$.Media.InitialMessage`,
        # and a contact that does not carry one sends the block down its error branch.
        assert "LexInitializationData" not in parameters, identifier


def test_every_collect_block_has_something_to_say(actions):
    """The constraint that shaped the flow, and the reference gets it wrong.

    `ConnectParticipantWithLexBot` documents `Text`, `SSML`, `PromptId` and `Media` as
    "Required: No" -- all four. The API rejects a block carrying none of them with "At
    least one of the following properties must be set", which cost a deploy to discover.
    So this asserts the real rule rather than the documented one, and `Text` specifically:
    `SSML` and `PromptId` are voice-only and `Media` is audio, so on a chat contact `Text`
    is not one of four options, it is the only one.
    """
    for identifier in COLLECTORS:
        parameters = actions[identifier]["Parameters"]
        assert parameters["Text"].strip(), identifier
        assert not {"SSML", "PromptId", "Media"} & set(parameters), identifier


def test_the_intent_branch_is_a_compare_block_not_a_lex_condition(actions):
    """Deliberate, and documented in the flow: the Lex block's `Conditions` are unused.

    The action-syntax reference lists only `NextAction` and `Errors` for
    `ConnectParticipantWithLexBot` while the block's own page shows a
    `NoMatchingCondition` error, so the branch is made one action later where the syntax
    is unambiguous.
    """
    for identifier in COLLECTORS:
        assert actions[identifier]["Transitions"]["Conditions"] == [], identifier
    compare = actions["check_intent"]
    assert compare["Type"] == "Compare"
    assert compare["Parameters"]["ComparisonValue"] == "$.Lex.IntentName"
    conditions = compare["Transitions"]["Conditions"]
    assert [c["Condition"]["Operands"] for c in conditions] == [[FALLBACK_INTENT]]
    assert [c["NextAction"] for c in conditions] == ["invoke"]
    # And the didn't-catch-that path stays inside the loop. A customer whose message Lex
    # mishandled has not asked for a human and should not get one.
    assert compare["Transitions"]["NextAction"] == "collect_retry"


def test_only_an_undeliverable_message_may_disconnect_without_saying_anything(actions):
    """A contact that ends mid-sentence is the worst available failure.

    The customer cannot tell a bug from being hung up on, so every terminal path goes
    through a MessageParticipant block first -- with exactly one class of exception, and
    naming it is the point of the test. When a *MessageParticipant* block itself errors,
    the participant cannot be sent text at all; sending more text is not an available
    remedy. Any other block reaching `disconnect` through an error branch is a silent
    hang-up and this fails.
    """
    for identifier, action in actions.items():
        for error in action["Transitions"].get("Errors") or []:
            if actions[error["NextAction"]]["Type"] != "DisconnectParticipant":
                continue
            assert action["Type"] == "MessageParticipant", (
                f"{identifier}/{error['ErrorType']} disconnects without a message"
            )

    # And the two branches that *do* end the contact do so after an authored line.
    for identifier in ("queue_full", "timeout_goodbye"):
        assert actions[identifier]["Type"] == "MessageParticipant"
        assert actions[identifier]["Transitions"]["NextAction"] == "disconnect"
        assert actions[identifier]["Parameters"]["Text"].strip()


def test_a_lambda_failure_becomes_a_human_and_not_an_apology_loop(actions):
    """`apologise` routes to the queue, not back into the loop.

    Retrying a broken turn produces the same failure with a customer who has now typed
    twice. The escalation branch exists; a failure is what it is for.
    """
    assert actions["invoke"]["Transitions"]["Errors"] == [
        {"ErrorType": "NoMatchingError", "NextAction": "apologise"}
    ]
    assert actions["apologise"]["Transitions"]["NextAction"] == "set_queue"


def test_escalation_routes_on_the_contract_value_not_on_prose(actions):
    """`$.External.escalation`, compared against one literal.

    `required` transfers. `none` and `offered` both keep listening, and they arrive there
    through the default transition rather than through two more conditions -- so a fourth
    escalation value added to the contract later keeps the conversation alive instead of
    matching nothing and falling off the end.
    """
    compare = actions["check_escalation"]
    assert compare["Parameters"]["ComparisonValue"] == "$.External.escalation"
    assert [c["Condition"]["Operands"] for c in compare["Transitions"]["Conditions"]] == [
        [flow.ESCALATION_REQUIRED]
    ]
    assert compare["Transitions"]["NextAction"] == "collect_reply"


def test_an_escalating_turn_still_delivers_the_reply(actions):
    """The regression that collapsing `say` into the collect blocks would have introduced.

    Delivering the model's reply as the *next prompt* works for every turn that has a next
    prompt. An escalating turn does not: it leaves the loop, so a single speaker inside the
    loop would compute a reply, pay for it, and drop it -- the customer would go from their
    own question straight to `HANDOFF`. `say_final` is the reason that does not happen, and
    the order matters: reply, then the handoff line, then the transfer.
    """
    required = next(
        c["NextAction"]
        for c in actions["check_escalation"]["Transitions"]["Conditions"]
        if c["Condition"]["Operands"] == [flow.ESCALATION_REQUIRED]
    )
    assert required == "say_final"
    assert actions["say_final"]["Parameters"]["Text"] == "$.External.say"
    assert actions["say_final"]["Transitions"]["NextAction"] == "set_queue"
    assert actions["set_queue"]["Transitions"]["NextAction"] == "handoff"
    assert actions["handoff"]["Transitions"]["NextAction"] == "transfer"


def test_the_flow_holds_no_conversation_state(document):
    """No `UpdateContactAttributes` anywhere. The transcript lives in DynamoDB.

    A flow that accumulated turns in contact attributes would be a second copy of the
    conversation with a different lifetime from the 75-minute TTL, and one the handler's
    `_asserted()` filter would have to start distinguishing from evidence.
    """
    types = {a["Type"] for a in json.loads(document)["Actions"]}
    assert "UpdateContactAttributes" not in types


def test_logging_is_disabled_in_the_first_action(document):
    parsed = json.loads(document)
    start = next(a for a in parsed["Actions"] if a["Identifier"] == parsed["StartAction"])
    assert start["Type"] == "UpdateFlowLoggingBehavior"
    assert start["Parameters"] == {"FlowLoggingBehavior": "Disabled"}


def test_no_metadata_block(document):
    """Canvas coordinates are generated content and are not committed here."""
    assert "Metadata" not in json.loads(document)


# -- the validator, given something broken --------------------------------------------


def _mutate(fn) -> str:
    parsed = json.loads(
        flow.content(lambda_arn=LAMBDA_ARN, lex_alias_arn=ALIAS_ARN, queue_arn=QUEUE_ARN)
    )
    fn(parsed, {a["Identifier"]: a for a in parsed["Actions"]})
    return json.dumps(parsed)


def test_validate_rejects_a_dangling_transition():
    def break_it(parsed, actions):
        actions["invoke"]["Transitions"]["NextAction"] = "chekc_escalation"

    with pytest.raises(ValueError, match="do not exist"):
        flow.validate(_mutate(break_it))


def test_validate_rejects_an_unreachable_action():
    """The typo Connect would accept.

    Pointing everything that reaches `collect_retry` at `collect_opening` instead leaves a
    valid graph in which one authored prompt can never be shown -- and, worse, in which a
    misunderstood message replays the greeting. Nothing in Connect objects.
    """
    def break_it(parsed, actions):
        for action in parsed["Actions"]:
            transitions = action["Transitions"]
            if transitions.get("NextAction") == "collect_retry":
                transitions["NextAction"] = "collect_opening"
            for error in transitions.get("Errors") or []:
                if error["NextAction"] == "collect_retry":
                    error["NextAction"] = "collect_opening"

    with pytest.raises(ValueError, match="nothing transitions to"):
        flow.validate(_mutate(break_it))


def test_validate_rejects_a_third_action_that_can_speak_for_the_model():
    def break_it(parsed, actions):
        actions["handoff"]["Parameters"]["Text"] = "$.External.say"

    with pytest.raises(ValueError, match="may send Lambda output"):
        flow.validate(_mutate(break_it))


def test_validate_rejects_a_collect_block_with_nothing_to_say():
    """The failure the reference invites, caught locally instead of by the API.

    Deleting `Text` from a collect block is what reading "Required: No" four times over
    leads to, and Connect's own rejection names `Actions[2]` rather than an identifier.
    """
    def break_it(parsed, actions):
        del actions["collect_retry"]["Parameters"]["Text"]

    with pytest.raises(ValueError, match="collects input without a prompt"):
        flow.validate(_mutate(break_it))


def test_validate_rejects_flow_logging_left_on():
    def break_it(parsed, actions):
        actions["logging"]["Parameters"]["FlowLoggingBehavior"] = "Enabled"

    with pytest.raises(ValueError, match="disable flow logging"):
        flow.validate(_mutate(break_it))


# -- the Lex fulfillment hook ---------------------------------------------------------


def lex_event(text: str, **session) -> dict:
    return {
        "inputTranscript": text,
        "sessionId": "session-1",
        "bot": {"localeId": "en_US"},
        "sessionState": {"intent": {"name": FALLBACK_INTENT, "state": "InProgress"}, **session},
    }


def test_the_hook_writes_the_transcript_and_closes_the_intent():
    result = handler(lex_event("where is my order"), None)
    state = result["sessionState"]
    assert state["sessionAttributes"][USER_TEXT_ATTRIBUTE] == "where is my order"
    assert state["dialogAction"] == {"type": "Close"}
    assert state["intent"]["state"] == "Fulfilled"
    assert state["intent"]["name"] == FALLBACK_INTENT


def test_the_hook_says_nothing():
    """No `messages`. The flow is the only thing that talks to the customer."""
    assert "messages" not in handler(lex_event("hello"), None)


def test_the_hook_preserves_inbound_session_attributes():
    """Lex merges nothing: the returned map *is* the session state.

    The flow passes `LexSessionAttributes` in on every iteration, so dropping the
    inbound map would discard whatever the current turn was configured with.
    """
    result = handler(
        lex_event("hi", sessionAttributes={"carried": "value", USER_TEXT_ATTRIBUTE: "stale"}),
        None,
    )
    attributes = result["sessionState"]["sessionAttributes"]
    assert attributes["carried"] == "value"
    assert attributes[USER_TEXT_ATTRIBUTE] == "hi"


def test_the_hook_truncates_at_lexs_own_limit():
    result = handler(lex_event("x" * (MAX_TEXT + 500)), None)
    assert len(result["sessionState"]["sessionAttributes"][USER_TEXT_ATTRIBUTE]) == MAX_TEXT


def test_an_empty_utterance_produces_an_empty_string_not_a_missing_key():
    """Fail closed, and fail closed *downstream*.

    An absent key would make `agent_turn` raise `KeyError` inside the 8-second block;
    an empty string reaches the handler's own `FlowConfigurationError`, which is the
    error that names the actual problem.
    """
    result = handler({"sessionState": {}}, None)
    assert result["sessionState"]["sessionAttributes"][USER_TEXT_ATTRIBUTE] == ""


def test_locale_matches_defaults_to_true_when_the_event_says_nothing():
    assert locale_matches({"bot": {"localeId": "en_US"}})
    assert locale_matches({})
    assert not locale_matches({"bot": {"localeId": "es_US"}})


# -- the three policies ---------------------------------------------------------------


ESTATE = {
    "tables": {
        "sessions": "northwind-contact-sessions",
        "actions": "northwind-agent-actions",
        "orders": "northwind-orders-v2",
        "tickets": "northwind-tickets-v2",
    },
    "bucket": "northwind-policies-111122223333-us-west-2",
    "cluster_arn": "arn:aws:rds:us-west-2:111122223333:cluster:northwind-customers",
    "secret_arn": "arn:aws:secretsmanager:us-west-2:111122223333:secret:rds!cluster-x-AbCdEf",
    "knowledge_base_ids": ["KB1V1KB1V1", "KB2V2KB2V2"],
}
INSTANCE_ARN = "arn:aws:connect:us-west-2:111122223333:instance/i-1"
FLOW_ID = "11111111-2222-3333-4444-555555555555"


def _actions_of(policy: dict) -> list[str]:
    out = []
    for statement in policy["Statement"]:
        action = statement["Action"]
        out += [action] if isinstance(action, str) else action
    return out


def test_startchatcontact_appears_in_exactly_one_policy():
    """The claim `connect/iam.py` opens with, as an assertion.

    Checked two ways, because there are two ways to widen it. An explicit
    `connect:StartChatContact` on the turn role is the obvious one; a wildcard that
    happens to cover it is the one that arrives as "just simplifying the policy".
    """
    turn = agent_turn_policy("111122223333", "us-west-2", **ESTATE)
    start = chat_start_policy(INSTANCE_ARN, FLOW_ID)

    assert _actions_of(start) == ["connect:StartChatContact"]
    for action in _actions_of(turn):
        assert action != "connect:StartChatContact"
        assert not action.startswith("connect:")
        assert action != "*"


def test_no_policy_says_resource_star():
    for policy in (
        agent_turn_policy("111122223333", "us-west-2", **ESTATE),
        chat_start_policy(INSTANCE_ARN, FLOW_ID),
    ):
        for statement in policy["Statement"]:
            resource = statement["Resource"]
            resources = [resource] if isinstance(resource, str) else resource
            assert "*" not in resources, statement.get("Sid")


def test_chat_start_is_scoped_to_one_flow():
    """Not `*`, not the instance, and not `contact/*` -- which is what this said first.

    Connect authorizes `StartChatContact` against the *flow*, so `{instance}/contact/*`
    is a policy that passes review and denies at runtime. Pinned to the literal ARN shape
    rather than to a prefix because the whole failure was a plausible-looking resource
    path, and a test that only checked the prefix would have passed on the broken one.
    """
    statement = chat_start_policy(INSTANCE_ARN, FLOW_ID)["Statement"][0]
    assert statement["Resource"] == f"{INSTANCE_ARN}/contact-flow/{FLOW_ID}"
    assert statement["Resource"].startswith("arn:aws:connect:")
    # No wildcard at all: a second flow added to this instance later does not inherit the
    # one grant that makes a contact attribute worth believing.
    assert "*" not in statement["Resource"]


def test_chat_start_holds_no_participant_permissions():
    """The participant endpoint authenticates with the token, not with SigV4.

    A `connectparticipant:*` grant here would be a permission nothing calls, which is
    the kind that survives review because it looks related to the thing next to it.
    """
    assert not any(a.startswith("connectparticipant:") for a in _actions_of(chat_start_policy(INSTANCE_ARN, FLOW_ID)))


def test_the_turn_role_cannot_write_contact_attributes():
    """Otherwise the trust boundary is a loop.

    A function that can call `UpdateContactAttributes` can write
    `northwind_verified_phone`, and then the attribute it reads as evidence is an
    attribute it could have set itself.
    """
    actions = _actions_of(agent_turn_policy("111122223333", "us-west-2", **ESTATE))
    assert "connect:UpdateContactAttributes" not in actions


def _resources_of(policy: dict) -> list[str]:
    return [
        r
        for statement in policy["Statement"]
        for r in ([statement["Resource"]] if isinstance(statement["Resource"], str) else statement["Resource"])
    ]


def _table_name(arn: str) -> str:
    """The table out of a table *or* index ARN.

    Not `rsplit("/", 1)`, which this used and which returns `*` for
    `table/northwind-orders-v2/index/*` -- so the v1 check below silently skipped every
    index ARN while still passing. A test that stops checking when the input shape grows
    is worse than one that fails.
    """
    return arn.split(":table/", 1)[1].split("/", 1)[0]


def test_the_turn_role_cannot_reach_the_pre_remediation_tables():
    """`remediate/`'s "never write to v1" argued by IAM instead of by care."""
    resources = _resources_of(agent_turn_policy("111122223333", "us-west-2", **ESTATE))
    tables = [r for r in resources if ":table/" in r]
    assert tables, "expected some DynamoDB resources"
    for arn in tables:
        name = _table_name(arn)
        if name.startswith(("northwind-orders", "northwind-tickets")):
            assert name.endswith("-v2"), arn


def test_every_granted_table_also_grants_its_indexes():
    """A table ARN does not authorize a Query against that table's index.

    This is the whole of finding F-4. `agent_tools/order.py` and `agent_tools/ticket.py`
    reach a customer's rows through a GSI, the policy named only the tables, and the
    result was an AccessDeniedException on
    `table/northwind-orders-v2/index/customer-orders-index` -- inside a handler that
    converts an exception into "something went wrong on my side" and escalates. The
    contact looked slow. Nothing in the flow, the contact record or the timing pointed at
    IAM.

    Asserted as a pairing over *every* granted table rather than for the two indexes in
    use, so adding a table to `_estate()` without its indexes fails here rather than in a
    live chat.
    """
    resources = _resources_of(agent_turn_policy("111122223333", "us-west-2", **ESTATE))
    granted = {r for r in resources if ":table/" in r}
    tables = {r for r in granted if "/index/" not in r}
    assert tables, "expected some DynamoDB tables"
    for table in tables:
        assert f"{table}/index/*" in granted, f"{table} has no index grant"


def test_the_turn_role_gets_retrieve_and_not_retrieve_and_generate():
    """The prompt stays in `orchestrator/`, where Phase 5 can vary it."""
    actions = _actions_of(agent_turn_policy("111122223333", "us-west-2", **ESTATE))
    assert "bedrock:Retrieve" in actions
    assert "bedrock:RetrieveAndGenerate" not in actions


def test_a_missing_knowledge_base_omits_the_statement_rather_than_widening_it():
    """No knowledge bases yet means no `bedrock:Retrieve`, not `Resource: "*"`."""
    estate = {**ESTATE, "knowledge_base_ids": []}
    actions = _actions_of(agent_turn_policy("111122223333", "us-west-2", **estate))
    assert "bedrock:Retrieve" not in actions


def test_inference_profiles_carry_their_underlying_models_in_three_regions():
    """The `us.` prefix's actual cost, asserted.

    Granting the profile alone produces an AccessDenied naming a region nobody
    configured, at whatever hour Bedrock's capacity shifted.
    """
    policy = agent_turn_policy("111122223333", "us-west-2", **ESTATE)
    statement = next(s for s in policy["Statement"] if s["Sid"] == "ThreeModelsAndTheirProfiles")
    profiles = [r for r in statement["Resource"] if ":inference-profile/" in r]
    bases = [r for r in statement["Resource"] if ":foundation-model/" in r]
    assert profiles
    assert len(bases) == len(profiles) * 3
    for arn in bases:
        assert "/us." not in arn, f"a foundation-model ARN must not carry the profile prefix: {arn}"
    assert "bedrock:Converse" not in _actions_of(policy)


def test_lambda_trust_is_the_service_and_nothing_else():
    statement = lambda_trust()["Statement"][0]
    assert statement["Principal"] == {"Service": "lambda.amazonaws.com"}
    assert statement["Action"] == "sts:AssumeRole"


# -- the namespace, and what Connect asserts ------------------------------------------


def test_namespaced_keys_use_characters_startchatcontact_accepts():
    """"Attribute keys can include only alphanumeric, dash, and underscore characters."

    The `northwind:` prefix this started as would have been rejected at the API, which
    is worth a test because the obvious namespace separator is the one Connect reserves
    for itself.
    """
    for key in (VERIFIED_PHONE, VERIFIED_EMAIL, USER_TEXT_ATTRIBUTE):
        assert key.startswith(NAMESPACE)
        assert key.replace("-", "").replace("_", "").isalnum(), key


def test_connect_asserts_holds_no_namespaced_key():
    """The two lists must not overlap.

    `CONNECT_ASSERTS` is what Connect populates itself. A namespaced key appearing there
    would mean the handler treated a participant-supplied attribute as a fact about the
    contact -- the exact confusion the split exists to prevent.
    """
    assert not any(name.startswith(NAMESPACE) for name in CONNECT_ASSERTS)
    assert "Attributes" not in CONNECT_ASSERTS


def test_the_bot_is_configured_to_understand_nothing():
    """0.90, not Lex's default 0.40. The fallback is the destination, not the failure."""
    assert LEX_CONFIDENCE_THRESHOLD >= 0.9


# -- paging ---------------------------------------------------------------------------


LEX_LIST_OPERATIONS = (
    "list_bots",
    "list_intents",
    "list_bot_locales",
    "list_bot_aliases",
    "list_bot_versions",
)


def test_no_lexv2_list_operation_has_a_botocore_paginator():
    """The reason `lexbot.pages` exists, asserted rather than remembered.

    This one is a note-to-self with teeth. `client.get_paginator("list_bots")` raises
    `OperationNotPageableError` for every list call on `lexv2-models`, which is not true
    of `connect`, `s3` or `bedrock-agent` in this project -- so the habit formed
    everywhere else is wrong in exactly this one module.

    If botocore ever ships the paginators, this test fails and the helper can go. That is
    the intended outcome, and a failure here means "delete some code", not "fix a bug".

    Uses botocore's own model rather than a live client, so it needs no credentials.
    """
    import botocore.session

    model = botocore.session.get_session().get_paginator_model("lexv2-models")
    for operation in LEX_LIST_OPERATIONS:
        name = "".join(part.title() for part in operation.split("_"))
        with pytest.raises(ValueError):
            model.get_paginator(name)


def test_lexbot_calls_no_paginator():
    """Static check on the module source. Cheap, and it fails on the reintroduction.

    The bug this replaces was not a wrong page size -- it was an exception on the first
    call, in the middle of a partly-completed deploy. Grepping the source is a blunt
    instrument, and it is the right one here: the property being defended is "this module
    never asks for a paginator", which is exactly a syntactic property.
    """
    import inspect

    from connect import lexbot

    source = inspect.getsource(lexbot)
    offenders = [
        line.strip()
        for line in source.splitlines()
        if "get_paginator" in line and not line.strip().startswith(("#", "*", "`"))
        and "raises" not in line
    ]
    assert not offenders, offenders
