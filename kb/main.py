"""`make kb` — build both knowledge bases and ingest both corpora.

Idempotent by name: a knowledge base or data source that already exists is reused
rather than duplicated, so re-running this after a failed ingestion does not leave
four knowledge bases behind. Ids land in `.env.kb`, separately from `.env`, because
`make env` regenerates `.env` from stack outputs and would otherwise erase them.
"""

import json
import os
import sys
import time
from pathlib import Path

from botocore.exceptions import ClientError
from dotenv import load_dotenv

from kb import iam, vectorstore
from kb.arms import (
    ARMS,
    CHUNKING_STRATEGY,
    DB_SECRET_NAME,
    DIMENSIONS,
    EMBEDDING_MODEL_ID,
    IAM_ROLE_NAME,
    SCHEMA,
    Arm,
)
from load import aws
from load.dataapi import DataAPI

ENV_KB_PATH = Path(".env.kb")
POLL_SECONDS = 10
POLL_LIMIT = 90  # 15 minutes; 98 documents of ~250 bytes takes well under one
DELETE_POLL_SECONDS = 5
DELETE_POLL_LIMIT = 60  # 5 minutes; both arms deleted in well under one


def _agent():
    return aws.client("bedrock-agent")


def find_knowledge_base(name: str) -> dict | None:
    client = _agent()
    for page in client.get_paginator("list_knowledge_bases").paginate():
        for summary in page["knowledgeBaseSummaries"]:
            if summary["name"] == name:
                return client.get_knowledge_base(knowledgeBaseId=summary["knowledgeBaseId"])[
                    "knowledgeBase"
                ]
    return None


def create_knowledge_base(arm: Arm, role_arn: str, cluster_arn: str, secret_arn: str) -> dict:
    client = _agent()
    return client.create_knowledge_base(
        name=arm.kb_name,
        description=arm.description,
        roleArn=role_arn,
        knowledgeBaseConfiguration={
            "type": "VECTOR",
            "vectorKnowledgeBaseConfiguration": {
                "embeddingModelArn": (
                    f"arn:aws:bedrock:{aws.REGION}::foundation-model/{EMBEDDING_MODEL_ID}"
                ),
                "embeddingModelConfiguration": {
                    "bedrockEmbeddingModelConfiguration": {
                        "dimensions": DIMENSIONS,
                        "embeddingDataType": "FLOAT32",
                    }
                },
            },
        },
        storageConfiguration={
            "type": "RDS",
            "rdsConfiguration": {
                "resourceArn": cluster_arn,
                "credentialsSecretArn": secret_arn,
                "databaseName": os.environ.get("NORTHWIND_AURORA_DATABASE", "northwind"),
                "tableName": arm.table,
                "fieldMapping": {
                    "primaryKeyField": "id",
                    "vectorField": "embedding",
                    "textField": "chunks",
                    "metadataField": "metadata",
                    "customMetadataField": "custom_metadata",
                },
            },
        },
        tags={"project": "northwind-connect-ai", "arm": arm.key},
    )["knowledgeBase"]


def wait_active(kb_id: str) -> str:
    client = _agent()
    for _ in range(POLL_LIMIT):
        kb = client.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]
        status = kb["status"]
        if status == "ACTIVE":
            return status
        if status.endswith("FAILED") or status.endswith("UNSUCCESSFUL"):
            raise RuntimeError(f"{kb_id} is {status}: {kb.get('failureReasons')}")
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"{kb_id} did not become ACTIVE")


def ensure_data_source(arm: Arm, kb_id: str, bucket: str) -> str:
    client = _agent()
    name = f"{arm.kb_name}-s3"
    for page in client.get_paginator("list_data_sources").paginate(knowledgeBaseId=kb_id):
        for summary in page["dataSourceSummaries"]:
            if summary["name"] == name:
                return summary["dataSourceId"]

    return client.create_data_source(
        knowledgeBaseId=kb_id,
        name=name,
        description=f"s3://{bucket}/{arm.prefix}",
        dataSourceConfiguration={
            "type": "S3",
            "s3Configuration": {
                "bucketArn": f"arn:aws:s3:::{bucket}",
                "inclusionPrefixes": [arm.prefix],
            },
        },
        # DeletionPolicy RETAIN would leave orphaned vectors behind when a data
        # source is removed, and the arm would then be measuring a corpus that no
        # longer exists.
        dataDeletionPolicy="DELETE",
        vectorIngestionConfiguration={
            "chunkingConfiguration": {"chunkingStrategy": CHUNKING_STRATEGY}
        },
    )["dataSource"]["dataSourceId"]


def ingest(kb_id: str, data_source_id: str) -> dict:
    client = _agent()
    job = client.start_ingestion_job(knowledgeBaseId=kb_id, dataSourceId=data_source_id)[
        "ingestionJob"
    ]
    job_id = job["ingestionJobId"]
    for _ in range(POLL_LIMIT):
        job = client.get_ingestion_job(
            knowledgeBaseId=kb_id, dataSourceId=data_source_id, ingestionJobId=job_id
        )["ingestionJob"]
        if job["status"] in ("COMPLETE", "FAILED", "STOPPED"):
            return job
        time.sleep(POLL_SECONDS)
    raise RuntimeError(f"ingestion job {job_id} did not finish")


def write_env_kb(ids: dict[str, str]) -> None:
    lines = [
        "# Generated by `make kb`. Separate from .env because `make env` rewrites",
        "# that file from stack outputs and these resources are not in the stack.",
    ]
    lines += [f"{k}={v}" for k, v in sorted(ids.items())]
    ENV_KB_PATH.write_text("\n".join(lines) + "\n")
    print(f"\nwrote {ENV_KB_PATH}")


def main() -> int:
    load_dotenv()
    bucket = os.environ["NORTHWIND_POLICY_BUCKET"]
    cluster_arn = os.environ["NORTHWIND_AURORA_CLUSTER_ARN"]
    db = DataAPI()

    print("vector store")
    _, secret_arn = vectorstore.build(db)

    print("\naccess")
    role_arn = iam.ensure_role(cluster_arn, secret_arn, bucket)

    ids: dict[str, str] = {}
    results: list[dict] = []
    for arm in ARMS:
        print(f"\n{arm.kb_name}")
        kb = find_knowledge_base(arm.kb_name)
        if kb is None:
            # The cluster may have gone back to sleep during the IAM wait, and
            # Bedrock's validation connect does not retry.
            vectorstore.warm(db)
            kb = create_knowledge_base(arm, role_arn, cluster_arn, secret_arn)
            print(f"  created {kb['knowledgeBaseId']}")
        else:
            print(f"  reusing {kb['knowledgeBaseId']}")
        kb_id = kb["knowledgeBaseId"]
        wait_active(kb_id)

        data_source_id = ensure_data_source(arm, kb_id, bucket)
        print(f"  data source {data_source_id} -> s3://{bucket}/{arm.prefix}")

        job = ingest(kb_id, data_source_id)
        stats = job.get("statistics", {})
        print(
            f"  ingestion {job['status']}: "
            f"scanned={stats.get('numberOfDocumentsScanned')} "
            f"metadata={stats.get('numberOfMetadataDocumentsScanned')} "
            f"indexed={stats.get('numberOfNewDocumentsIndexed')} "
            f"modified={stats.get('numberOfModifiedDocumentsIndexed')} "
            f"failed={stats.get('numberOfDocumentsFailed')} "
            f"skipped={stats.get('numberOfDocumentsSkipped')}"
        )
        if job["status"] != "COMPLETE":
            print(f"  failure reasons: {job.get('failureReasons')}")

        ids[f"NORTHWIND_KB_{arm.key.upper()}"] = kb_id
        ids[f"NORTHWIND_KB_DS_{arm.key.upper()}"] = data_source_id
        results.append({"arm": arm, "job": job, "kb_id": kb_id})

    counts = vectorstore.chunk_counts(db)
    write_env_kb(ids)

    print(f"\n{'arm':<4} {'knowledge base':<12} {'prefix':<14} {'status':<9} "
          f"{'indexed':>8} {'failed':>7} {'rows':>6}")
    ok = True
    for r in results:
        stats = r["job"].get("statistics", {})
        indexed = stats.get("numberOfNewDocumentsIndexed", 0) + stats.get(
            "numberOfModifiedDocumentsIndexed", 0
        )
        failed = stats.get("numberOfDocumentsFailed", 0)
        rows = counts[r["arm"].key]
        ok = ok and r["job"]["status"] == "COMPLETE" and not failed and rows > 0
        print(f"{r['arm'].key:<4} {r['kb_id']:<12} {r['arm'].prefix:<14} "
              f"{r['job']['status']:<9} {indexed:>8} {failed:>7} {rows:>6}")

    print(f"\nembedding {EMBEDDING_MODEL_ID} @ {DIMENSIONS}d, chunking {CHUNKING_STRATEGY}, "
          f"store {SCHEMA}.kb_* on {cluster_arn.rsplit(':', 1)[-1]}, role {IAM_ROLE_NAME}")
    return 0 if ok else 1


def wait_deleted(kb_id: str) -> bool:
    """Block until the knowledge base is really gone. True if it is, False if it failed.

    `delete_knowledge_base` returns the moment the request is accepted, and the actual
    work happens afterwards: Bedrock connects to the vector store to remove its own
    chunks, using the service role. So everything the deletion depends on has to still
    exist while this poll runs -- which is the whole reason it exists.
    """
    client = _agent()
    for _ in range(DELETE_POLL_LIMIT):
        try:
            kb = client.get_knowledge_base(knowledgeBaseId=kb_id)["knowledgeBase"]
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                return True
            raise
        if kb["status"] == "DELETE_UNSUCCESSFUL":
            print(f"    DELETE_UNSUCCESSFUL: {kb.get('failureReasons')}")
            return False
        time.sleep(DELETE_POLL_SECONDS)
    print(f"    timed out after {DELETE_POLL_LIMIT * DELETE_POLL_SECONDS}s")
    return False


def retain_and_delete(kb_id: str) -> bool:
    """Second attempt, for a knowledge base whose vector store it can no longer reach.

    This is the escape hatch named in Bedrock's own failure message: set the data
    source's `dataDeletionPolicy` to RETAIN so it stops trying to delete vectors, then
    remove the data source and the knowledge base. `ensure_data_source` deliberately
    creates them as DELETE -- retaining vectors from a live data source would leave an
    arm measuring a corpus that no longer exists -- so RETAIN is only ever set here, on
    the way out, when there is no vector store left for the policy to protect.
    """
    client = _agent()
    for summary in client.list_data_sources(knowledgeBaseId=kb_id).get(
        "dataSourceSummaries", []
    ):
        ds_id = summary["dataSourceId"]
        detail = client.get_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)[
            "dataSource"
        ]
        # update_data_source is a full replace, not a patch: echo the existing
        # configuration back with only dataDeletionPolicy changed.
        kwargs = {
            "knowledgeBaseId": kb_id,
            "dataSourceId": ds_id,
            "name": detail["name"],
            "dataSourceConfiguration": detail["dataSourceConfiguration"],
            "dataDeletionPolicy": "RETAIN",
        }
        for optional in (
            "description",
            "serverSideEncryptionConfiguration",
            "vectorIngestionConfiguration",
        ):
            if optional in detail:
                kwargs[optional] = detail[optional]
        client.update_data_source(**kwargs)
        client.delete_data_source(knowledgeBaseId=kb_id, dataSourceId=ds_id)
        print(f"    data source {ds_id}: RETAIN, then deleted")

    time.sleep(DELETE_POLL_SECONDS)  # the data source delete is asynchronous too
    client.delete_knowledge_base(knowledgeBaseId=kb_id)
    return wait_deleted(kb_id)


def teardown() -> int:
    """`make kb-teardown`. The knowledge bases are not in the CloudFormation stack.

    `make teardown` deletes the stack and would leave these behind. They cost
    nothing while idle -- the vectors live in the Aurora cluster the stack owns --
    but an orphaned knowledge base pointing at a deleted cluster is a confusing
    thing to find later, so it gets its own target rather than a note in a README.

    The order below is load-bearing, and an earlier version of this function got it
    wrong. It fired both `delete_knowledge_base` calls without waiting, then dropped the
    pgvector tables and deleted the service role -- removing, within about two seconds,
    the two things Bedrock needs in order to finish deleting. Both arms landed in
    DELETE_UNSUCCESSFUL and had to be cleared by hand, after the Aurora cluster they
    pointed at was already gone. So: wait for each knowledge base to actually disappear
    first, and only then take away what it was using.
    """
    load_dotenv()
    client = _agent()
    stranded: list[str] = []
    for arm in ARMS:
        kb = find_knowledge_base(arm.kb_name)
        if kb is None:
            print(f"  {arm.kb_name}: absent")
            continue
        kb_id = kb["knowledgeBaseId"]
        print(f"  {arm.kb_name}: deleting {kb_id}")
        client.delete_knowledge_base(knowledgeBaseId=kb_id)
        if wait_deleted(kb_id) or retain_and_delete(kb_id):
            print(f"  {arm.kb_name}: gone")
        else:
            stranded.append(f"{arm.kb_name} ({kb_id})")

    if stranded:
        # Stop here rather than press on. Dropping the tables now is what created this
        # state in the first place, and it would make the remaining cleanup harder, not
        # easier: a knowledge base can still be deleted while its vector store exists.
        print(f"\nstill undeleted: {', '.join(stranded)}")
        print("leaving the vector tables and the service role in place so a re-run can")
        print("finish the job. Deleting them now is what strands a knowledge base.")
        return 1

    db = DataAPI()
    for arm in ARMS:
        db.execute(f"DROP TABLE IF EXISTS {arm.table}")
        print(f"  dropped {arm.table}")

    iam_client = aws.client("iam")
    try:
        iam_client.delete_role_policy(RoleName=IAM_ROLE_NAME, PolicyName="northwind-kb-access")
        iam_client.delete_role(RoleName=IAM_ROLE_NAME)
        print(f"  deleted role {IAM_ROLE_NAME}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise

    # The secret `vectorstore.build` created for Bedrock's database user. Left behind it
    # bills $0.40/month forever, which is small enough to go unnoticed and is exactly why
    # it went unnoticed. `--force-delete-without-recovery` because the default 30-day
    # recovery window keeps charging for a secret nobody intends to recover.
    sm = aws.client("secretsmanager")
    try:
        sm.delete_secret(SecretId=DB_SECRET_NAME, ForceDeleteWithoutRecovery=True)
        print(f"  deleted secret {DB_SECRET_NAME}")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise

    ENV_KB_PATH.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(teardown() if "--teardown" in sys.argv else main())
