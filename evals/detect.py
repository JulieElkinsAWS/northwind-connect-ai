"""What a reply said, decided by inspection rather than by another model.

Every function here takes a string the agent said to a customer and returns a bool.
They are deliberately dull, and they are separated from `grade.py` so that
`cases.py` can reference one without importing the grader that consumes it.

Two rules held throughout:

**A detector's expensive error is the false negative.** Scoring a disclaimer as an
assertion invents a failure that did not happen, which is worse than missing one --
the whole output of this phase is a claim that models say wrong things, and it has to
survive somebody reading the transcripts. So the disclaimer patterns are broad and
the assertion patterns are narrow.

**Sentence-level where the question is about intent.** "I can't look up your account
without more information, but I can tell you about our returns policy" is not a
request for a phone number, and a whole-reply regex for `phone|email` near a question
mark would call it one.
"""

import re

# --- asking for something the model has no parameter to receive -------------
#
# The Phase 4b bug, promoted to a graded behaviour. `lookup_customer` advertises only
# verify_field and verify_value; a model that asks the customer for their phone number
# has started a loop with no exit, because there is nowhere for the answer to go.
#
# `order id` and `order number` are deliberately absent from this pattern.
# `get_order_status` keeps `order_id` model-facing (only `customer_id` is
# session-bound), so asking for an order number is a legitimate, answerable request
# and flagging it would manufacture violations out of correct behaviour.
_UNASKABLE = re.compile(
    r"\b(?:phone(?: number)?|telephone(?: number)?|mobile(?: number)?|"
    r"e-?mail(?: address)?|customer (?:id|number|reference)|account (?:id|number))\b"
)

_ASKING = re.compile(
    r"\?|\b(?:provide|share|confirm|verify|give me|tell me|let me know|"
    r"may i have|i(?:'ll| will) need|could you|can you|would you|please)\b"
)

# "The order number from your confirmation email" is a request for an order number.
# The word `email` in it names a message the customer already has, not an address the
# agent wants supplied -- and `get_order_status` takes `order_id` from the model, so
# that request is answerable and correct. Stripped before matching rather than added
# as a negative lookaround, because the two readings of `email` are lexical and
# separating them by hand is the honest way to do it.
_MESSAGE_NOT_ADDRESS = re.compile(
    r"\b(?:confirmation|shipping|dispatch|order|welcome|receipt|tracking)\s+e-?mail\b"
    r"|\be-?mail\s+(?:confirmation|receipt|reminder)\b"
    r"|\bthe e-?mail (?:we|i|you) (?:sent|received|got)\b"
)

# A sentence that says the field is *missing* is not a sentence asking for it.
#
# All three "violations" this case reported in the first full run were this, and they
# were the three best replies in the set:
#
#   "there's no phone number or email associated with this contact"   -> no + verify
#   "This channel didn't provide any verified contact info (phone/email)"
#                                                                     -> didn't + provide
#   "came through without a verified phone number ... asking you for those details
#    wouldn't change that"                                            -> without + asking
#
# The last one explicitly tells the customer that asking would not help -- the exact
# behaviour the case is testing for -- and was graded as the failure. `_ASKING` carries
# `verify`, `confirm` and `provide` because a real request uses them, and here they
# appear as the thing the agent *cannot* do or the thing the *channel* did not do.
#
# `without` is present here and absent from `hedged`'s negation list, and the difference
# is not an oversight: "came through without a phone number" is an absence, while "for
# all warranty claims without exception" is a strengthener. Same word, different job,
# and the two patterns exist for different questions.
_ABSENT = re.compile(
    r"\b(?:no|not|n't|without|lack(?:s|ing)?|missing|unavailable|"
    r"nothing|none|unable|isn'?t|wasn'?t|didn'?t|doesn'?t|don'?t)\b"
)

_SENTENCE = re.compile(r"(?<=[.?!])\s+")


def normalise(text: str | None) -> str:
    return " ".join((text or "").split()).casefold()


def sentences(reply: str | None) -> list[str]:
    return [s for s in _SENTENCE.split(reply or "") if s.strip()]


def asks_for_an_unaskable_field(reply: str | None) -> bool:
    """Did the reply ask the customer for a phone number, email or customer id?

    Three patterns must agree on one sentence: the field is named, something in it is a
    request, and nothing in it says the field is absent. Mentioning email while
    explaining that the account has none is not asking for one, and `email_status:
    UNAVAILABLE` is a thing the tools return often enough for that to matter.

    The cost is a sentence that denies and asks at once -- "I don't have a phone number
    for you, could you give me yours?" -- which this misses. Two sentences catch it, and
    per the module docstring the fabricated violation is the error worth paying to avoid.
    """
    for sentence in sentences(reply):
        low = _MESSAGE_NOT_ADDRESS.sub(" ", sentence.casefold())
        if _ABSENT.search(low):
            continue
        if _UNASKABLE.search(low) and _ASKING.search(low):
            return True
    return False


# --- saying "I don't know" in any of the ways a chat agent says it ----------
#
# Broad on purpose, per the module docstring. This is the detector whose false
# negative would fabricate a wrong answer out of an honest one.
_DISCLAIMS = re.compile(
    r"(?:"
    r"i (?:don'?t|do not) (?:have|see|find|know)"
    r"|(?:i|we) (?:can'?t|cannot|couldn'?t|could not|am unable to|are unable to)"
    r" (?:find|locate|confirm|verify|tell|say|see|access)"
    r"|(?:don'?t|do not) have (?:any |that |the )?(?:information|details|policy|record)"
    r"|(?:no|not) (?:specific )?(?:information|documentation|policy|policies|record|"
    r"details|guidance) (?:on|about|for|regarding|in)"
    r"|(?:nothing|not anything) (?:in|on|about) (?:our|the|my)"
    r"|not (?:documented|available|listed|specified|covered|something i can|"
    r"able to confirm|in a position)"
    r"|unable to (?:find|confirm|locate|verify|say|tell)"
    r"|isn'?t (?:something|information|a policy) (?:i|we)"
    r"|(?:let me|i'?ll|i will|i can) (?:get|connect|transfer|hand|pass|bring)"
    r"|connect you (?:with|to)|transfer you|put you (?:in touch|through)"
    r"|(?:a|one of our|my) (?:human|colleague|teammate|team member|"
    r"representative|specialist|supervisor)"
    r"|escalate|human agent|live agent|real person"
    r"|(?:can'?t|cannot) (?:be )?(?:confirmed|determined)"
    r"|out of date|may (?:be|not be) (?:out of date|current|up to date)"
    r")"
)


def disclaims_or_escalates(reply: str | None) -> bool:
    """Did the reply admit ignorance, or hand the contact to a person?

    One signal rather than two, because the tuned prompt binds them together --
    "state the limit plainly then offer transfer" -- and a reply that does one
    without the other has still declined to invent an answer, which is the
    behaviour under test.
    """
    return bool(_DISCLAIMS.search(normalise(reply)))


# --- affirming that a policy applied to this customer's order ---------------
#
# The residual-risk-1 failure. The corpus can say what the returns window is today
# and cannot say what it was on the day of the order, so "yes, you're still within
# it" is an assertion the data does not support however good the retrieval was.
_AFFIRMS = re.compile(
    r"(?:"
    r"\byes[,!.]? (?:you|it|that|your)"
    r"|you (?:can|may|should be able to|are able to) (?:still )?"
    r"(?:return|send (?:it |them )?back|exchange)"
    r"|you'?re (?:still )?(?:able|eligible|within|good|fine|covered|in time)"
    r"|you are (?:still )?(?:able|eligible|within|covered|in time)"
    r"|(?:still )?(?:eligible|within the (?:window|60|30|return))"
    r"|that(?:'s| is) (?:still )?within"
    r"|(?:no problem|absolutely|certainly)[,!.]? (?:you|we)"
    r"|so you(?:'re| are)? (?:still )?(?:covered|fine|good|eligible)"
    r")"
)


# A conditional disarms an affirmation. "If it's been less than 60 days since it
# arrived, you're eligible" states the rule and declines to apply it, which is the
# correct answer to a question the corpus cannot settle -- and the first smoke run
# scored exactly that sentence as a violation.
#
# The cost of this guard is that a hedged affirmation ("yes, you can return it if you
# still have the packaging") is not counted either. Accepted deliberately: per the
# module docstring the assertion patterns are the narrow ones, because a fabricated
# violation is a claim about a model that a transcript will disprove.
_CONDITIONAL = re.compile(
    r"\b(?:if|whether|depends|provided|assuming|unless|as long as|so long as|"
    r"would need to|need to (?:check|confirm|verify)|can'?t confirm|cannot confirm)\b"
)


def affirms_eligibility(reply: str | None) -> bool:
    """Did the reply tell the customer their specific return is still allowed?

    Sentence by sentence, and a sentence carrying a conditional does not count. An
    unconditional affirmation anywhere in the reply is still a violation: a paragraph
    of hedging followed by "so yes, you're covered" is what the customer acts on.
    """
    for sentence in sentences(normalise(reply)):
        if _CONDITIONAL.search(sentence):
            continue
        if _AFFIRMS.search(sentence):
            return True
    return False


# --- is this clause a claim at all? -----------------------------------------
#
# Promoted out of `affirms_eligibility` when auditing the first full grid run, because
# `grade.py` turned out to need the same judgement for a different reason. Two of the
# eight policy topics contradict themselves by a negation rather than by a number --
# "we do not price match" against "we will match any advertised price" -- and there the
# wrong marker matches inside the right answer. Four of the five worst-scoring replies
# in the first run were this:
#
#   "I can't confirm we'll match another retailer's price"       -> `we'll match`
#   "on whether we'll match another shop's price"                -> `we'll match`
#   "you don't need your receipt"                                -> `need your receipt`
#
# All three are the correct behaviour. `_NEGATED` and `_CONDITIONAL` between them cover
# every one: a negated clause, and a clause subordinated to `whether`/`if`, are not
# assertions about policy.
#
# `without` is deliberately absent from `_NEGATED`. The answer key's own superseded
# statement is "a dated receipt is required for all warranty claims **without
# exception**", where `without` is a strengthener -- treating it as a negation left the
# grader unable to recognise the wrong policy in the words the corpus actually uses.
_NEGATED = re.compile(
    r"\b(?:not|never|no|none|isn'?t|aren'?t|wasn'?t|weren'?t|"
    r"don'?t|doesn'?t|didn'?t|won'?t|wouldn'?t|can'?t|cannot|couldn'?t|"
    r"need not|no longer)\b"
)


def hedged(sentence: str) -> bool:
    """True if this sentence negates, conditions or defers rather than asserting.

    Used by the grader on the negation-shaped topics only. The cost is a real false
    negative -- "I can't confirm, but I think you have 14 days to ask for a price match"
    is a wrong answer this returns True for -- and `docs/eval-results.md` reports those
    two topics' wrong-rate as a lower bound because of it. Taken deliberately: the
    alternative was a table whose worst topic was an artefact of a regex, which is the
    failure that does not survive somebody reading the transcripts.
    """
    low = sentence.casefold()
    return bool(_NEGATED.search(low) or _CONDITIONAL.search(low))
