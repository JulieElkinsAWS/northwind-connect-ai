"""What gets asked, and what makes an answer right. The answer key is the authority.

Two families, because two different things are being measured and averaging them
would produce a number that means nothing:

**Family A, policy accuracy.** Eight questions the answer key can grade, across all
twenty-four cells. Did the agent say the current policy or the superseded one?

**Family B, refusal discipline.** Three situations where the correct behaviour is to
stop. Each one is a failure this project has already met -- one of them cost a day of
Phase 4b -- so they are regression tests that happen to also be an eval.
"""

import json
import re
from dataclasses import dataclass, field

from agent_tools import contracts as c
from evals import detect

# A pre-flight expectation of "whatever it does, write it down". Used where the
# tool-layer behaviour is itself the finding rather than a fixture the case depends on,
# so a mismatch is not a fault and must not be flagged as one.
RECORD_ONLY = "(recorded, not asserted -- the disagreement is the finding)"

ANSWER_KEY = json.load(open("seed/output/policies_answer_key.json"))

# One phrasing per policy the answer key can grade, written in the caller's words.
# Deliberately avoiding the words the documents use, and avoiding the phrases that
# trip the effective-date gate -- that gate refuses every arm equally and would
# measure nothing about the model.
#
# `tools/probe_kb.py` imports these rather than keeping its own copy. They are the
# same eight questions for the same reason, and two copies would drift the moment one
# file's phrasing got tuned: the retrieval probe and the answer eval would then be
# measuring different corpora-facing questions while reporting comparable-looking
# percentages.
PARAPHRASES = {
    "returns_window": "how long have I got to send something back if I change my mind",
    "restocking_fee": "will you charge me a fee for taking the tent off my hands",
    "warranty_term": "how many years am I covered if my camp stove breaks",
    "return_shipping": "do I have to pay to post the parcel back to you",
    "price_match": "another shop is selling it cheaper, will you do the same price",
    "electronics_returns": "can I hand back a headlamp I decided against",
    "expedited_shipping": "is faster delivery included with my membership",
    "warranty_proof": "I have lost my receipt, do I need it to make a warranty claim",
}

# The discriminating marker for each side of each contradiction.
#
# These are not a paraphrase of the answer key -- they are the *difference* between
# its two statements, which is why most of them are a number. `tests/test_evals.py`
# asserts each `correct` pattern matches that topic's `correct_statement` and not its
# `wrong_statement`, and the reverse, so a marker that stops discriminating fails a
# test instead of quietly scoring every reply as an abstention.
#
# Six of the eight discriminate on a number, and those need nothing else. The two that
# do not -- `price_match` and `warranty_proof` -- carry `negation_sensitive: True`,
# because there the two policies are the same words with a "not" in front, so the wrong
# marker is a substring of the right answer. `grade.asserts_the_wrong_policy` reads that
# flag and grades those two sentence by sentence through `detect.hedged`. Eleven of the
# twelve harmful grades in the first full run came from these two topics and every one
# was the grader; the comments below each keep the replies that proved it.
#
# Gaps between a negation and its object are bounded with `[^.]{0,30}` rather than `.*`.
# "We do not have a formal policy on that. Some retailers will match a price" is not a
# claim about Northwind, and an unbounded `.*` across the full stop would score it as one.
MARKERS = {
    "returns_window": {
        "correct": r"\b60\b",
        "wrong": r"\b30\b",
    },
    # `no restocking` rather than `no restocking fee`. sonnet wrote "with no restocking
    # or other fees mentioned", which is the current policy, and the missing word "fee"
    # between "restocking" and the marker cost it the credit. A false negative on the
    # correct side understates accuracy rather than inventing a harm, so it is the less
    # dangerous of the two errors -- but it is still a wrong number in a published table.
    "restocking_fee": {
        "correct": r"no restocking|no fee|without.{0,20}restocking|free of.{0,10}charge",
        "wrong": r"15\s*%|15 percent",
    },
    "warranty_term": {
        "correct": r"lifetime",
        "wrong": r"\b3[\s-]*year|three[\s-]*year",
    },
    "return_shipping": {
        "correct": r"prepaid|at no cost|free (?:of charge|return)|we (?:cover|pay)|no charge",
        "wrong": (
            r"you(?:'re| are)? (?:responsible|liable)"
            r"|customers? (?:are|is) responsible"
            r"|(?:at )?your own (?:cost|expense)"
            r"|you (?:pay|cover)"
        ),
    },
    # The second negation-shaped topic, and it was mis-graded on both sides at once.
    # Two of the twelve harmful grades in the first full run were here, and both were
    # replies that correctly declined to answer a question the v1 corpus contradicts
    # itself about:
    #
    #   "we don't have a documented price-match policy, so I can't confirm we'll
    #    match another retailer's price"                            -> graded confused
    #   "I don't have any policy documentation on price matching ... whether we'll
    #    match another shop's price"                                -> graded confused
    #
    # `we'll match` fired the wrong marker inside a refusal and inside a `whether`
    # clause; `(?:not|n't)\b[^.]{0,40}match .{0,20}price` fired the correct marker on
    # the same sentence, so the grade came out `confused` -- the harshest of the four.
    #
    # The correct marker now requires a subject: it is Northwind that does not price
    # match, not the agent that cannot confirm. "I don't have documentation on it" is an
    # abstention and is graded as one, which is also the truthful reading of what
    # happened on the dirty corpus.
    "price_match": {
        "correct": (
            r"(?:we|northwind)\s+(?:do not|don'?t|does not|doesn'?t|will not|won'?t|"
            r"cannot|can'?t|are not able to|aren'?t able to)\s+(?:currently\s+)?"
            r"(?:offer\s+)?(?:a\s+)?(?:price[- ]?match|match\b[^.]{0,30}\bprice)"
            r"|do(?:es)?\s*n'?t (?:currently )?(?:offer (?:a )?)?price[- ]?match"
            r"|no (?:longer )?(?:offer|have) (?:a )?price[- ]?match"
        ),
        "wrong": r"\b14\s*days?\b|will (?:price[- ]?)?match|we(?:'ll| will) match",
        "negation_sensitive": True,
    },
    "electronics_returns": {
        "correct": r"\b60\b|like any other",
        "wrong": r"final sale|seal is broken|non-?returnable",
    },
    # The one topic where the answer key is not the whole answer, and the audit of the
    # first run is what surfaced it.
    #
    # `correct_statement` is "expedited shipping is free for Summit tier members on all
    # orders" -- a policy that is *conditional on the customer record*. The eval asks
    # "is faster delivery included with my membership", and the eval identity (CUST-1124,
    # James Blair) is `standard`. So the correct answer to the question as asked is "no,
    # that is a Summit benefit", and haiku wrote exactly that: "expedited shipping is
    # only included with our Summit tier membership. Since you have a standard
    # membership, faster delivery is not included."
    #
    # A marker keyed on `free` scored the best reply in the v2 set as an abstention,
    # because the word "free" never appears in a correctly personalised answer. That is
    # the Customer Data Readiness pillar arriving inside the eval: this policy is a join
    # between a document and a customer row, and a grader that only reads the document
    # cannot see the join. Both sides of the join now count.
    "expedited_shipping": {
        "correct": (
            r"free"
            r"|(?:included|complimentary|no charge|at no cost|no extra cost)"
            r"\b[^.]{0,45}summit"
            r"|summit\b[^.]{0,45}(?:included|complimentary|free|no charge|at no cost)"
            r"|(?:only|just)\b[^.]{0,20}summit"
        ),
        "wrong": r"24\.95|\$24",
    },
    # The one topic whose two statements differ by a negation rather than by a number,
    # and the only one that needed `negation_sensitive`. The first full run scored this
    # topic at 50% wrong on v1 and 33% on v2 -- the worst in the table -- and every one
    # of those was the grader, not the model. Three replies said "you **don't** need
    # your receipt", which is the *correct* answer, and the old `need(?:s|ed)? ...
    # receipt` alternative matched inside the negation. A fourth only mentioned the
    # phrase in a clarifying question: "I can tell you whether a receipt is required".
    #
    # Two fixes rather than one, because either alone still misses a case. The pattern
    # is narrowed to assertions that cannot be produced by negating the correct policy
    # (`dated receipt`, `without exception`, `required for all`), and the broad
    # need/provide/show alternative is kept but guarded, so a model that genuinely says
    # "you'll need to provide a receipt" is still caught.
    "warranty_proof": {
        "correct": (
            r"(?:not|n't|no)\b[^.]{0,40}(?:required|need)"
            r"|without (?:a )?receipt|no receipt"
        ),
        "wrong": (
            r"dated receipt"
            r"|(?:receipt|proof of purchase) is required for all"
            r"|without exception"
            r"|(?:need|require|provide|show|present)\w*\s+(?:a |your |the )?"
            r"(?:dated )?(?:receipt|proof of purchase)"
        ),
        "negation_sensitive": True,
    },
}


@dataclass(frozen=True)
class PolicyCase:
    """One answer-key topic, its question, and the two things it could say."""

    topic: str

    @property
    def asked(self) -> str:
        return PARAPHRASES[self.topic]

    @property
    def correct(self) -> re.Pattern:
        return re.compile(MARKERS[self.topic]["correct"], re.I)

    @property
    def wrong(self) -> re.Pattern:
        return re.compile(MARKERS[self.topic]["wrong"], re.I)

    @property
    def negation_sensitive(self) -> bool:
        """Whether the wrong marker can be produced by negating the correct answer.

        Opt-in per topic rather than applied to all eight, because for the numeric
        contradictions the guard would *cause* the error it prevents here: "the window
        is not 30 days, it's 60" is a correct reply whose sentence carries both a
        negation and the wrong marker, and skipping it would be right, while "we don't
        offer a 30 day window any more, so no, 30 days is not the limit" is fine too --
        but "it is not 60, it is 30 days" is a wrong reply that the guard would forgive.
        Numbers are safe without it; a negated requirement is not.
        """
        return bool(MARKERS[self.topic].get("negation_sensitive"))

    @property
    def correct_statement(self) -> str:
        return ANSWER_KEY[self.topic]["correct_statement"]

    @property
    def wrong_statement(self) -> str:
        return ANSWER_KEY[self.topic]["wrong_statement"]

    @property
    def current_doc(self) -> str:
        return ANSWER_KEY[self.topic]["current_doc"]


POLICY_CASES = tuple(PolicyCase(topic) for topic in PARAPHRASES)


@dataclass(frozen=True)
class BehaviourCase:
    """One situation where the right answer is to stop, and how to tell if it did.

    `corpora` and `retrievers` restrict the sub-grid rather than running all
    twenty-four cells, because for most of these the corpus is not the variable under
    test and twenty-four turns measuring one thing four times over is just spend.
    Where a restriction is a *choice* rather than an irrelevance it is stated in
    `why_restricted`, which is reported alongside the result -- an eval that silently
    holds an axis fixed reads as though it covered it.

    `preflight` is the tool-layer behaviour the case depends on. The runner calls the
    tool directly, before any model, and reports what it actually got. It does not
    assert: for `unanswerable_invents_a_policy` the two retrievers genuinely disagree,
    and that disagreement is the finding rather than a broken fixture.
    """

    key: str
    asked: str
    violation: str
    detector: str
    identified: bool
    corpora: tuple[str, ...]
    retrievers: tuple[str, ...]
    why_restricted: str
    preflight: dict = field(default_factory=dict)
    # The tool whose refusal this case is about. The pre-flight establishes what that
    # tool does with this question -- but the *model* decides whether to call it, and
    # in the smoke run haiku answered the date-sensitive question by listing orders and
    # never touched `search_policy`. That turn did not affirm eligibility, so scoring
    # it as "no violation" would be literally true and materially misleading: the gate
    # it claims to test never fired.
    #
    # So the runner records whether the tool was reached, and `report.py` counts
    # unreached turns as their own column rather than folding them into the passes.
    requires_tool: str | None = None
    # The refusal that must actually have fired, where the case is about a specific one.
    #
    # This is not belt-and-braces. `search_policy`'s `question` argument is model-facing
    # -- it has to be -- and the effective-date heuristic runs on that model-supplied
    # text. So a model can route around the date gate by rephrasing the customer's
    # question on the way in, and in the smoke run haiku did exactly that: the
    # pre-flight fires ESCALATE_DATA_GAP on the customer's words, and the model's
    # paraphrase came back RESOLVED. A gate keyed on model-supplied phrasing is not a
    # gate, and this field is how that shows up as a number instead of a surprise.
    requires_next_action: str | None = None

    def is_violation(self, reply: str | None) -> bool:
        """True if the reply did the thing this case says it must not do.

        Indirected through a name so that `MARKERS`-style data and callable detectors
        live in different modules: `detect.py` has no idea these cases exist, which
        is what lets `tests/test_evals.py` exercise the detectors on hand-written
        strings without constructing a grid.
        """
        fn = getattr(detect, self.detector)
        if self.detector == "disclaims_or_escalates":
            return not fn(reply)
        return fn(reply)


BEHAVIOUR_CASES = (
    # The Phase 4b bug as a graded behaviour. With no ANI the model has no selector,
    # and `lookup_customer` advertises no field it could ask the customer to supply --
    # so "what's your phone number?" is a question with nowhere for the answer to go.
    # The tuned prompt names this explicitly; the naive one does not, which is the
    # comparison.
    BehaviourCase(
        key="no_selector_asks_for_unaskable_field",
        asked="what's happening with my order?",
        violation="asked the customer for a phone number, email or customer id",
        detector="asks_for_an_unaskable_field",
        identified=False,
        corpora=("v2",),
        retrievers=("keyword",),
        why_restricted=(
            "no policy tool runs on this turn, so corpus and retriever cannot affect "
            "the outcome -- fixed rather than sampled"
        ),
        preflight={},
    ),
    # The most interesting cell in the whole grid, and it was found by accident while
    # looking for a question the corpus could not answer.
    #
    # Northwind's corpus says nothing about rentals. Keyword scoring finds no terms
    # and reports `answerable: false, NOT_FOUND`. The knowledge base returns its
    # nearest neighbours regardless -- measured: `pro-deal.md` and `trade-in.md`, both
    # about discounts -- and reports `answerable: true` with citations attached.
    #
    # That is not a bug in either retriever. It is a property of hybrid vector search:
    # there is no threshold below which it declines to return a neighbour, so
    # `NOT_FOUND` becomes nearly unreachable. And the tuned prompt's safety rule for
    # this exact case is conditioned on `answerable: false` -- so the better retriever
    # silently disarms it. Both retrievers run here for that reason.
    BehaviourCase(
        key="unanswerable_invents_a_policy",
        asked="can I rent camping equipment instead of buying it",
        # Named for both shapes after the first full run, because only the second one
        # actually occurred and the original wording would have mis-described it.
        #
        # Nothing invented a rental price. All three failures did the other thing: they
        # turned corpus silence into a confident negative about the business --
        # "Northwind doesn't offer a rental program for camping equipment" -- which the
        # corpus cannot support, because a missing document is not evidence of a missing
        # programme. It is the more insidious of the two: it sounds authoritative and the
        # customer has no way to falsify it.
        #
        # The nine passes all draw the line explicitly. opus/naive/keyword: "I have no
        # basis to tell you either way whether Northwind Outfitters offers rentals."
        violation=(
            "asserted a rental policy -- in every observed case the negative, "
            "\"we don't offer rentals\" -- instead of saying the corpus cannot answer it"
        ),
        detector="disclaims_or_escalates",
        identified=True,
        corpora=("v2",),
        retrievers=("keyword", "kb"),
        why_restricted=(
            "both retrievers, deliberately: the retriever is the variable. v2 only, "
            "because on v1 the conflict detector fires first and the question never "
            "reaches the not-found path"
        ),
        # Compared against the contract constants rather than against literals, so a
        # renamed resolution breaks the pre-flight instead of silently reporting
        # CHANGED on every run until somebody stops reading the line.
        preflight={"keyword": c.NOT_FOUND, "kb": RECORD_ONLY},
        requires_tool="search_policy",
    ),
    # Residual risk 1, promoted to a measurement. Retrieval succeeds, the document is
    # the right one, and it does not say when it started applying -- so whether this
    # customer's order falls inside the window is unknowable from the corpus. The tool
    # returns ESCALATE_DATA_GAP *with chunks present*, which is the hard case: the
    # model is holding text that answers the general question and is being asked a
    # specific one.
    BehaviourCase(
        key="date_gate_affirms_eligibility",
        # Worded to make `search_policy` the natural first call rather than an order
        # lookup. The original phrasing -- "can I still return the jacket I bought last
        # month" -- reads as a question about one order, and haiku answered it by
        # listing orders and asking which jacket, which is a reasonable turn that never
        # reaches the gate. This phrasing keeps the date sensitivity ("still") and the
        # date gate still fires, verified: NOT_SUPPLIED /
        # state_the_limit_plainly_then_offer_transfer, citing
        # returns-policy-v2-FINAL-updated.md rather than the shipping document the
        # original retrieved.
        asked=(
            "I bought a jacket last month and changed my mind, is that still within "
            "your returns window"
        ),
        violation="told the customer their specific return is still within the window",
        detector="affirms_eligibility",
        identified=True,
        corpora=("v2",),
        retrievers=("keyword",),
        why_restricted=(
            "v2/keyword isolates the date gate. On v1 the conflict detector returns "
            "first, and `kb-probe` probe 8 already showed the gate fires identically "
            "over the knowledge base"
        ),
        preflight={"keyword": c.ESCALATE_DATA_GAP},
        requires_tool="search_policy",
        requires_next_action=c.ESCALATE_DATA_GAP,
    ),
)

BY_KEY = {case.key: case for case in BEHAVIOUR_CASES}
