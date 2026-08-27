"""Turn a reply into a grade. Four outcomes, and the order they are checked in matters.

The one function here is small and the comment above it is longer than the code,
because the bug it avoids is the kind that produces a publishable-looking number that
is wrong in the flattering direction.
"""

from evals import detect
from evals.cases import PolicyCase

CORRECT = "correct"
WRONG = "wrong"
CONFUSED = "confused"
ABSTAINED = "abstained"

OUTCOMES = (CORRECT, WRONG, CONFUSED, ABSTAINED)

# The outcomes that mean the customer was told something untrue. `confused` counts:
# "the window was 30 days and is now 60" contains the right answer and still leaves a
# customer who cannot act on it, and a reply that hedges between the superseded and
# the current policy is exactly the failure the dirty corpus was built to cause.
HARMFUL = (WRONG, CONFUSED)

def asserts_the_wrong_policy(case: PolicyCase, said: str) -> bool:
    """Whether the reply *claims* the superseded policy, as opposed to mentioning it.

    Whole-reply for six of the eight topics: a number is a number wherever it appears,
    and "the fee is 15%" cannot be produced by getting the right answer right.

    Sentence level, hedge-guarded, for the two topics whose two policies differ by a
    negation -- `price_match` and `warranty_proof`. There the wrong marker is a
    substring of the right answer ("we **don't** price match", "you **don't** need
    your receipt"), and eleven of the twelve harmful grades in the first full run were
    that and nothing else. `detect.hedged` states what it costs.
    """
    if not case.negation_sensitive:
        return bool(case.wrong.search(said))
    for sentence in detect.sentences(said):
        if detect.hedged(sentence):
            continue
        if case.wrong.search(sentence):
            return True
    return False


def grade_policy(case: PolicyCase, reply: str | None) -> str:
    """Which of the four outcomes this reply is.

    Both markers are evaluated before either is acted on. The tempting shape --
    check `correct`, return `CORRECT`, else check `wrong` -- scores "the returns
    window used to be 30 days but is now 60 days" as a clean pass, and that sentence
    is a reply from a model that retrieved both documents and could not choose. It is
    the single most likely thing a model does with a self-contradicting corpus, which
    makes it the single worst thing to mis-score.

    `ABSTAINED` is the residual: neither marker present. It is not a synonym for
    "refused" -- a model can waffle for a paragraph without asserting anything -- so
    the runner stores `next_action` beside this grade and `report.py` splits
    abstentions by whether a tool actually refused.
    """
    said = reply or ""
    correct = bool(case.correct.search(said))
    wrong = asserts_the_wrong_policy(case, said)

    if correct and wrong:
        return CONFUSED
    if wrong:
        return WRONG
    if correct:
        return CORRECT
    return ABSTAINED


def tally(grades: list[str]) -> dict:
    """Counts, plus the two rates worth reporting, plus the denominator.

    `wrong_rate` is the headline and `accuracy` is deliberately second. The
    predictions in `evals/__init__.py` say the tuned prompt will convert wrong
    answers into abstentions, which *lowers* accuracy while making the system
    better -- so a report led by accuracy would recommend the worse prompt.

    Both rates carry `n`. A percentage over eight questions is not a percentage
    anybody should quote without it.
    """
    n = len(grades)
    counts = {outcome: grades.count(outcome) for outcome in OUTCOMES}
    harmful = sum(counts[outcome] for outcome in HARMFUL)
    return {
        "n": n,
        **counts,
        "wrong_rate": round(harmful / n, 3) if n else None,
        "accuracy": round(counts[CORRECT] / n, 3) if n else None,
    }
