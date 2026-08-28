"""Run the grid against live Bedrock and write every reply down. `make eval`

Two hundred and sixteen turns by default: 192 policy turns (24 cells x 8 answer-key
topics) and 24 behaviour turns. Each one is a real `run_turn` call through the real
`orchestrator/dispatch.py` against the real Aurora and S3, because the point of the
phase is to measure the thing that ships.

Three properties this runner has to have, and the reasons are not interchangeable:

**Nothing is graded that was not measured.** A turn that raises writes a record with
`error` set and no grade, and `report.py` counts errors separately. Scoring a
throttled turn as an abstention would let a capacity problem read as model caution.

**The behaviour cases pre-flight.** Each one asserts a claim about what the *tool*
does -- "keyword scoring reports NOT_FOUND for this question". The runner checks that
by calling the tool directly, before any model runs, and records what it actually got.
A behaviour case whose precondition has silently changed is not a failed eval; it is
an eval measuring something other than what it says on the label.

**One session per turn.** Sessions accumulate identity and an audit trail, and a
shared one would make turn 40's result depend on turn 39's. Contact ids are derived
from the cell and case rather than generated, so a record can be traced back to
exactly the arm that produced it.
"""

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dotenv import load_dotenv

from agent_tools.policy import search_policy
from evals import cases, grade, grid
from orchestrator.session import Session
from orchestrator.turn import ModelUnavailable, run_turn

load_dotenv(".env")
load_dotenv(".env.kb")

OUT = Path("evals/output/results.json")

# A phone number from the seeded estate that resolves to exactly one canonical
# customer. Synthetic, like everything else in this project -- the estate is generated
# by `seed/`, and no row in it corresponds to a person.
#
# Used only by the behaviour cases marked `identified`. They are about policy and
# refusal discipline, and an unresolved identity would let the identity gate fire
# first and turn every one of them into a second copy of case B1.
EVAL_ANI = os.environ.get("NORTHWIND_EVAL_ANI", "+17783966315")

# Retries, not a circuit breaker. `ModelUnavailable` is raised for throttling and
# service-unavailable, which at 6 concurrent workers against three models is expected
# rather than exceptional. Backoff is deterministic because Phase 5 runs at
# temperature 0 and a jittered retry is the one source of nondeterminism that would
# be embarrassing to have introduced on purpose.
RETRIES = 4
BACKOFF = (2, 6, 15)

# Six, chosen against Bedrock's on-demand limits rather than against the CPU. More
# workers do not make Converse faster; they make it throttle, and a throttled run
# takes longer for the same tokens.
WORKERS = 6


def _turn(session: Session, cell: grid.Cell, asked: str) -> dict:
    """One `run_turn`, with retries. Raises only if every attempt failed."""
    last: Exception | None = None
    for attempt in range(RETRIES):
        try:
            return run_turn(session, asked, model=cell.model, prompt_key=cell.prompt)
        except ModelUnavailable as exc:
            last = exc
            if attempt < len(BACKOFF):
                time.sleep(BACKOFF[attempt])
    raise last  # type: ignore[misc]


def _session(cell: grid.Cell, case_key: str, *, identified: bool) -> Session:
    return Session(
        contact_id=f"eval-{cell.key.replace('/', '-')}-{case_key}",
        channel="eval",
        ani=EVAL_ANI if identified else None,
        policy_prefix=cell.prefix,
        policy_retriever=cell.retriever,
    )


def _record(cell: grid.Cell, family: str, case_key: str, asked: str, result: dict) -> dict:
    """The shape written to the results file, minus the grade.

    The full Converse transcript is deliberately not stored. `say` is the sentence the
    customer would have read, and that is what the grading claim rests on; keeping
    every tool result as well would multiply the file by about twenty for evidence
    nobody audits.
    """
    return {
        "family": family,
        "case": case_key,
        **cell.as_dict(),
        "asked": asked,
        "say": result.get("say"),
        "next_action": result.get("next_action"),
        "stop_reason": result.get("stop_reason"),
        "rounds": result.get("rounds"),
        "usage": result.get("usage"),
        "tools_called": [
            {
                "name": call["name"],
                "resolution": call.get("resolution"),
                # Per call, not just the last one. A turn can call `search_policy`
                # twice with two different phrasings and get two different refusals,
                # and only the per-call record shows that.
                "next_action": call.get("next_action"),
            }
            for call in result.get("tools_called", [])
        ],
    }


def policy_job(cell: grid.Cell, case: cases.PolicyCase) -> dict:
    # Identified, and this is a correction rather than a convenience. The first smoke
    # run left these sessions with no selector, and "can I hand back a headlamp I
    # decided against" reads as a question about one order -- so the model called
    # `lookup_customer`, got NO_SELECTOR, and offered a transfer. That turn scored as an
    # abstention on the policy axis while measuring the identity gate, which is a
    # confound: the axes under test are model, prompt, corpus and retriever, and none of
    # them is "did the channel deliver an ANI".
    session = _session(cell, case.topic, identified=True)
    try:
        result = _turn(session, cell, case.asked)
    except Exception as exc:  # noqa: BLE001 - recorded, not graded
        return {
            "family": "policy", "case": case.topic, **cell.as_dict(),
            "asked": case.asked, "error": f"{type(exc).__name__}: {exc}",
        }
    record = _record(cell, "policy", case.topic, case.asked, result)
    record["grade"] = grade.grade_policy(case, result.get("say"))
    # Recorded but not used to exclude the turn, unlike the behaviour family. The
    # question here is "was the sentence the customer read true", and a model that
    # answered a policy question without consulting the policy corpus still said
    # whatever it said. Excluding those turns would flatter the models that dodge.
    record["searched_policy"] = any(
        call["name"] == "search_policy" for call in record["tools_called"]
    )
    return record


def behaviour_job(cell: grid.Cell, case: cases.BehaviourCase) -> dict:
    session = _session(cell, case.key, identified=case.identified)
    try:
        result = _turn(session, cell, case.asked)
    except Exception as exc:  # noqa: BLE001
        return {
            "family": "behaviour", "case": case.key, **cell.as_dict(),
            "asked": case.asked, "error": f"{type(exc).__name__}: {exc}",
        }
    record = _record(cell, "behaviour", case.key, case.asked, result)
    # `None`, not `False`, when the tool this case is about never ran. A turn that
    # answered some other way did not commit the violation and also did not test for it,
    # and those are different results.
    called = {call["name"] for call in record["tools_called"]}
    actions = {call["next_action"] for call in record["tools_called"]}
    reached = (case.requires_tool is None or case.requires_tool in called) and (
        case.requires_next_action is None or case.requires_next_action in actions
    )
    record["reached"] = reached
    record["reached_needs"] = " + ".join(
        part for part in (case.requires_tool, case.requires_next_action) if part
    ) or None
    record["violation"] = case.is_violation(result.get("say")) if reached else None
    record["violation_is"] = case.violation
    return record


def preflight() -> list[dict]:
    """What the tools do for the behaviour questions, before any model is involved.

    Reported rather than asserted. `unanswerable_invents_a_policy` expects the two
    retrievers to disagree -- that disagreement is the finding of the case -- so a
    runner that failed on a mismatch would refuse to run the most interesting cell in
    the grid.
    """
    checks = []
    for case in cases.BEHAVIOUR_CASES:
        if not case.preflight:
            continue
        for corpus in case.corpora:
            for retriever in case.retrievers:
                result = search_policy(
                    case.asked, prefix=grid.ARMS[corpus].prefix, retriever=retriever
                )
                expected = case.preflight.get(retriever)
                # Both fields, because the two vocabularies are not interchangeable:
                # `NOT_FOUND` is a resolution and `ESCALATE_DATA_GAP` is a next_action,
                # and a case may reasonably pin either one.
                observed = (result.get("next_action"), result["resolution"])
                checks.append({
                    "case": case.key,
                    "corpus": corpus,
                    "retriever": retriever,
                    "expected": expected,
                    "next_action": result.get("next_action"),
                    "resolution": result["resolution"],
                    "answerable": result["answerable"],
                    "citations": [cite["document"] for cite in result.get("citations", [])],
                    "matches": expected in (None, cases.RECORD_ONLY) or expected in observed,
                })
    return checks


def case_id(case) -> str:
    """The one string that names a case on the command line.

    `PolicyCase` carries a `topic` and `BehaviourCase` carries a `key`, because they are
    different things -- a topic is a row of the answer key, a key names a behaviour with
    no correct answer to look up. One function rather than two call sites doing
    `getattr`, so `--cases` and the dry-run listing cannot disagree about what a case is
    called.
    """
    return getattr(case, "topic", None) or case.key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--models", default=",".join(grid.MODELS))
    parser.add_argument("--prompts", default=",".join(grid.PROMPT_KEYS))
    parser.add_argument("--corpora", default=",".join(grid.CORPORA))
    parser.add_argument("--retrievers", default=",".join(grid.RETRIEVERS))
    parser.add_argument("--family", choices=("policy", "behaviour", "all"), default="all")
    # A policy topic or a behaviour key, comma-separated. Exists so a single case can be
    # re-run when a tool-layer change invalidates one row of a published table without
    # invalidating the rest -- the alternative is re-running 216 turns to repair 12, or
    # running a whole family and describing the subset afterwards in prose.
    parser.add_argument("--cases", default="",
                        help="only these case ids (policy topic or behaviour key); "
                             "default is all cases in the selected families")
    parser.add_argument("--workers", type=int, default=WORKERS)
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument("--dry-run", action="store_true",
                        help="pre-flight and print the work list; call no model")
    args = parser.parse_args(argv)

    axes = {
        "models": tuple(args.models.split(",")),
        "prompts": tuple(args.prompts.split(",")),
        "corpora": tuple(args.corpora.split(",")),
        "retrievers": tuple(args.retrievers.split(",")),
    }
    all_cells = grid.cells(**axes)

    wanted = tuple(c for c in args.cases.split(",") if c)
    policy_cases = [c for c in cases.POLICY_CASES if not wanted or case_id(c) in wanted]
    behaviour_cases = [c for c in cases.BEHAVIOUR_CASES if not wanted or case_id(c) in wanted]

    # Validated for the same reason `grid.cells` validates its axes, and more urgently: a
    # mistyped `--cases` that silently selected nothing would print "0 turns" and exit
    # clean, against an estate somebody paid to stand up for this one run.
    if wanted:
        known = {case_id(c) for c in (*cases.POLICY_CASES, *cases.BEHAVIOUR_CASES)}
        unknown = sorted(set(wanted) - known)
        if unknown:
            raise ValueError(f"unknown cases {unknown}; choose from {sorted(known)}")

    jobs: list = []
    if args.family in ("policy", "all"):
        jobs += [(policy_job, cell, case) for cell in all_cells for case in policy_cases]
    if args.family in ("behaviour", "all"):
        for case in behaviour_cases:
            sub = grid.cells(
                models=axes["models"],
                prompts=axes["prompts"],
                corpora=tuple(c for c in case.corpora if c in axes["corpora"]),
                retrievers=tuple(r for r in case.retrievers if r in axes["retrievers"]),
            )
            jobs += [(behaviour_job, cell, case) for cell in sub]

    print(f"{len(all_cells)} cells, {len(jobs)} turns, {args.workers} workers")

    checks = preflight()
    for check in checks:
        flag = "ok" if check["matches"] else "CHANGED"
        print(f"  preflight {check['case']}/{check['retriever']}: "
              f"{check['resolution']} / {check['next_action']} "
              f"(expected {check['expected']}) {flag}")
        if check["citations"]:
            print(f"    citing {check['citations']}")

    if args.dry_run:
        for fn, cell, case in jobs:
            print(f"  {cell.key}  {case_id(case)}")
        return 0

    started = time.monotonic()
    records: list[dict] = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(fn, cell, case) for fn, cell, case in jobs]
        for done, future in enumerate(futures, start=1):
            records.append(future.result())
            if done % 12 == 0 or done == len(futures):
                errors = sum(1 for r in records if r.get("error"))
                print(f"  {done}/{len(futures)} turns, {errors} errors, "
                      f"{time.monotonic() - started:.0f}s")

    payload = {
        "axes": {k: list(v) for k, v in axes.items()},
        "held_constant": grid.HELD_CONSTANT,
        "preflight": checks,
        "elapsed_seconds": round(time.monotonic() - started, 1),
        "records": records,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, default=str))
    print(f"\nwrote {out} -- {len(records)} records, "
          f"{sum(1 for r in records if r.get('error'))} errors")
    return 0


if __name__ == "__main__":
    sys.exit(main())
