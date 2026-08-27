"""Thin RDS Data API wrapper with resume-aware retries.

An Aurora Serverless v2 cluster at MinCapacity 0 is genuinely asleep between
sessions. The first Data API call after an idle period fails while the cluster
scales up, so every caller needs this retry. Worth knowing before you write a
Lambda tool that queries a paused cluster on a live customer call — that cold
resume is a latency finding for the readiness assessment, not a bug.
"""

import os
import time

from botocore.exceptions import ClientError

from load import aws

RESUME_MARKERS = (
    "resuming",
    "is not currently available",
    "DatabaseResumingException",
    "Communications link failure",
)


class DataAPI:
    def __init__(self, cluster_arn: str | None = None, secret_arn: str | None = None,
                 database: str | None = None, region: str | None = None):
        self.cluster_arn = cluster_arn or os.environ["NORTHWIND_AURORA_CLUSTER_ARN"]
        self.secret_arn = secret_arn or os.environ["NORTHWIND_AURORA_SECRET_ARN"]
        self.database = database or os.environ.get("NORTHWIND_AURORA_DATABASE", "northwind")
        self.client = aws.client("rds-data")

    def _retry(self, fn, *, attempts: int = 12, delay: float = 5.0):
        last: Exception | None = None
        for i in range(attempts):
            try:
                return fn()
            except ClientError as exc:
                message = str(exc)
                if not any(m in message for m in RESUME_MARKERS):
                    raise
                last = exc
                if i == 0:
                    print("  cluster is paused/resuming, waiting...", flush=True)
                time.sleep(delay)
        raise RuntimeError(f"cluster did not become available: {last}")

    def execute(self, sql: str, parameters: list[dict] | None = None) -> dict:
        return self._retry(
            lambda: self.client.execute_statement(
                resourceArn=self.cluster_arn,
                secretArn=self.secret_arn,
                database=self.database,
                sql=sql,
                parameters=parameters or [],
                formatRecordsAs="JSON",
            )
        )

    def execute_raw(self, sql: str, parameters: list[dict] | None = None) -> dict:
        """Same as execute() but returns typed records rather than JSON strings."""
        return self._retry(
            lambda: self.client.execute_statement(
                resourceArn=self.cluster_arn,
                secretArn=self.secret_arn,
                database=self.database,
                sql=sql,
                parameters=parameters or [],
            )
        )

    def batch(self, sql: str, parameter_sets: list[list[dict]]) -> None:
        # Data API caps batch_execute_statement at 1000 parameter sets.
        for start in range(0, len(parameter_sets), 500):
            chunk = parameter_sets[start:start + 500]
            self._retry(
                lambda c=chunk: self.client.batch_execute_statement(
                    resourceArn=self.cluster_arn,
                    secretArn=self.secret_arn,
                    database=self.database,
                    sql=sql,
                    parameterSets=c,
                )
            )


def param(name: str, value) -> dict:
    """Build a Data API parameter, mapping None to SQL NULL."""
    if value is None:
        return {"name": name, "value": {"isNull": True}}
    if isinstance(value, bool):
        return {"name": name, "value": {"booleanValue": value}}
    if isinstance(value, int):
        return {"name": name, "value": {"longValue": value}}
    if isinstance(value, float):
        return {"name": name, "value": {"doubleValue": value}}
    return {"name": name, "value": {"stringValue": str(value)}}
