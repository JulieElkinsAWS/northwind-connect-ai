"""The service role Bedrock assumes to build the knowledge bases.

Scoped four ways: one embedding model, one Aurora cluster, one secret, two S3
prefixes. Nothing here says `Resource: "*"`, which matters more than it looks --
this role can reach the Data API, and the Data API is how the rest of this project
reads customer records. The DB role it authenticates as is the reason that reach
stops at two vector tables, but the IAM policy should not be the layer that
depends on it.
"""

import json
import time

from botocore.exceptions import ClientError

from kb.arms import ARMS, EMBEDDING_MODEL_ID, IAM_ROLE_NAME
from load import aws


def _account_and_region() -> tuple[str, str]:
    sts = aws.client("sts")
    return sts.get_caller_identity()["Account"], aws.REGION


def trust_policy(account: str, region: str) -> dict:
    """Confused-deputy conditions, not a bare service principal.

    Without them any Bedrock knowledge base in any account that learns this role's
    ARN could ask Bedrock to assume it. The conditions cost nothing and are the
    difference between a role scoped to this account's knowledge bases and a role
    scoped to the service.
    """
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "bedrock.amazonaws.com"},
                "Action": "sts:AssumeRole",
                "Condition": {
                    "StringEquals": {"aws:SourceAccount": account},
                    "ArnLike": {
                        "aws:SourceArn": f"arn:aws:bedrock:{region}:{account}:knowledge-base/*"
                    },
                },
            }
        ],
    }


def permissions_policy(
    account: str, region: str, cluster_arn: str, secret_arn: str, bucket: str
) -> dict:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "EmbedWithOneModel",
                "Effect": "Allow",
                "Action": "bedrock:InvokeModel",
                "Resource": f"arn:aws:bedrock:{region}::foundation-model/{EMBEDDING_MODEL_ID}",
            },
            {
                "Sid": "AuroraDataApi",
                "Effect": "Allow",
                "Action": [
                    "rds:DescribeDBClusters",
                    "rds-data:ExecuteStatement",
                    "rds-data:BatchExecuteStatement",
                ],
                "Resource": cluster_arn,
            },
            {
                "Sid": "TheLeastPrivilegeDbLoginOnly",
                "Effect": "Allow",
                "Action": "secretsmanager:GetSecretValue",
                "Resource": secret_arn,
            },
            {
                "Sid": "ReadTheTwoPolicyPrefixes",
                "Effect": "Allow",
                "Action": "s3:GetObject",
                "Resource": [f"arn:aws:s3:::{bucket}/{arm.prefix}*" for arm in ARMS],
                # The bucket holds nothing else today. The condition is what keeps
                # that true when it does.
                "Condition": {"StringEquals": {"aws:ResourceAccount": account}},
            },
            {
                "Sid": "ListOnlyThosePrefixes",
                "Effect": "Allow",
                "Action": "s3:ListBucket",
                "Resource": f"arn:aws:s3:::{bucket}",
                "Condition": {
                    "StringLike": {"s3:prefix": [f"{arm.prefix}*" for arm in ARMS]}
                },
            },
        ],
    }


def ensure_role(cluster_arn: str, secret_arn: str, bucket: str) -> str:
    """Create or update the role, and return its ARN."""
    iam = aws.client("iam")
    account, region = _account_and_region()
    trust = trust_policy(account, region)

    try:
        arn = iam.get_role(RoleName=IAM_ROLE_NAME)["Role"]["Arn"]
        iam.update_assume_role_policy(
            RoleName=IAM_ROLE_NAME, PolicyDocument=json.dumps(trust)
        )
        state = "updated"
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchEntity":
            raise
        arn = iam.create_role(
            RoleName=IAM_ROLE_NAME,
            AssumeRolePolicyDocument=json.dumps(trust),
            Description="Bedrock knowledge base access to Aurora pgvector and the policy corpus",
            Tags=[
                {"Key": "project", "Value": "northwind-connect-ai"},
                {"Key": "purpose", "Value": "lab"},
            ],
        )["Role"]["Arn"]
        state = "created"

    iam.put_role_policy(
        RoleName=IAM_ROLE_NAME,
        PolicyName="northwind-kb-access",
        PolicyDocument=json.dumps(
            permissions_policy(account, region, cluster_arn, secret_arn, bucket)
        ),
    )
    print(f"  iam role {IAM_ROLE_NAME}: {state}")

    if state == "created":
        # IAM is eventually consistent and CreateKnowledgeBase validates the role
        # by assuming it. A fresh role fails that check for a few seconds with an
        # error that names the role rather than the timing.
        time.sleep(12)
    return arn
