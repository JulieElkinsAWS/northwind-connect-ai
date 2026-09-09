# What the linters say about `data-estate.yaml`, and which findings are accepted

`cfn-guard` reports **17 failing rules** against this template. None of them is a defect,
and that sentence is worthless without the table that backs it — so here is the table. A
clean report was never the goal; a template that fails 17 compliance rules for seventeen
reasons its author can name is a different artifact from one that fails them by accident,
and this file is the difference.

Run these yourself:

```
cfn-lint infra/data-estate.yaml
cfn-guard validate --rules <registry rules> --data infra/data-estate.yaml --show-summary fail
```

Measured 2026-09-09 with **cfn-lint 1.56.1** and **cfn-guard 3.2.1**, against the 61 rules
in the 60 `dynamodb/`, `amazon_rds/`, `amazon_s3/` and `amazon_ec2/` rule files of the
[AWS Guard Rules Registry](https://github.com/aws-cloudformation/aws-guard-rules-registry)
at commit `7f7340c`. Both checks are **static** — they read the template, not a deployed
stack, and there is no deployed stack: the estate was torn down after Phase 6 and
`make deploy` stands it back up.

**cfn-lint: 0 findings.**

---

## The three categories

Every failing rule falls into exactly one of these, and the category is the whole point.

### 1. The rule is wrong about this template (6 rules)

These are not accepted risks. They are rules whose model of the resource does not match
what Aurora Serverless v2 and modern S3 actually do, and acting on any of them would make
the template worse.

| Rule | Why it misfires |
|---|---|
| `RDS_MASTER_USER_PASSWORD_USES_SECURE_PARAMETER` | Fires because `MasterUserPassword` is **absent**. It is absent because `ManageMasterUserPassword: true` hands generation and rotation to Secrets Manager, which is strictly better than the `NoEcho` parameter the rule asks for. The rule predates the property. Satisfying it would mean putting a password parameter back into a public template. |
| `RDS_CLUSTER_MASTER_USER_PASSWORD_USES_SECURE_PARAMETER` | Same cause, cluster-scoped. |
| `RDS_STORAGE_ENCRYPTED` | Fires on `AuroraInstance`. For Aurora, storage encryption is a **cluster** property, and `AuroraCluster` sets `StorageEncrypted: true`. Instances inherit it; there is no instance-level property to set. |
| `RDS_MULTI_AZ_SUPPORT` | `MultiAZ` is a valid property on `AWS::RDS::DBInstance`, but the resource schema's own description says it **"doesn't apply to Amazon Aurora because the DB instance Availability Zones (AZs) are managed by the DB cluster"**. `DescribeOrderableDBInstanceOptions` corroborates: every `db.serverless` `aurora-postgresql` option sampled reports `MultiAZCapable: false`. Aurora gets AZ redundancy from reader instances, not this flag. (It is also a lab — see category 2.) |
| `S3_BUCKET_NO_PUBLIC_RW_ACL` | Looks for an `AccessControl` property and fails on its absence. ACLs are the legacy mechanism; `PolicyBucket` sets all four `PublicAccessBlockConfiguration` flags to `true`, which is both the modern equivalent and strictly stronger. |
| `DYNAMODB_TABLE_MUST_BE_ENCRYPTED` | DynamoDB tables are **always** encrypted at rest. There is no unencrypted state to be in. |

### 2. Deliberate lab posture (10 rules)

This estate holds 414 rows of synthetic data about a fictional outdoor-goods retailer. It
exists to be stood up, measured against, and torn down. Durability and observability
controls that are correct for production are cost with no benefit here, and the template's
own header says so: *"Nothing here is Multi-AZ; this is a lab."*

| Rule | The deliberate choice |
|---|---|
| `DYNAMODB_PITR_ENABLED` | `PointInTimeRecoveryEnabled: false`. The seed data is regenerable from `load/`. |
| `DB_INSTANCE_BACKUP_ENABLED` | `BackupRetentionPeriod: 1`, the minimum Aurora allows. |
| `RDS_INSTANCE_DELETION_PROTECTION_ENABLED` | `DeletionProtection: false`. Tearing down cleanly is a requirement, not an oversight — every resource carries `DeletionPolicy: Delete` for the same reason. |
| `S3_BUCKET_REPLICATION_ENABLED` | Cross-region replication of synthetic policy PDFs. |
| `S3_BUCKET_DEFAULT_LOCK_ENABLED` | Object Lock would actively obstruct teardown. |
| `S3_BUCKET_LOGGING_ENABLED` | Access logging. The cheapest item on this list and the most defensible to add if this stopped being a lab. |
| `RDS_INSTANCE_LOGGING_ENABLED` | Postgres log exports to CloudWatch. |
| `RDS_ENHANCED_MONITORING_ENABLED` | Per-second OS metrics on a cluster that sits at 0 ACU most of the time. |
| `DYNAMODB_TABLE_ENCRYPTED_KMS` | Wants a customer-managed key. The AWS-owned default key is used instead; a CMK costs $1/month per key and buys no control this project needs. `ContactSessionsTable` is the one exception and sets `SSEEnabled: true` explicitly, because it holds transcript text — see its comment. |
| `RDS_AUTOMATIC_MINOR_VERSION_UPGRADE_ENABLED` | This one is a genuine tension rather than an easy call. `EngineVersion: "16.14"` is pinned so a rerun of the Phase 5 eval is reproducible; auto-upgrade would silently defeat the pin. Reproducibility wins here and would not win in production. (Verified 2026-09-09: `16.14` is still available in `us-east-1`, `us-west-2` and `eu-west-1`, and is the newest non-Limitless 16.x.) |

### 3. Accepted risk (1 rule)

| Rule | Status |
|---|---|
| `RDS_MASTER_USER_NAME_USES_SECURE_PARAMETER` | **Still failing after a partial fix, deliberately.** |

`MasterUsername` was a hardcoded literal, `northwind_admin`. In a public template that is
the same known admin username in every clone. It is now `!Ref AuroraMasterUsername`.

That did **not** clear the rule, and the count above did not drop. The rule requires the
referenced parameter to have `NoEcho: true` **and no `Default`**. Both are refused:

- **`NoEcho: true` on a username is a false signal.** It marks the field as secret, which
  invites the reader to assume the password is in this file too. It is not — that is the
  point of `ManageMasterUserPassword`.
- **Removing `Default` makes the parameter mandatory**, which breaks `make deploy`; it
  passes only `VpcId` and `SubnetIds`. Satisfying the rule costs a Makefile change and a
  value every operator must supply, to protect a string that is not a credential.

What the username actually buys an attacker here is nothing. `PubliclyAccessible: false`,
`DBSecurityGroup` has **no ingress rule at all**, and the only access path is the RDS Data
API over HTTPS, which is gated by IAM rather than by database credentials. A username with
no reachable endpoint and no password is not half of anything.

The change was made anyway, because a fixed literal is a habit that transfers badly to a
template that is not a lab. The residual finding is the honest kind: a rule failing for a
reason that can be stated, rather than because nobody looked.

---

## One thing neither tool flags

`make deploy` passes `--capabilities CAPABILITY_IAM`. This template declares **zero**
`AWS::IAM::` resources, so the capability is unnecessary. It is harmless — a capability is
an acknowledgement, not a grant, and CloudFormation cannot create IAM resources that the
template does not describe — but it is a broader acknowledgement than the stack needs, and
it would stop being harmless if IAM resources were ever added without a second look. Left
in place for now and recorded here rather than silently removed, because the Makefile is
also what a reader copies.
