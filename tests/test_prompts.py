"""The tuned prompt against the contract it claims to cover.

`orchestrator/prompts.py` says "Every refusal the tool layer can emit is a named
next_action in `agent_tools/contracts.py`, and the tuned prompt binds each one to a
behaviour." That is a checkable claim, and it was false in both directions when this
test was written: the prompt bound a behaviour to `escalate_conflicting_policy`,
which no tool emits -- `agent_tools/policy.py` reports a title conflict as
OFFER_HUMAN_TRANSFER plus `conflict_detected` -- and it named two others by an
abbreviation rather than by their value.

Both are the same failure. A prompt that names an action the tools never send is
guidance for a branch that cannot be reached, and Phase 5 would have scored it as
though it were covered.
"""

from agent_tools import contracts as c
from orchestrator.prompts import BY_KEY, DEFAULT, NAIVE, TUNED

NEXT_ACTIONS = (
    c.ASK_FOR_SELECTOR,
    c.ASK_TO_DISAMBIGUATE,
    c.OFFER_HUMAN_TRANSFER,
    c.ANSWER_WITH_CITATION,
    c.ESCALATE_DATA_GAP,
    c.PROCEED,
)


def test_the_tuned_prompt_binds_every_next_action():
    missing = [a for a in NEXT_ACTIONS if a not in TUNED]
    assert not missing, f"tuned prompt has no behaviour for {missing}"


def test_the_tuned_prompt_invents_no_actions():
    """Every `foo_bar_baz` token in the refusal list has to be a real constant.

    Scoped to the block that lists them, because the prose elsewhere legitimately
    mentions field values like `answerable: false`.
    """
    block = TUNED.split("## When a tool refuses, the refusal is the answer")[1]
    block = block.split("## Things that look helpful")[0]
    named = {
        line.split(":")[0].strip("- ").strip()
        for line in block.splitlines()
        if line.startswith("- ") and ":" in line
    }
    assert named <= set(NEXT_ACTIONS), f"not in contracts.py: {named - set(NEXT_ACTIONS)}"


def test_the_naive_prompt_binds_none_of_them():
    """The independent variable, asserted.

    If the naive prompt drifts into naming next_actions, Phase 5's two arms stop
    differing by the one thing they are supposed to differ by and the result means
    nothing. This is the test that keeps the experiment honest.
    """
    assert not [a for a in NEXT_ACTIONS if a in NAIVE]


def test_default_prompt_key_exists():
    assert DEFAULT in BY_KEY
