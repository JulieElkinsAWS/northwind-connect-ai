"""`make kb-status` — what exists, what is in it, and whether the two agree.

Row counts come from Aurora and document counts come from S3, on purpose. Asking
Bedrock how many documents it ingested and believing the answer is how you miss a
data source whose inclusion prefix stopped matching anything: the ingestion job
reports COMPLETE with zero documents scanned, which is a success by every field
the API returns.
"""

import json
import os
import sys

from dotenv import load_dotenv

from kb.arms import ARMS, DB_ROLE, IAM_ROLE_NAME, SCHEMA
from kb.main import find_knowledge_base
from kb.vectorstore import chunk_counts
from load import aws
from load.dataapi import DataAPI


def s3_counts(bucket: str) -> dict[str, dict[str, int]]:
    s3 = aws.client("s3")
    counts: dict[str, dict[str, int]] = {}
    for arm in ARMS:
        docs = sidecars = 0
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=arm.prefix
        ):
            for obj in page.get("Contents", []):
                if obj["Key"].endswith(".metadata.json"):
                    sidecars += 1
                elif obj["Key"].endswith(".md"):
                    docs += 1
        counts[arm.key] = {"docs": docs, "sidecars": sidecars}
    return counts


def main() -> int:
    load_dotenv()
    bucket = os.environ["NORTHWIND_POLICY_BUCKET"]
    db = DataAPI()
    db.execute("SELECT 1")

    s3 = s3_counts(bucket)
    rows = chunk_counts(db)
    role = json.loads(
        db.execute(f"SELECT 1 AS present FROM pg_roles WHERE rolname = '{DB_ROLE}'")[
            "formattedRecords"
        ]
    )

    print(f"{'arm':<4} {'knowledge base':<26} {'id':<12} {'status':<8} "
          f"{'docs':>5} {'sidecar':>8} {'rows':>6}  agree")
    ok = True
    for arm in ARMS:
        kb = find_knowledge_base(arm.kb_name)
        kb_id = kb["knowledgeBaseId"] if kb else "-"
        status = kb["status"] if kb else "ABSENT"
        docs = s3[arm.key]["docs"]
        # One chunk per document, so rows should equal documents exactly. Any other
        # number means the chunking strategy is not what this project thinks it is.
        agree = rows[arm.key] == docs
        ok = ok and agree and status == "ACTIVE"
        print(f"{arm.key:<4} {arm.kb_name:<26} {kb_id:<12} {status:<8} "
              f"{docs:>5} {s3[arm.key]['sidecars']:>8} {rows[arm.key]:>6}  "
              f"{'yes' if agree else 'NO'}")

    print(f"\nvector store {SCHEMA}.kb_* on {db.cluster_arn.rsplit(':', 1)[-1]}, "
          f"db role {DB_ROLE} {'present' if role else 'MISSING'}, iam role {IAM_ROLE_NAME}")
    if not ok:
        print("rows should equal docs -- one chunk per document is chunking strategy NONE")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
