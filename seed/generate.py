"""Generate the Northwind Outdoors "before" data landscape.

Run:  uv run python -m seed.generate

Writes to seed/output/. Deterministic: same seed in, same bytes out, so the
Phase 5 eval harness can attribute accuracy changes to remediation rather than
to a different roll of the dice.
"""

import json
import random
import shutil
from pathlib import Path

from faker import Faker

from seed import config
from seed.generators import customers as customers_gen
from seed.generators import orders as orders_gen
from seed.generators import policies as policies_gen
from seed.generators import tickets as tickets_gen
from seed.ledger import Ledger


def _write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, indent=2, default=str) + "\n")
    print(f"  wrote {path}")


def main() -> None:
    rng = random.Random(config.RANDOM_SEED)
    fake = Faker("en_US")
    Faker.seed(config.RANDOM_SEED)
    ledger = Ledger()

    out = Path(config.OUTPUT_DIR)
    policies_dir = Path(config.POLICY_DIR)
    if policies_dir.exists():
        shutil.rmtree(policies_dir)
    policies_dir.mkdir(parents=True, exist_ok=True)

    print("Generating Northwind Outdoors data landscape...")
    print(f"  reference date: {config.REFERENCE_DATE}  seed: {config.RANDOM_SEED}\n")

    customers = customers_gen.generate(fake, rng, ledger)
    orders = orders_gen.generate(fake, rng, ledger, customers)
    tickets = tickets_gen.generate(fake, rng, ledger, orders)
    docs, answer_key = policies_gen.generate(rng, ledger)

    _write_json(out / "customers.json", customers)
    _write_json(out / "orders.json", orders)
    _write_json(out / "tickets.json", tickets)
    _write_json(out / "policies_answer_key.json", answer_key)
    _write_json(out / "defect_ledger.json", ledger.to_dict())

    for name, body in docs.items():
        (policies_dir / name).write_text(body)
    print(f"  wrote {len(docs)} policy docs to {policies_dir}/")

    print("\n--- Record counts ---")
    print(f"  customers : {len(customers):>5}")
    print(f"  orders    : {len(orders):>5}")
    print(f"  tickets   : {len(tickets):>5}")
    print(f"  policies  : {len(docs):>5}")

    print("\n--- Injected defects by type ---")
    for defect_type, count in ledger.summary().items():
        print(f"  {defect_type:<24} {count:>5}")

    print("\n--- By system ---")
    for system, count in ledger.by_system().items():
        print(f"  {system:<24} {count:>5}")

    print(f"\n  TOTAL DEFECTS: {len(ledger.defects)}")
    print("\nNext: Phase 2 — score this landscape in docs/data-readiness-assessment.md")


if __name__ == "__main__":
    main()
