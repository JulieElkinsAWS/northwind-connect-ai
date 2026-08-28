# Region is set here rather than in ~/.aws/config so this project never
# interferes with your other AWS profiles.
export AWS_REGION ?= us-west-2
export AWS_DEFAULT_REGION = $(AWS_REGION)

STACK   := northwind-data
VPC_ID  ?= vpc-0123456789abcdef0
SUBNETS ?= subnet-0a1b2c3d4e5f67890\,subnet-09876543210fedcba

.PHONY: help seed clean whoami deploy env load remediate verify probe mcp mcp-probe kb kb-status kb-probe kb-teardown connect connect-status connect-probe connect-teardown test status teardown cost eval eval-dry eval-report eval-recheck

help:
	@grep -E '^[a-z-]+:.*?##' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-10s\033[0m %s\n", $$1, $$2}'

whoami: ## Show the AWS account and region this project deploys into
	@aws sts get-caller-identity --query '{Account:Account,Arn:Arn}' --output table
	@echo "Region: $(AWS_REGION)"

seed: ## Regenerate the synthetic "before" data landscape (local only)
	uv run python -m seed.generate

deploy: ## Create/update the data estate stack (DynamoDB, Aurora, S3)
	aws cloudformation deploy \
	  --stack-name $(STACK) \
	  --template-file infra/data-estate.yaml \
	  --parameter-overrides VpcId=$(VPC_ID) SubnetIds=$(SUBNETS) \
	  --capabilities CAPABILITY_IAM \
	  --tags project=northwind-connect-ai purpose=lab

env: ## Refresh .env from the stack outputs
	uv run python -m load.stack

load: env ## Load the seed data into the live estate
	uv run python -m load.main

test: ## Unit-test the normalizers (no AWS calls)
	uv run --with pytest python -m pytest tests/ -q

remediate: test ## Build the clean estate from the dirty one. Never writes to v1.
	uv run python -m remediate.main

verify: ## Re-run the probes against v2 and show what each fix actually moved
	uv run python -m tools.verify

probe: test ## Exercise the tool layer's fail-closed paths against the live estate
	uv run python -m tools.probe_tools

mcp: ## Run the stdio MCP server in the foreground (for an MCP client to spawn)
	uv run python -m mcp_server

mcp-probe: test ## Drive the MCP server over a real stdio handshake
	uv run python -m tools.probe_mcp

kb: ## Build both Bedrock knowledge bases on Aurora pgvector and ingest both corpora
	uv run python -m kb.main

kb-status: ## Show both knowledge bases, their data sources and their row counts
	uv run python -m kb.status

kb-probe: ## Run search_policy against both knowledge bases and show the deltas
	uv run python -m tools.probe_kb

kb-teardown: ## Delete the knowledge bases, the vector tables and the service role
	uv run python -m kb.main --teardown

connect: ## Build the contact centre: instance, Lex bot, flow, three Lambdas
	uv run python -m connect.main

connect-status: ## What is deployed, read from AWS: timeouts, logging, who can start a chat
	uv run python -m connect.status

connect-probe: test ## Drive a real chat end to end and time it against the 8-second budget
	uv run python -m tools.probe_connect

connect-teardown: ## Delete the flow, bot, Lambdas and roles. The instance stays.
	uv run python -m connect.main --teardown

# Depends on `test` because the grader is sixteen regexes and the whole phase's claim
# rests on them. Running the grid with a marker that has stopped discriminating spends
# 216 Bedrock turns to produce a table of abstentions that looks like caution.
eval: test ## Run the 24-cell grid against live Bedrock and write evals/output/results.json
	uv run python -m evals.run

eval-dry: ## Pre-flight the behaviour cases and list the work. Calls no model.
	uv run python -m evals.run --dry-run

eval-report: ## Re-render the tables from the results file. No Bedrock calls.
	uv run python -m evals.report

# The 12 turns `docs/eval-results.md` scopes as the minimum honest repair after Phase 6
# changed what `search_policy` returns on the `kb` arm. Writes to its own file: the
# 216-turn `results.json` is the record of what three models said on 2026-08-26, and
# overwriting part of it with turns from a different code version would produce a file
# that is neither run.
eval-recheck: test ## Re-run only unanswerable_invents_a_policy (12 turns) into a separate results file
	uv run python -m evals.run --cases unanswerable_invents_a_policy \
		--out evals/output/results-recheck.json

status: ## Stack status and Aurora capacity (is it paused?)
	@aws cloudformation describe-stacks --stack-name $(STACK) \
	  --query 'Stacks[0].StackStatus' --output text
	@aws rds describe-db-clusters --db-cluster-identifier northwind-customers \
	  --query 'DBClusters[0].{Status:Status,Min:ServerlessV2ScalingConfiguration.MinCapacity,Max:ServerlessV2ScalingConfiguration.MaxCapacity,Capacity:Capacity}' \
	  --output table 2>/dev/null || true

# Read this number with two caveats, both of which cost me an hour of false comfort.
#
# It LAGS. Cost Explorer settles 24-48h behind, so a grid you ran this morning shows up
# as pennies of Bedrock and an Aurora cluster you created yesterday may show up as
# nothing at all. Right after `make eval` this table understates the run by most of its
# eventual cost. Do not read a small number here as "that was cheap" -- read it as
# "ask again in two days".
#
# It is ACCOUNT-WIDE, not project-wide. Anything else living in the same account is in
# here too, so GuardDuty, CloudTrail and Glacier lines are not this project's doing.
#
# `date -v` is BSD/macOS. On Linux use `date -d "$(date +%Y-%m-01)"` instead.
cost: ## Month-to-date spend for this account. Lags 24-48h -- see the comment above.
	@aws ce get-cost-and-usage --time-period Start=$$(date -v1d +%Y-%m-%d),End=$$(date -v+1d +%Y-%m-%d) \
	  --granularity MONTHLY --metrics UnblendedCost \
	  --group-by Type=DIMENSION,Key=SERVICE \
	  --query 'reverse(sort_by(ResultsByTime[0].Groups[?to_number(Metrics.UnblendedCost.Amount) > `0`], &to_number(Metrics.UnblendedCost.Amount)))[].{Service:Keys[0],USD:Metrics.UnblendedCost.Amount}' \
	  --output table 2>/dev/null || echo "Cost Explorer not enabled or no data yet"

# Run `make kb-teardown` BEFORE this. The pgvector tables live inside the Aurora
# cluster, so deleting the stack first orphans both knowledge bases with no vector
# store left to clean up.
#
# `aws s3 rm --recursive` was not enough and that is why this target is now eight lines
# instead of one. The policy bucket is versioned, so `rm` removes current versions and
# leaves every noncurrent version and delete marker in place. The bucket is then still
# not empty, S3 answers the stack's delete with a 409, and the stack lands in
# DELETE_FAILED -- at the *last* resource, after Aurora and all six tables are already
# gone. So the expensive things are destroyed, the cheap one survives, and the stack is
# in a state that needs manual repair. Found exactly that way: 212 noncurrent versions
# and 136 delete markers left standing.
teardown: ## Delete all AWS resources. Purges S3 object versions first.
	@BUCKET=$$(aws cloudformation describe-stacks --stack-name $(STACK) \
	  --query "Stacks[0].Outputs[?OutputKey=='PolicyBucket'].OutputValue" --output text); \
	if [ -n "$$BUCKET" ] && [ "$$BUCKET" != "None" ]; then \
	  echo "emptying $$BUCKET, versions and delete markers included"; \
	  for KEY in Versions DeleteMarkers; do \
	    while :; do \
	      PAYLOAD=$$(aws s3api list-object-versions --bucket "$$BUCKET" --max-items 500 \
	        --query "{Objects: $$KEY[].{Key:Key,VersionId:VersionId}}" --output json); \
	      N=$$(printf '%s' "$$PAYLOAD" | python3 -c "import json,sys; print(len(json.load(sys.stdin).get('Objects') or []))"); \
	      [ "$$N" -eq 0 ] && break; \
	      aws s3api delete-objects --bucket "$$BUCKET" --delete "$$PAYLOAD" >/dev/null; \
	      echo "  removed $$N $$KEY"; \
	    done; \
	  done; \
	fi
	aws cloudformation delete-stack --stack-name $(STACK)
	aws cloudformation wait stack-delete-complete --stack-name $(STACK)
	@echo "torn down"

clean: ## Remove local generated seed output
	rm -rf seed/output/*.json seed/output/policies
