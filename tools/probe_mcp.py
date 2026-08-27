"""Drive the MCP server over a real stdio handshake. `make mcp-probe`

`make probe` called the Phase 3.3 tools as Python functions. This spawns the
server as a subprocess and talks JSON-RPC to it, because the failure this phase
was built to prevent only exists on the protocol path: in-process, `customer_id`
came from an orchestrator that had just resolved the caller, and over MCP it comes
from whatever the model emitted.

Probe 7 is the one to read. It calls `get_order_status` for another customer's
order while passing that customer's id as the caller -- first through the server,
then directly against the Phase 3.3 function -- and shows the two different
answers.
"""

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_tools.customer import aliases_of
from agent_tools.order import get_order_status as get_order_status_direct
from load.dataapi import DataAPI
from tools.probe_tools import _pick, _scan_orders, _sql


@dataclass
class Probe:
    name: str
    expected: str
    observed: str
    passed: bool
    note: str = ""
    evidence: dict = field(default_factory=dict)


SERVER = ["uv", "run", "python", "-m", "mcp_server"]
# Generous, because the first call of the run resumes an Aurora cluster sitting at
# MinCapacity 0 and that takes tens of seconds.
TIMEOUT_SECONDS = 180.0


@asynccontextmanager
async def contact(**env: str | None) -> AsyncIterator[ClientSession]:
    """One MCP connection, which is one contact.

    The environment is the whole contact context. `NORTHWIND_CONTACT_ANI` stands
    in for the ANI a Connect contact arrives with; a connection without it is an
    unidentified contact, which is a state the server has to serve rather than a
    misconfiguration.

    Written as a generator rather than a class with `__aenter__`/`__aexit__`
    because the anyio task groups inside `stdio_client` must be entered and exited
    in the same task -- splitting them across two methods raises "attempted to exit
    cancel scope in a different task", which surfaces as an unrelated-looking
    traceback a long way from the cause.
    """
    overrides = {k: v for k, v in env.items() if v is not None}
    params = StdioServerParameters(
        command=SERVER[0], args=SERVER[1:], env={**os.environ, **overrides}
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=TIMEOUT_SECONDS) as session:
            await session.initialize()
            yield session


async def call(session: ClientSession, name: str, arguments: dict) -> tuple[dict, bool]:
    """Returns the parsed payload and whether the protocol flagged it as an error.

    Both halves matter. A refusal is a normal result with `ok: false`; an
    infrastructure fault is `isError`. Collapsing them is exactly what Rule 2
    forbids, so the probe reads them separately.
    """
    result = await session.call_tool(name, arguments)
    text = result.content[0].text if result.content else "{}"
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = {"raw": text}
    return payload, bool(result.is_error)


def fixtures(db: DataAPI) -> dict:
    """A merged caller with a verifiable phone, and a second customer to try to read."""
    orders = _scan_orders()
    per_customer: dict[str, list[dict]] = {}
    for order in orders:
        per_customer.setdefault(order["customer_id"], []).append(order)

    merged = _sql(
        db,
        "SELECT canonical_customer_id FROM customers_v2"
        " WHERE customer_id <> canonical_customer_id ORDER BY canonical_customer_id",
    )

    # Wanted: the merged identity whose history is split most unevenly across its
    # aliases, because that is the case a canonical-id-only read gets most wrong.
    # Taking the first match instead would usually find a 1-and-1 split, which
    # demonstrates the fan-out runs without demonstrating why it matters.
    candidates = []
    for pair in merged:
        canonical = pair["canonical_customer_id"]
        ids = aliases_of(canonical, db)
        phones = _sql(
            db,
            "SELECT phone_e164 FROM customers_v2 WHERE canonical_customer_id = "
            f"'{canonical}' AND phone_e164 IS NOT NULL",
        )
        if not phones or len(ids) < 2:
            continue
        orders_by_alias = {i: per_customer.get(i, []) for i in ids}
        if sum(1 for v in orders_by_alias.values() if v) < 2:
            continue
        candidates.append(
            {
                "canonical": canonical,
                "aliases": ids,
                "ani": phones[0]["phone_e164"],
                "orders": [o for v in orders_by_alias.values() for o in v],
                "on_canonical": len(orders_by_alias.get(canonical, [])),
            }
        )
    candidates.sort(key=lambda c: len(c["orders"]), reverse=True)
    caller = _pick(candidates, "merged customer with orders under both ids")

    known = {r["customer_id"] for r in _sql(db, "SELECT customer_id FROM customers_v2")}
    victim_order = _pick(
        [
            o
            for o in orders
            if o["customer_id"] in known and o["customer_id"] not in caller["aliases"]
        ],
        "an order belonging to a different customer",
    )
    own_order = _pick(caller["orders"], "an order belonging to the caller")
    return {"caller": caller, "victim_order": victim_order, "own_order": own_order}


async def run() -> list[Probe]:
    db = DataAPI()
    fx = fixtures(db)
    caller, victim_order, own_order = fx["caller"], fx["victim_order"], fx["own_order"]
    probes: list[Probe] = []

    # -- the advertised surface, and the contact that has no identity -----

    async with contact(NORTHWIND_CONTACT_ANI=None, NORTHWIND_CHANNEL="chat") as anon:
        listed = await anon.list_tools()
        schemas = {t.name: t.input_schema for t in listed.tools}
        leaked = sorted(
            f"{name}.{field}"
            for name, schema in schemas.items()
            for field in ("customer_id", "phone", "email")
            if field in schema.get("properties", {})
        )
        probes.append(
            Probe(
                "surface/no-identity-fields",
                "7 tools, no customer_id/phone/email in any schema",
                f"{len(listed.tools)} tools, leaked={leaked or 'none'}",
                len(listed.tools) == 7 and not leaked,
                note="a field the model cannot express cannot be spoofed on any path",
            )
        )

        verify = sorted(schemas["lookup_customer"].get("properties", {}))
        probes.append(
            Probe(
                "surface/verify-relay-only",
                "lookup_customer exposes only verify_field and verify_value",
                str(verify),
                verify == ["verify_field", "verify_value"],
                note="the model relays one answer; the comparison happens server-side",
            )
        )

        payload, is_error = await call(anon, "list_orders", {})
        probes.append(
            Probe(
                "gate/before-identity",
                "refused as a business outcome, not an isError",
                f"ok={payload.get('ok')}, next_action={payload.get('next_action')}, "
                f"isError={is_error}",
                payload.get("ok") is False and not is_error,
                note="the model has to be able to act on a refusal",
            )
        )

        # Schema-valid on purpose. Called with no arguments this is rejected by
        # protocol validation and never reaches the gate, which would test the
        # SDK rather than the server.
        payload, is_error = await call(
            anon,
            "request_return_authorization",
            {"order_id": own_order["order_id"], "reason": "arrived damaged"},
        )
        probes.append(
            Probe(
                "gate/write-before-identity",
                "the write tool is refused before identity, and writes nothing",
                f"ok={payload.get('ok')}, next_action={payload.get('next_action')}",
                payload.get("ok") is False and not is_error,
                note="the only tool here that mutates state is the one behind the strictest gate",
            )
        )

        payload, _ = await call(anon, "lookup_customer", {})
        probes.append(
            Probe(
                "gate/no-verified-selector",
                "NO_SELECTOR and a human transfer, not NOT_FOUND",
                f"{payload.get('resolution')}, {payload.get('next_action')}",
                payload.get("resolution") == "NO_SELECTOR"
                and payload.get("next_action") == "offer_transfer_to_a_human_agent",
                note="the caller is not missing from the database; the channel gave us nothing",
            )
        )

        payload, is_error = await call(
            anon, "search_policy", {"question": "what is the returns window"}
        )
        probes.append(
            Probe(
                "policy/needs-no-identity",
                "answerable without an identified contact",
                f"answerable={payload.get('answerable')}, isError={is_error}",
                payload.get("answerable") is True and not is_error,
            )
        )

    # -- an identified contact -------------------------------------------

    async with contact(NORTHWIND_CONTACT_ANI=caller["ani"], NORTHWIND_CHANNEL="chat") as known:
        payload, _ = await call(known, "lookup_customer", {})
        probes.append(
            Probe(
                "identity/from-channel-selector",
                "RESOLVED from the ANI, collapsed from duplicates",
                f"{payload.get('resolution')}, {payload.get('detail')}",
                payload.get("identity_resolved") is True
                and "collapsed from" in str(payload.get("detail")),
            )
        )

        payload, _ = await call(known, "list_orders", {"limit": 25})
        searched = payload.get("searched_customer_ids", [])
        probes.append(
            Probe(
                "orders/alias-fanout-over-mcp",
                "reads every alias the merge left behind",
                f"{payload.get('total_found')} orders across {len(searched)} ids; "
                f"{caller['on_canonical']} on the canonical id alone",
                len(searched) == len(caller["aliases"]) and payload.get("total_found", 0) > 0,
                note=(
                    "the DynamoDB GSI knows nothing about the Aurora merge, so a "
                    "single-id read here would return a partial history and report success"
                ),
                evidence={"searched_customer_ids": searched},
            )
        )

        # The probe this phase exists for.
        spoofed = {"order_id": victim_order["order_id"], "customer_id": victim_order["customer_id"]}
        payload, _ = await call(known, "get_order_status", spoofed)
        direct = get_order_status_direct(
            victim_order["order_id"], customer_id=victim_order["customer_id"], db=db
        )
        probes.append(
            Probe(
                "spoof/foreign-customer-id",
                "server refuses; the same arguments authorize in-process",
                f"mcp authorized={payload.get('authorized')}, "
                f"direct authorized={direct.get('authorized')}",
                payload.get("authorized") is not True and direct.get("authorized") is True,
                note=(
                    "not a bug in the Phase 3.3 check -- it verifies the order belongs "
                    "to the named customer, which is only the right question when "
                    "customer_id is trustworthy"
                ),
                evidence={"mcp_detail": payload.get("detail")},
            )
        )

        payload, _ = await call(known, "get_order_status", {"order_id": own_order["order_id"]})
        probes.append(
            Probe(
                "orders/own-order-with-no-customer-id",
                "authorized from session state with no id in the call",
                f"authorized={payload.get('authorized')}, "
                f"tracking={payload.get('order', {}).get('tracking_status')}",
                payload.get("authorized") is True,
            )
        )

        payload, _ = await call(known, "get_customer_360", {})
        probes.append(
            Probe(
                "composite/no-arguments-needed",
                "resolves from the session and names its gaps",
                f"resolved={payload.get('identity_resolved')}, "
                f"{len(payload.get('known_gaps', []))} known_gaps",
                payload.get("identity_resolved") is True,
                evidence={"known_gaps": payload.get("known_gaps", [])},
            )
        )

        payload, is_error = await call(known, "get_order_status", {})
        probes.append(
            Probe(
                "arguments/schema-violation-never-reaches-the-tool",
                "rejected by protocol validation before dispatch",
                f"isError={is_error}, reached_tool={'order' in payload}",
                is_error is True and "order" not in payload,
                note=(
                    "the schema the server advertised is the schema it validates; "
                    "isError here means 'you called this wrong', which is a different "
                    "isError from the fault probe below and is distinguishable by "
                    "never having reached the tool"
                ),
            )
        )

        first, _ = await call(
            known,
            "request_return_authorization",
            {"order_id": own_order["order_id"], "reason": "arrived damaged"},
        )
        second, _ = await call(
            known,
            "request_return_authorization",
            {"order_id": own_order["order_id"], "reason": "arrived damaged"},
        )
        probes.append(
            Probe(
                "write/idempotent-over-mcp",
                "one request id, second call suppressed, neither approves",
                f"same request_id={first.get('request_id') == second.get('request_id')}, "
                f"second duplicate={second.get('duplicate_suppressed')}, "
                f"granted={first.get('granted')}/{second.get('granted')}",
                first.get("request_id") == second.get("request_id")
                and second.get("duplicate_suppressed") is True
                and not first.get("granted")
                and not second.get("granted"),
                note=(
                    "deliberately does not assert the first call was fresh -- rerunning "
                    "this probe sees the previous run's request and suppresses it, which "
                    "is the behaviour under test, not a failure of it"
                ),
                evidence={"request_id": first.get("request_id"), "detail": second.get("detail")},
            )
        )

    # -- an infrastructure fault must not look like an empty result -------

    async with contact(
        NORTHWIND_CONTACT_ANI=caller["ani"],
        NORTHWIND_ORDERS_TABLE_V2="northwind-orders-v2-does-not-exist",
    ) as broken:
        # Identify first, or the gate refuses before DynamoDB is ever touched and
        # the probe passes for the wrong reason. Aurora is healthy in this
        # connection; only the orders table is missing.
        await call(broken, "lookup_customer", {})
        payload, is_error = await call(broken, "list_orders", {"limit": 5})
        probes.append(
            Probe(
                "faults/infrastructure-is-iserror",
                "isError, not an empty orders list",
                f"isError={is_error}, orders={payload.get('orders', 'absent')}",
                is_error is True and "orders" not in payload,
                note=(
                    "Rule 2 across the protocol boundary: a missing table reaches the "
                    "model as a fault, not as a customer with no orders"
                ),
            )
        )

    return probes


def report(probes: list[Probe]) -> int:
    width = max(len(p.name) for p in probes)
    for probe in probes:
        print(f"{probe.name:<{width}}  {probe.observed:<62}  {'ok' if probe.passed else 'FAILED'}")
        if probe.note:
            print(f"{'':<{width}}  -> {probe.note}")
        if not probe.passed:
            print(f"{'':<{width}}  -> expected: {probe.expected}")
        for key, value in probe.evidence.items():
            print(f"{'':<{width}}     {key}: {value}")

    passed = sum(1 for p in probes if p.passed)
    print(f"\n{passed}/{len(probes)} probes behaved as contracted")
    return 0 if passed == len(probes) else 1


if __name__ == "__main__":
    sys.exit(report(asyncio.run(run())))
