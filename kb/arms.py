"""The two arms of the experiment, and everything held constant between them.

Everything that is not the corpus is a constant in this file, on purpose. The
embedding model, the dimension count, the chunking strategy and the retrieval
depth are identical in both arms, so the only difference between the two knowledge
bases is which 60-or-38 documents went in. An eval that varied the embedding model
alongside the corpus would produce a number nobody could attribute.
"""

from dataclasses import dataclass

# Held constant across arms. Titan Embeddings V2 at 1024 dimensions is the
# default for Bedrock knowledge bases; the point is not that it is the best
# available but that it is the same one twice.
EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"
DIMENSIONS = 1024

# See `kb/__init__.py`: NONE means one chunk per document, which is only safe
# because remediation item 6 made each document one policy.
CHUNKING_STRATEGY = "NONE"

SCHEMA = "bedrock_integration"
DB_ROLE = "bedrock_kb"
DB_SECRET_NAME = "northwind/kb/bedrock-db-user"
IAM_ROLE_NAME = "northwind-kb-bedrock"


@dataclass(frozen=True)
class Arm:
    key: str
    prefix: str
    kb_name: str
    description: str

    @property
    def table(self) -> str:
        return f"{SCHEMA}.kb_{self.key}"

    @property
    def index_prefix(self) -> str:
        return f"kb_{self.key}"


ARMS: tuple[Arm, ...] = (
    Arm(
        key="v1",
        prefix="policies/",
        kb_name="northwind-policies-v1",
        description=(
            "Pre-remediation policy corpus: 60 documents, no metadata sidecars, "
            "unresolved contradictions. The retrieval baseline."
        ),
    ),
    Arm(
        key="v2",
        prefix="policies-v2/",
        kb_name="northwind-policies-v2",
        description=(
            "Post-remediation policy corpus: 38 documents, a metadata sidecar on "
            "every one, contradictions resolved and superseded documents retired."
        ),
    ),
)

BY_KEY = {arm.key: arm for arm in ARMS}
