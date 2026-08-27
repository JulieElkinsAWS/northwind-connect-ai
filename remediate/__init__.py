"""Phase 3 remediation: build the clean estate alongside the dirty one.

Nothing in this package writes to a v1 resource. Every fix lands on a copy
(`customers_v2`, `northwind-orders-v2`, `northwind-tickets-v2`, `policies-v2/`)
so Phase 5 can run one eval against both and attribute the difference to the
data rather than to the model or the prompt.
"""
