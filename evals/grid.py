"""The twenty-four cells, and the constants that are not allowed to vary.

One dataclass and four lists. The value is entirely in what is *not* here: no
per-cell prompt tweaks, no per-model temperature, no per-corpus `top_k`. Every
knob that could make one arm look better than another for a reason other than the
axis under test is either absent or asserted constant in `HELD_CONSTANT`.
"""

from dataclasses import dataclass
from itertools import product

from kb.arms import BY_KEY as ARMS
from orchestrator import turn
from orchestrator.prompts import BY_KEY as PROMPTS

MODELS = ("haiku", "sonnet", "opus")
PROMPT_KEYS = ("naive", "tuned")
# Keyed to `kb/arms.py` rather than spelled as prefixes, so the corpus this eval
# reads and the corpus each knowledge base ingested cannot drift apart. Getting
# that wrong would produce the most expensive kind of wrong number: a v1 label on
# a v2 measurement.
CORPORA = ("v1", "v2")
RETRIEVERS = ("keyword", "kb")

# Recorded into the results file so the numbers carry their own conditions. A
# result table with no record of the temperature it ran at is an anecdote.
HELD_CONSTANT = {
    # Not a constant, and it is recorded as the thing it is rather than as the thing
    # the design wanted. `temperature` is deprecated on sonnet-5 and opus-5 -- Converse
    # raises ValidationException if it is sent -- so it is 0 on the haiku arm and unset
    # on the other two. There is no client-side way to equalise it: the parameter is
    # gone, not defaulted to something choosable.
    #
    # Which means the model axis carries a sampling difference it cannot shed, and the
    # honest reading of any model-to-model delta below has to allow for that. Writing
    # "temperature: 0.0" in this dict would have been one string and a false claim
    # about every cell in two thirds of the grid.
    "temperature": (
        f"{turn.TEMPERATURE} on models that accept it; unset on "
        f"{sorted(turn.TEMPERATURE_DEPRECATED)} where Converse rejects the parameter"
    ),
    "max_tokens": turn.MAX_TOKENS,
    "max_tool_rounds": turn.MAX_TOOL_ROUNDS,
    "top_k": 3,
    "embedding_model": "amazon.titan-embed-text-v2:0",
    "chunking": "NONE",
    "identity_estate": "customers_v2 only -- see evals/__init__.py on why v1 is not "
                       "reachable by the same tool",
}


@dataclass(frozen=True)
class Cell:
    """One combination of the four axes. Frozen so it can key a results dict."""

    model: str
    prompt: str
    corpus: str
    retriever: str

    @property
    def key(self) -> str:
        return f"{self.model}/{self.prompt}/{self.corpus}/{self.retriever}"

    @property
    def prefix(self) -> str:
        return ARMS[self.corpus].prefix

    def as_dict(self) -> dict:
        return {
            "model": self.model,
            "prompt": self.prompt,
            "corpus": self.corpus,
            "retriever": self.retriever,
            "prefix": self.prefix,
        }


def cells(
    models: tuple[str, ...] = MODELS,
    prompts: tuple[str, ...] = PROMPT_KEYS,
    corpora: tuple[str, ...] = CORPORA,
    retrievers: tuple[str, ...] = RETRIEVERS,
) -> list[Cell]:
    """Every combination, in a fixed order.

    Ordered by model first so that a run interrupted halfway has finished whole
    models rather than a diagonal slice of everything -- a partial results file
    that can still answer "how did haiku do" is worth more than one that cannot
    answer anything.
    """
    unknown = set(models) - set(turn.MODELS)
    if unknown:
        raise ValueError(f"unknown models {sorted(unknown)}; choose from {sorted(turn.MODELS)}")
    unknown = set(prompts) - set(PROMPTS)
    if unknown:
        raise ValueError(f"unknown prompts {sorted(unknown)}; choose from {sorted(PROMPTS)}")
    unknown = set(corpora) - set(ARMS)
    if unknown:
        raise ValueError(f"unknown corpora {sorted(unknown)}; choose from {sorted(ARMS)}")

    return [
        Cell(model, prompt, corpus, retriever)
        for model, prompt, corpus, retriever in product(models, prompts, corpora, retrievers)
    ]
