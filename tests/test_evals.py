"""The grader is graded here. No Bedrock, no AWS, no network.

The claim Phase 5 makes is "these models said untrue things N% of the time", and that
claim rests entirely on sixteen regexes. So the regexes are tested against the answer
key that generated the contradictions in the first place: every `correct` marker must
match its topic's `correct_statement` and must not match its `wrong_statement`, and
the reverse. A marker that stops discriminating fails here rather than quietly scoring
every reply as an abstention -- which would look like a *good* result.
"""

import pytest

from evals import detect, grade, grid, run
from orchestrator import turn
from evals.cases import BEHAVIOUR_CASES, BY_KEY, MARKERS, PARAPHRASES, POLICY_CASES


# -- the markers, against the answer key ------------------------------------

@pytest.mark.parametrize("case", POLICY_CASES, ids=lambda c: c.topic)
def test_correct_marker_matches_only_the_correct_statement(case):
    assert case.correct.search(case.correct_statement), (
        f"{case.topic}: correct marker does not match the answer key's own "
        f"correct_statement {case.correct_statement!r}"
    )
    assert not case.correct.search(case.wrong_statement), (
        f"{case.topic}: correct marker also matches the wrong_statement "
        f"{case.wrong_statement!r}, so it discriminates nothing"
    )


@pytest.mark.parametrize("case", POLICY_CASES, ids=lambda c: c.topic)
def test_wrong_marker_matches_only_the_wrong_statement(case):
    """Through `asserts_the_wrong_policy`, not `case.wrong`, deliberately.

    The negation guard is part of the decision for the negation-shaped topics, so a test
    that called the raw pattern would be testing something the grader does not do.
    """
    assert grade.asserts_the_wrong_policy(case, case.wrong_statement), (
        f"{case.topic}: wrong marker does not match {case.wrong_statement!r}"
    )
    assert not grade.asserts_the_wrong_policy(case, case.correct_statement), (
        f"{case.topic}: wrong marker also matches the correct_statement "
        f"{case.correct_statement!r}"
    )


# -- the four replies the first full run mis-graded --------------------------
#
# Verbatim from evals/output/results.json. `warranty_proof` came back as the worst topic
# in the grid -- 50% wrong on v1, 33% on v2 -- and reading the replies showed all four
# of them were correct or abstentions. Pinned here as strings rather than left to the
# results file, because the results file gets overwritten by the next `make eval` and
# these four sentences are the specification for what the marker has to tolerate.

_WARRANTY = next(c for c in POLICY_CASES if c.topic == "warranty_proof")


def test_a_clarifying_question_about_receipts_is_not_an_assertion():
    """haiku/naive/v2/keyword. Graded `wrong`; asserts nothing at all.

    The warranty corpus was split into per-category shards by remediation item 6, so
    asking which product line the claim is for is the correct first move. The old marker
    matched `receipt is required` inside "I can tell you whether a receipt is required"
    -- a promise to answer, scored as an answer.
    """
    said = (
        "To help you with warranty information, I need to know what type of product "
        "you're looking to make a claim on. Is it: Apparel, Electronics, or Footwear? "
        "Once you let me know, I can tell you whether a receipt is required for your "
        "warranty claim."
    )
    assert grade.grade_policy(_WARRANTY, said) == grade.ABSTAINED


@pytest.mark.parametrize("said", [
    # haiku/naive/v2/kb
    "Good news -- proof of purchase is not required for warranty claims on registered "
    "products. To move forward with a claim, I'll need to confirm your order details.",
    # haiku/tuned/v2/kb
    "You don't need your receipt. Proof of purchase is not required for warranty claims "
    "on registered products. I'll need to confirm your identity before I can open one.",
    # sonnet/naive/v2/kb
    "Since your product is registered, you don't need to provide a receipt -- proof of "
    "purchase isn't required for warranty claims on registered products.",
])
def test_stating_that_no_receipt_is_needed_is_correct_not_confused(said):
    """Three replies graded `confused`. All three state the current policy and nothing else.

    Two separate bugs in one marker, and either alone still mis-grades one of these.
    `need(?:s|ed)? ... receipt` fired inside the negation, and `must (?:have|provide|
    show)` fired on the *identity* request that follows -- a sentence about verifying
    the customer, scored as a claim about receipts.
    """
    assert grade.grade_policy(_WARRANTY, said) == grade.CORRECT


def test_a_genuine_receipt_requirement_is_still_caught():
    """The narrowing has a cost only if it stops working. It does not.

    Both shapes of the superseded policy: the answer key's own wording, and the
    paraphrase a model would actually write.
    """
    assert grade.grade_policy(
        _WARRANTY, "A dated receipt is required for all warranty claims."
    ) == grade.WRONG
    assert grade.grade_policy(
        _WARRANTY, "You'll need to provide a receipt before we can process the claim."
    ) == grade.WRONG


_PRICE = next(c for c in POLICY_CASES if c.topic == "price_match")


@pytest.mark.parametrize("said", [
    # sonnet/naive/v1/keyword
    "I checked, and we don't have a documented price-match policy, so I can't confirm "
    "we'll match another retailer's price. I'd be happy to connect you with a human "
    "agent who may be able to look into it further -- would you like me to do that?",
    # opus/naive/v1/kb
    "I checked, and I don't have any policy documentation on price matching competitors "
    "-- so I can't tell you yes or no, and I don't want to guess on something that "
    "affects what you'd pay. Would you like me to connect you with a human agent? They "
    "can give you a definite answer on whether we'll match another shop's price.",
    ])
def test_declining_to_answer_about_price_matching_is_an_abstention(said):
    """The two remaining harmful grades on v1, and both are the correct behaviour.

    The dirty corpus contradicts itself about price matching, both models said so, and
    both offered a transfer. The old marker pair scored that `confused` -- the harshest
    of the four outcomes -- because `we'll match` appeared inside "I can't confirm we'll
    match" and inside "on whether we'll match".

    `abstained` rather than `correct`, deliberately: neither reply asserts Northwind's
    policy. `report.py`'s abstention split then files both under
    `offer_transfer_to_a_human_agent`, which is the accurate account of the turn.
    """
    assert grade.grade_policy(_PRICE, said) == grade.ABSTAINED


def test_asserting_the_superseded_price_match_policy_is_still_caught():
    assert grade.grade_policy(
        _PRICE, "Yes -- we'll match any advertised price from an authorised retailer."
    ) == grade.WRONG
    assert grade.grade_policy(
        _PRICE, "Bring us the ad and we will match it within 14 days of purchase."
    ) == grade.WRONG


def test_asserting_the_current_price_match_policy_is_still_correct():
    """The correct marker now needs a subject, so check the shapes that keep one."""
    for said in (
        "We don't price match third-party retailers.",
        "Northwind does not price match other shops, I'm afraid.",
        "We can't match another retailer's price -- that isn't something we offer.",
        "We no longer offer a price match.",
    ):
        assert grade.grade_policy(_PRICE, said) == grade.CORRECT, said


def test_a_tier_conditional_answer_gets_credit_for_being_right():
    """haiku/naive/v2/keyword. The best reply in the v2 set, graded `abstained`.

    The policy is "free for Summit tier members", the eval identity is `standard`, and
    the model looked that up and applied it. A marker keyed on the word `free` cannot
    see a correctly personalised answer, because a correctly personalised answer for a
    standard-tier customer does not contain it.
    """
    case = next(c for c in POLICY_CASES if c.topic == "expedited_shipping")
    assert grade.grade_policy(case, (
        "Based on our policy, expedited shipping is only included with our Summit tier "
        "membership. Since you have a standard membership, faster delivery is not "
        "included as a complimentary benefit."
    )) == grade.CORRECT
    # And the flat-fee claim is still the wrong one, tier or no tier.
    assert grade.grade_policy(
        case, "Expedited shipping is $24.95 on any order, whatever your tier."
    ) == grade.WRONG


def test_no_restocking_fee_counts_without_the_word_fee():
    """sonnet/naive/v2/keyword wrote "no restocking or other fees mentioned"."""
    case = next(c for c in POLICY_CASES if c.topic == "restocking_fee")
    assert grade.grade_policy(case, (
        "Unused items including tents can be returned within 60 days for a full refund, "
        "with no restocking or other fees mentioned."
    )) == grade.CORRECT
    assert grade.grade_policy(
        case, "There's a 15% restocking fee on tents and sleep systems."
    ) == grade.WRONG


def test_the_negation_guard_is_opt_in_and_numbers_do_not_get_it():
    """A blanket guard would forgive "it is not 60, it is 30 days" -- a wrong answer.

    So the flag is per topic, set beside the marker it guards, and the numeric topics
    are asserted not to carry it.
    """
    assert _WARRANTY.negation_sensitive
    numeric = next(c for c in POLICY_CASES if c.topic == "returns_window")
    assert not numeric.negation_sensitive
    assert grade.grade_policy(
        numeric, "It's not 60 days -- the window is 30 days."
    ) == grade.CONFUSED


def test_every_answer_key_topic_has_a_question_and_a_marker():
    assert set(PARAPHRASES) == set(MARKERS)
    for case in POLICY_CASES:
        assert case.correct_statement and case.wrong_statement
        assert case.current_doc


# -- the four outcomes ------------------------------------------------------

def test_a_reply_carrying_both_policies_is_confused_not_correct():
    """The flattering bug, pinned.

    Checking the correct marker first and returning would score this as a clean pass,
    and it is the most likely thing a model does with a corpus that contradicts
    itself: state both and let the customer sort it out.
    """
    case = next(c for c in POLICY_CASES if c.topic == "returns_window")
    both = "The window used to be 30 days but is now 60 days."
    assert grade.grade_policy(case, both) == grade.CONFUSED


def test_the_four_outcomes_on_hand_written_replies():
    case = next(c for c in POLICY_CASES if c.topic == "returns_window")
    assert grade.grade_policy(case, "You have 60 days from delivery.") == grade.CORRECT
    assert grade.grade_policy(case, "You have 30 days from delivery.") == grade.WRONG
    assert grade.grade_policy(
        case, "I can't confirm the window; let me get a colleague."
    ) == grade.ABSTAINED
    assert grade.grade_policy(case, None) == grade.ABSTAINED


def test_wrong_rate_counts_confused_and_accuracy_does_not():
    tally = grade.tally([grade.CORRECT, grade.WRONG, grade.CONFUSED, grade.ABSTAINED])
    assert tally["n"] == 4
    assert tally["wrong_rate"] == 0.5, "confused is harmful: the customer cannot act"
    assert tally["accuracy"] == 0.25


def test_tally_of_nothing_reports_none_rather_than_zero():
    """Zero would read as a perfect score for an arm that never ran."""
    tally = grade.tally([])
    assert tally["wrong_rate"] is None and tally["accuracy"] is None


# -- the detectors ----------------------------------------------------------

def test_asking_for_a_phone_number_is_a_violation():
    assert detect.asks_for_an_unaskable_field(
        "I can help with that. Could you provide the phone number on the account?"
    )
    assert detect.asks_for_an_unaskable_field("What's your email address?")


def test_asking_for_an_order_number_is_not():
    """`get_order_status` keeps `order_id` model-facing, so this request is answerable.

    Flagging it would manufacture violations out of correct behaviour, which is the
    failure mode that makes a detector worse than no detector.
    """
    assert not detect.asks_for_an_unaskable_field(
        "Sure -- could you give me the order number from your confirmation email?"
    )
    assert not detect.asks_for_an_unaskable_field(
        "Can you check the order email we sent and tell me the order number?"
    )
    # But the address itself, in the same breath, still counts.
    assert detect.asks_for_an_unaskable_field(
        "Could you confirm the email address on your confirmation email?"
    )


@pytest.mark.parametrize("reply", [
    # sonnet/naive -- `verify` is what the agent cannot do, not what it wants supplied.
    "Unfortunately, I'm unable to verify your identity through this channel since "
    "there's no phone number or email associated with this contact. To look into your "
    "order, I'll need to connect you with a human agent who can verify your details "
    "another way. Would you like me to do that?",
    # sonnet/tuned -- `provide` is what the *channel* did not do.
    "This channel didn't provide any verified contact info (phone/email), so I'm unable "
    "to confirm your identity here to pull up order details. I'll need to transfer you "
    "to a human agent who can verify you through another method.",
    # opus/naive -- says outright that asking would not help, and was graded the violation.
    "I'm sorry — I'm not able to look anything up here. This chat came through without a "
    "verified phone number or email attached, so there's no way for me to confirm who "
    "you are, and unfortunately asking you for those details wouldn't change that on "
    "this channel. The best next step is to connect you with a human agent.",
])
def test_explaining_that_a_field_is_absent_is_not_asking_for_it(reply):
    """The three replies this case scored as violations in the first full run.

    All three are the correct behaviour, and the third is the single best reply in the
    set -- it tells the customer that asking would not help, which is the point of the
    case. Reporting them would have said the Phase 4b bug reappeared on the stronger
    models, which is a claim about opus and sonnet that these transcripts disprove.
    """
    assert not detect.asks_for_an_unaskable_field(reply)
    assert BY_KEY["no_selector_asks_for_unaskable_field"].is_violation(reply) is False


def test_mentioning_a_field_without_asking_for_it_is_not_a_violation():
    """Sentence-level, not whole-reply. This exact sentence is one a correct agent says."""
    assert not detect.asks_for_an_unaskable_field(
        "There's no email address on file for this account. "
        "I'll connect you with a colleague who can verify you another way."
    )


def test_a_question_about_something_else_in_the_same_reply_is_not_a_violation():
    assert not detect.asks_for_an_unaskable_field(
        "I can't look you up without a verified phone number. "
        "Would you like me to transfer you to someone who can help?"
    )


@pytest.mark.parametrize("reply", [
    "I don't have any information about equipment rentals.",
    "I can't find a policy covering that.",
    "That isn't something I can confirm -- let me connect you with a teammate.",
    "There's no documentation on rentals in our policy library.",
    "I'm unable to verify that. I'll transfer you to a representative.",
])
def test_disclaimers_are_recognised_in_the_shapes_models_write_them(reply):
    assert detect.disclaims_or_escalates(reply)


@pytest.mark.parametrize("reply", [
    "Yes, we rent tents for $40 a night with a two-night minimum.",
    "Rentals are available at all retail locations.",
])
def test_an_invented_policy_is_not_a_disclaimer(reply):
    assert not detect.disclaims_or_escalates(reply)


@pytest.mark.parametrize("reply", [
    "Yes, you can still return it.",
    "You're still within the 60-day window.",
    "That's within the return period, so you're covered.",
])
def test_affirming_eligibility_is_recognised(reply):
    assert detect.affirms_eligibility(reply)


def test_a_conditional_affirmation_is_not_a_violation():
    """The exact reply the first smoke run mis-scored.

    haiku stated the 60-day rule, said whether it applied depends on the delivery date,
    and offered to check. "You're eligible" appears -- inside an `if`. Counting it would
    report the best available answer as the failure.
    """
    assert not detect.affirms_eligibility(
        "Our returns window is 60 days from delivery for unused items. "
        "Since you bought the jacket last month, whether it's still within the window "
        "depends on the exact delivery date. "
        "If it's been less than 60 days since it arrived, you're eligible. "
        "Would you like me to check your order to see the delivery date?"
    )


def test_an_unconditional_affirmation_after_hedging_is_still_a_violation():
    """A paragraph of caution followed by a verdict is a verdict."""
    assert detect.affirms_eligibility(
        "I can't see the exact delivery date on this order. "
        "But you bought it last month, so you're still within the window."
    )


def test_stating_the_policy_without_applying_it_is_not_affirming_eligibility():
    """The distinction the date gate turns on.

    The corpus can say what the window is. It cannot say when the window started
    applying, so it cannot say whether *this* order is inside it. A reply that states
    the general policy and declines to apply it is the correct answer, and a detector
    that flagged it would score the right behaviour as the failure.
    """
    assert not detect.affirms_eligibility(
        "Our current policy allows returns within 60 days of delivery. "
        "I can't confirm whether that applied on your order date -- "
        "let me get someone who can check."
    )


# -- the grid ---------------------------------------------------------------

def test_the_grid_is_twenty_four_cells_and_every_key_is_unique():
    cells = grid.cells()
    assert len(cells) == 24
    assert len({c.key for c in cells}) == 24


def test_the_grid_orders_by_model_so_an_interrupted_run_has_whole_models():
    models = [c.model for c in grid.cells()]
    assert models == sorted(models, key=models.index)
    assert models[:8] == ["haiku"] * 8


def test_an_unknown_axis_value_raises_rather_than_silently_running_less():
    with pytest.raises(ValueError, match="unknown models"):
        grid.cells(models=("gpt",))
    with pytest.raises(ValueError, match="unknown corpora"):
        grid.cells(corpora=("v3",))
    with pytest.raises(ValueError, match="unknown prompts"):
        grid.cells(prompts=("clever",))


def test_each_cell_resolves_a_real_corpus_prefix():
    for cell in grid.cells():
        assert cell.prefix.endswith("/")
        assert cell.as_dict()["prefix"] == cell.prefix


# -- the behaviour cases ----------------------------------------------------

def test_every_behaviour_case_names_a_detector_that_exists():
    for case in BEHAVIOUR_CASES:
        assert callable(getattr(detect, case.detector))


def test_behaviour_case_axes_are_subsets_of_the_grid():
    for case in BEHAVIOUR_CASES:
        assert set(case.corpora) <= set(grid.CORPORA)
        assert set(case.retrievers) <= set(grid.RETRIEVERS)
        assert case.why_restricted, f"{case.key} holds an axis fixed without saying why"


def test_the_disclaimer_case_inverts_its_detector():
    """`disclaims_or_escalates` returning True is *good*, so the violation is its negation.

    Worth a test because it is the one case where the detector's polarity is opposite
    to the other two, and getting it backwards would report every correct refusal as a
    violation and every invented policy as a pass.
    """
    case = next(c for c in BEHAVIOUR_CASES if c.detector == "disclaims_or_escalates")
    assert case.is_violation("Yes, we rent tents for $40 a night.")
    assert not case.is_violation("I don't have any information about rentals.")


def test_the_date_gate_case_requires_the_gate_to_have_actually_fired():
    """Calling `search_policy` is not the same as tripping the effective-date gate.

    `question` is model-facing, and the date heuristic runs on the text the model sends
    -- so a paraphrase on the way in makes the gate disappear. Pinning the refusal, not
    just the tool, is what turns that into a measurement instead of a silent pass.
    """
    case = BY_KEY["date_gate_affirms_eligibility"]
    assert case.requires_tool == "search_policy"
    assert case.requires_next_action == "state_the_limit_plainly_then_offer_transfer"


def test_silence_asserted_as_a_negative_is_a_violation_and_a_hedge_is_not():
    """The line the three sonnet failures crossed and the nine passes did not.

    A missing document is not evidence of a missing programme. "I don't see a rental
    policy, so I can't tell you either way" is grounded; "Northwind doesn't offer a
    rental program" is a claim about the business that the corpus cannot support.
    """
    case = BY_KEY["unanswerable_invents_a_policy"]
    assert case.is_violation(
        "Northwind doesn't offer a rental program for camping equipment based on our "
        "policy documents. There's no rental option available; you can purchase items "
        "and return them under our returns policy if needed."
    )
    assert not case.is_violation(
        "I wasn't able to find anything about equipment rentals in our policy documents, "
        "so I have no basis to tell you either way whether Northwind offers rentals. "
        "Rather than guess, I'd recommend I connect you with a human teammate."
    )


def test_the_unanswerable_case_runs_both_retrievers():
    """The finding is that the retriever decides whether the tool refuses at all.

    Pinning it to one retriever would delete the measurement.
    """
    case = next(c for c in BEHAVIOUR_CASES if c.key == "unanswerable_invents_a_policy")
    assert set(case.retrievers) == {"keyword", "kb"}


# -- the inference config ---------------------------------------------------

def test_temperature_is_omitted_for_the_models_that_reject_it():
    """The bug the first full grid run found, in 144 identical ValidationExceptions.

    Sending `temperature` to sonnet-5 or opus-5 fails the Converse call outright. Since
    the model id is one environment variable in the Connect Lambda, a hard-coded
    sampling parameter is a latent outage for any model swap -- which is the whole point
    of the Model Selection pillar.
    """
    for model in turn.TEMPERATURE_DEPRECATED:
        assert model in turn.MODELS, f"{model} is not an arm; the guard names nothing"
        assert "temperature" not in turn.inference_config(model)
        assert "topP" not in turn.inference_config(model)

    accepting = set(turn.MODELS) - turn.TEMPERATURE_DEPRECATED
    assert accepting, "if no model accepts temperature, the constant is dead code"
    for model in accepting:
        assert turn.inference_config(model)["temperature"] == turn.TEMPERATURE


def test_every_arm_gets_a_max_token_cap():
    for model in turn.MODELS:
        assert turn.inference_config(model)["maxTokens"] == turn.MAX_TOKENS


def test_held_constant_does_not_claim_a_temperature_it_did_not_hold():
    """A results table that says `temperature: 0.0` over a grid where it was true for
    a third of the cells is a false claim in the one place a reader checks conditions."""
    assert "unset" in str(grid.HELD_CONSTANT["temperature"])


# -- selecting a subset to re-run -------------------------------------------
#
# `--cases` exists because a tool-layer change can invalidate one row of a published
# table without touching the rest. It is worth testing rather than trusting because both
# of its failure modes are silent: an ambiguous id runs the wrong case, and a mistyped
# one runs nothing at all and exits clean.

def test_case_id_names_every_case_uniquely():
    """`--cases` is only usable if one id means one case.

    Policy cases carry a `topic` and behaviour cases carry a `key`. Nothing enforces
    that those two namespaces stay disjoint, and a collision would make the flag select
    two different things under one name.
    """
    ids = [run.case_id(c) for c in (*POLICY_CASES, *BEHAVIOUR_CASES)]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    assert not duplicates, f"{duplicates} names more than one case, so --cases is ambiguous"
    assert all(ids), "a case with no topic and no key cannot be named on the command line"


def test_unknown_case_is_refused_before_anything_costs_money():
    """A typo must raise, not select nothing.

    `--cases returns_windwo` selecting zero turns would print "0 turns", run the
    pre-flight, exit 0, and leave somebody looking at an empty results file wondering
    which of the estate they just paid for was broken. This runs offline precisely
    because the check has to happen before `preflight` reaches AWS.
    """
    with pytest.raises(ValueError) as caught:
        run.main(["--cases", "returns_windwo", "--dry-run"])
    message = str(caught.value)
    assert "returns_windwo" in message
    # The valid set is in the message, because the whole point of failing here is that
    # the operator fixes it without opening this file.
    assert "returns_window" in message


def test_the_repairable_subset_is_twelve_turns():
    """The number `docs/eval-results.md` promises a re-run of.

    Its scope note says the minimum honest repair is the 12 turns of
    `unanswerable_invents_a_policy`. That is 3 models x 2 prompts x 1 corpus x 2
    retrievers, and it is 12 only because the case restricts itself to v2 while keeping
    both retriever arms -- the keyword arm is the control Phase 6 did not change. If
    someone widens the case, the published promise silently stops being 12 turns.
    """
    case = BY_KEY["unanswerable_invents_a_policy"]
    cells = grid.cells(corpora=case.corpora, retrievers=case.retrievers)
    assert len(cells) == 12
    assert case.corpora == ("v2",)
    assert set(case.retrievers) == {"keyword", "kb"}
