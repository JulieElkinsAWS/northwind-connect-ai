"""Shared boto3 session.

Region is resolved explicitly rather than left to botocore's env-var chain.
botocore honours AWS_DEFAULT_REGION but not always AWS_REGION, so code that
works under `make` (which exports both) breaks when you run a module directly.
Passing region_name explicitly removes the ambiguity.
"""

import os

import boto3
from dotenv import load_dotenv

load_dotenv()
# `.env` is regenerated from stack outputs by `make env`, so resources that are
# not in the stack -- the knowledge bases -- keep their ids in a second file.
load_dotenv(".env.kb")

REGION = os.environ.get("AWS_DEFAULT_REGION") or os.environ.get("AWS_REGION") or "us-west-2"

_session = boto3.Session(region_name=REGION)


def client(service: str):
    return _session.client(service)


def resource(service: str):
    return _session.resource(service)
