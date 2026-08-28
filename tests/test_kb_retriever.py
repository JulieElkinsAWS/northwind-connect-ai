"""Unit tests for the Bedrock retriever's failure modes. No AWS calls.

Only the failure modes. The happy path -- metadata mapping, the local product-line
filter, `(whole document)` sections -- is covered by the live probe and by the eval
grid, both of which ran against a real knowledge base. What neither of them can
reach is what happens when the vector store is not there, or is not awake yet, and
those two are the branches that decide whether a customer sees a stack trace.

The fake client raises rather than returns, which is the whole point: `retrieve` is
the one call in this module, and every test here is about which exception type comes
out the other side.
"""

import time

import pytest
from botocore.exceptions import ClientError

from agent_tools import kb_retriever
from agent_tools.kb_retriever import (
    RESUMING,
    KnowledgeBaseUnavailable,
    VectorStoreResuming,
    kb_hits,
)

PREFIX = "policies-v2/"

# The message RdsData actually returns, with the instance identifier removed. The
# substring `RESUMING` matches is the part that is stable across accounts; the id is
# not, and this repository is public.
RESUMING_MESSAGE = (
    "The vector database encountered an error while processing the request: "
    f"The Aurora DB instance <id> {RESUMING}. Please wait a few seconds and try again."
)


def client_error(code: str, message: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "Retrieve")


class FakeRuntime:
    """Raises `errors[n]` on call n, then returns an empty result set.

    A list rather than a single exception, and it keeps counting past the end, because
    what most of these tests assert is the *number* of calls. Handing it four errors
    and expecting one call is how "there is no retry" gets stated as an assertion
    rather than a comment: a single-shot fake could not tell a second attempt that
    failed from one that never happened.
    """

    def __init__(self, errors: list[ClientError | None]):
        self.errors = list(errors)
        self.calls = 0

    def retrieve(self, **kwargs):
        self.calls += 1
        error = self.errors.pop(0) if self.errors else None
        if error is not None:
            raise error
        return {"retrievalResults": []}


@pytest.fixture
def kb_configured(monkeypatch):
    """A knowledge base id in the environment, so `knowledge_base_id` is not the
    thing under test in tests that are about `retrieve`."""
    monkeypatch.setenv("NORTHWIND_KB_V2", "kb-test")


def install(monkeypatch, runtime: FakeRuntime) -> FakeRuntime:
    monkeypatch.setattr(kb_retriever.aws, "client", lambda service: runtime)
    # `time.sleep` is made to explode rather than stubbed out. This module must not
    # sleep at all, and a stub would let a reintroduced wait pass silently -- see
    # `test_it_does_not_spend_the_turn_budget_waiting`.
    monkeypatch.setattr(time, "sleep", _no_sleeping)
    return runtime


def _no_sleeping(seconds):
    raise AssertionError(
        f"kb_hits slept for {seconds}s. An 8-second Connect block cannot wait out an "
        "Aurora resume, so a wait here only buys a slower failure."
    )


class TestAPausedClusterIsTransientNotAFault:
    """Found on the first retrieval of a morning, against a cluster that had scaled
    to zero overnight. Aurora Serverless v2 auto-pauses; the first contact after any
    idle period is exactly when this fires, and before Phase 6 it propagated raw.
    """

    def test_a_resuming_cluster_raises_the_typed_error_on_the_first_attempt(
        self, monkeypatch, kb_configured
    ):
        runtime = install(monkeypatch, FakeRuntime([
            client_error("ValidationException", RESUMING_MESSAGE),
        ]))
        with pytest.raises(VectorStoreResuming):
            kb_hits("returns window", prefix=PREFIX)
        assert runtime.calls == 1

    def test_it_does_not_spend_the_turn_budget_waiting(self, monkeypatch, kb_configured):
        """The design decision, asserted rather than left in a comment.

        The instinctive fix -- sleep briefly and try again -- is wrong twice over. A
        resume takes tens of seconds (`load/dataapi.py` budgets 12 attempts at 5s for
        the same event on the same cluster), so a short wait rarely converts a failure
        into a success; and a synchronous Connect Lambda has 8 seconds for the whole
        turn, so what the wait reliably does is push it into a timeout that Connect
        then retries anyway. Connect's three retries plus `replayable()` are what span
        the resume window. This asserts nobody quietly re-adds the sleep: the retrieve
        call is made exactly once and `time.sleep` is never reached.
        """
        runtime = install(monkeypatch, FakeRuntime(
            [client_error("ValidationException", RESUMING_MESSAGE)] * 4
        ))
        with pytest.raises(VectorStoreResuming):
            kb_hits("returns window", prefix=PREFIX)
        assert runtime.calls == 1

    def test_the_error_says_the_turn_should_be_retried(self, monkeypatch, kb_configured):
        """The caller above this decides whether to retry, so it has to be told that
        retrying is the right response rather than left to infer it from a type."""
        install(monkeypatch, FakeRuntime([
            client_error("ValidationException", RESUMING_MESSAGE),
        ]))
        with pytest.raises(VectorStoreResuming) as raised:
            kb_hits("returns window", prefix=PREFIX)
        assert "retried" in str(raised.value)

    def test_it_is_not_the_same_type_as_an_unbuilt_knowledge_base(self):
        """The operator response differs -- wait, versus run `make kb`. One type for
        both would send a human to look at a build that is fine."""
        assert not issubclass(VectorStoreResuming, KnowledgeBaseUnavailable)
        assert not issubclass(KnowledgeBaseUnavailable, VectorStoreResuming)

    def test_a_genuine_validation_error_is_not_retried(self, monkeypatch, kb_configured):
        """A paused cluster and a malformed request arrive as the same
        `ValidationException`, so the match is on the message. Narrow on purpose: a
        schema mistake must keep failing immediately instead of being retried twice
        and relabelled as an infrastructure hiccup.
        """
        runtime = install(monkeypatch, FakeRuntime([
            client_error("ValidationException", "1 validation error detected: filter"),
        ]))
        with pytest.raises(ClientError):
            kb_hits("returns window", prefix=PREFIX)
        assert runtime.calls == 1

    def test_a_throttle_is_not_absorbed_either(self, monkeypatch, kb_configured):
        """Rule 2. A throttle is a fault and must reach the flow's error branch, not
        arrive at the model as a corpus that had nothing to say."""
        install(monkeypatch, FakeRuntime([client_error("ThrottlingException", "slow down")]))
        with pytest.raises(ClientError):
            kb_hits("returns window", prefix=PREFIX)


class TestAMissingKnowledgeBaseIsAFault:
    def test_a_deleted_knowledge_base_raises_unavailable(self, monkeypatch, kb_configured):
        install(monkeypatch, FakeRuntime([
            client_error("ResourceNotFoundException", "no such knowledge base"),
        ]))
        with pytest.raises(KnowledgeBaseUnavailable):
            kb_hits("returns window", prefix=PREFIX)

    def test_an_unset_environment_variable_names_the_fix(self, monkeypatch):
        monkeypatch.delenv("NORTHWIND_KB_V2", raising=False)
        with pytest.raises(KnowledgeBaseUnavailable) as raised:
            kb_hits("returns window", prefix=PREFIX)
        assert "make kb" in str(raised.value)

    def test_an_unknown_prefix_is_refused_rather_than_guessed(self, monkeypatch):
        with pytest.raises(KnowledgeBaseUnavailable):
            kb_hits("returns window", prefix="policies-v3/")
