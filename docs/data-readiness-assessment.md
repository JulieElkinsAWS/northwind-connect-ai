# Northwind Outdoors — AI Data Readiness Assessment

**Author:** _(you)_
**Date:** 2026-08-27
**Systems in scope:** Aurora Postgres `customers` · DynamoDB `northwind-orders` · DynamoDB `northwind-tickets` · S3 `northwind-policies-111122223333-us-west-2`
**Target workload:** Amazon Connect AI agents — self-service order status and returns, answer recommendations for live agents, RAG over policy docs, A2A handoff to a billing agent.

---

<!--
YOUR DRAFT GOES HERE.

Deliberately left blank. Structure, dimensions, and severity scale are yours to
decide — inventing them is part of the exercise, and a template from me would
just be a form to fill in.

Profile the LIVE systems, not seed/output/*.json:
    uv run python -m tools.query tables
    uv run python -m tools.query sql "..."
    uv run python -m tools.query scan orders --limit 5
    uv run python -m tools.query s3-ls

Do not read seed/output/defect_ledger.json until you are done. That is the
answer key and it is what you will be graded against.
-->
