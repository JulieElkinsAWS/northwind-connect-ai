# Region is set here rather than in ~/.aws/config so this project never
# interferes with your other AWS profiles.
export AWS_REGION ?= us-west-2
export AWS_DEFAULT_REGION = $(AWS_REGION)

PROJECT := northwind

.PHONY: help seed clean whoami

help:
	@grep -E '^[a-z-]+:.*?##' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

whoami: ## Show the AWS account and region this project will deploy into
	@aws sts get-caller-identity --query '{Account:Account,Arn:Arn}' --output table
	@echo "Region: $(AWS_REGION)"

seed: ## Regenerate the synthetic "before" data landscape
	uv run python -m seed.generate

clean: ## Remove generated seed output
	rm -rf seed/output/*.json seed/output/policies
