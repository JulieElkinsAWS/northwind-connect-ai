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

import pytest
from botocore.exceptions import ClientError

from agent_tools import kb_retriever
from agent_tools.kb_retriever import (
    RESUMING,
    RESUME_ATTEMPTS,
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

    A list rather than a single exception, so a test can say "fail once, then
    succeed" -- which is the case the retry exists for and the one a single-shot
    fake cannot express.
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
    monkeypatch.setattr(kb_retriever.time, "sleep", lambda seconds: None)
    return runtime


class TestAPausedClusterIsTransientNotAFault:
    """Found on the first retrieval of a morning, against a cluster that had scaled
    to zero overnight. Aurora Serverless v2 auto-pauses; the first contact after any
    idle period is exactly when this fires, and before Phase 6 it propagated raw.
    """

    def test_a_resuming_cluster_is_retried_and_succeeds(self, monkeypatch, kb_configured):
        runtime = install(monkeypatch, FakeRuntime([
            client_error("ValidationException", RESUMING_MESSAGE),
            None,
        ]))
        assert kb_hits("returns window", prefix=PREFIX) == []
        assert runtime.calls == 2

    def test_a_cluster_that_never_wakes_raises_the_typed_error(self, monkeypatch, kb_configured):
        """Bounded, and the bound matters: `probe_connect` holds the whole turn to an
        8-second budget, so waiting until Aurora is ready would trade a stack trace
        for a customer watching a spinner past the timeout."""
        runtime = install(monkeypatch, FakeRuntime(
            [client_error("ValidationException", RESUMING_MESSAGE)] * (RESUME_ATTEMPTS + 2)
        ))
        with pytest.raises(VectorStoreResuming):
            kb_hits("returns window", prefix=PREFIX)
        assert runtime.calls == RESUME_ATTEMPTS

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
