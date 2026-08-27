"""pgvector on the existing Aurora cluster: extension, schema, tables, DB role.

Every statement here is idempotent, because this runs again every time an arm is
rebuilt and the interesting failure is the one where the second run behaves
differently from the first.
"""

import json
import secrets

from botocore.exceptions import ClientError

from kb.arms import ARMS, DB_ROLE, DB_SECRET_NAME, DIMENSIONS, SCHEMA, Arm
from load import aws
from load.dataapi import DataAPI

# The four columns Bedrock requires, plus the optional fifth. `custom_metadata`
# is what makes the sidecars usable: without it every sidecar attribute would need
# its own column, and the schema would have to change whenever the corpus grew a
# new attribute. With it, all seven attributes land in one jsonb column and any of
# them can be filtered on at retrieval time.
COLUMNS = """
    id uuid PRIMARY KEY,
    embedding vector({dimensions}),
    chunks text,
    metadata json,
    custom_metadata jsonb
"""


def warm(db: DataAPI) -> None:
    """Wake the cluster before anything that cannot retry.

    Bedrock validates the vector store synchronously during CreateKnowledgeBase.
    At MinCapacity 0 the cluster may be asleep, and Bedrock's own connection
    attempt has no equivalent of `DataAPI._retry` -- it fails the call and returns
    a validation error naming the table, which reads like a schema mistake rather
    than a paused database. So we resume it here, where the retry lives.
    """
    db.execute("SELECT 1")


def ensure_extension_and_schema(db: DataAPI) -> str:
    db.execute("CREATE EXTENSION IF NOT EXISTS vector")
    db.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    result = db.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    version = json.loads(result["formattedRecords"])[0]["extversion"]
    return version


def ensure_table(db: DataAPI, arm: Arm) -> None:
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {arm.table} ({COLUMNS.format(dimensions=DIMENSIONS)})"
    )
    # HNSW on the vector column is required. Cosine distance because Titan
    # embeddings are normalised, which is also what Bedrock's own retrieval
    # assumes -- an l2 index here would silently rank differently from the
    # console.
    db.execute(
        f"CREATE INDEX IF NOT EXISTS {arm.index_prefix}_embedding_idx ON {arm.table} "
        "USING hnsw (embedding vector_cosine_ops)"
    )
    # Full-text index on the chunk text. Bedrock uses it for hybrid search; without
    # it a HYBRID retrieval request degrades to semantic-only and reports success,
    # which is the kind of quiet downgrade this project keeps finding.
    db.execute(
        f"CREATE INDEX IF NOT EXISTS {arm.index_prefix}_chunks_fts_idx ON {arm.table} "
        "USING gin (to_tsvector('simple', chunks))"
    )
    # GIN on custom_metadata is what makes metadata filtering efficient. It is
    # optional only in the sense that retrieval works without it.
    db.execute(
        f"CREATE INDEX IF NOT EXISTS {arm.index_prefix}_custom_metadata_idx ON {arm.table} "
        "USING gin (custom_metadata)"
    )


def ensure_db_role(db: DataAPI) -> str:
    """A login role scoped to the vector schema, and a secret Bedrock can read.

    Returns the secret ARN. The password is generated here and stored in Secrets
    Manager; on a re-run the existing secret is reused rather than rotated, so the
    role and the secret cannot drift apart.
    """
    sm = aws.client("secretsmanager")
    cluster_identifier = _cluster_identifier(db)

    try:
        existing = sm.get_secret_value(SecretId=DB_SECRET_NAME)
        password = json.loads(existing["SecretString"])["password"]
        secret_arn = existing["ARN"]
        created = False
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        password = secrets.token_urlsafe(32)
        secret_arn = sm.create_secret(
            Name=DB_SECRET_NAME,
            Description="Least-privilege Aurora login for the Bedrock knowledge bases",
            SecretString=json.dumps(
                {
                    "username": DB_ROLE,
                    "password": password,
                    "engine": "postgres",
                    "dbClusterIdentifier": cluster_identifier,
                    "dbname": db.database,
                }
            ),
        )["ARN"]
        created = True

    # token_urlsafe emits [A-Za-z0-9_-] only, so there is nothing to escape. The
    # assertion is here because the day someone swaps the generator for one that
    # emits a quote is the day this becomes an injection.
    if "'" in password or "\\" in password:
        raise RuntimeError("generated password is not safe to inline in DDL")

    exists = json.loads(
        db.execute(f"SELECT 1 AS present FROM pg_roles WHERE rolname = '{DB_ROLE}'")[
            "formattedRecords"
        ]
    )
    verb = "ALTER" if exists else "CREATE"
    db.execute(f"{verb} ROLE {DB_ROLE} LOGIN PASSWORD '{password}'")

    db.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {DB_ROLE}")
    for arm in ARMS:
        db.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {arm.table} TO {DB_ROLE}")
    # So a later arm added to ARMS does not silently come up unreadable.
    db.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA {SCHEMA} "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {DB_ROLE}"
    )

    print(f"  db role {DB_ROLE}: {'created' if not exists else 'present'}, "
          f"secret {'created' if created else 'reused'}")
    return secret_arn


def _cluster_identifier(db: DataAPI) -> str:
    return db.cluster_arn.rsplit(":", 1)[-1]


def chunk_counts(db: DataAPI) -> dict[str, int]:
    """Rows per arm. The only honest answer to "did the ingestion work"."""
    counts: dict[str, int] = {}
    for arm in ARMS:
        rows = json.loads(
            db.execute(f"SELECT count(*) AS n FROM {arm.table}")["formattedRecords"]
        )
        counts[arm.key] = int(rows[0]["n"])
    return counts


def build(db: DataAPI | None = None) -> tuple[str, str]:
    """Everything the vector store needs before a knowledge base can be created."""
    db = db or DataAPI()
    warm(db)
    version = ensure_extension_and_schema(db)
    print(f"  pgvector {version}, schema {SCHEMA}")
    for arm in ARMS:
        ensure_table(db, arm)
        print(f"  table {arm.table} + 3 indexes")
    secret_arn = ensure_db_role(db)
    return version, secret_arn
