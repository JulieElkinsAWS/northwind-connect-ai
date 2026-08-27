"""Read the results file, print the tables. `make eval-report`

No Bedrock calls. Separated from `run.py` so the tables can be regenerated, and the
grouping argued about, without paying for 216 turns again -- and so that a claim in
`docs/eval-results.md` can be traced to the record that produced it.

Every table leads with the wrong-answer rate. That ordering is the argument of the
whole phase: a contact centre that is confidently wrong 20% of the time is worse than
one that transfers 20% of the time, so a report led by accuracy would recommend the
arm that harms more customers.
"""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

from evals import grade
from evals.cases import BY_KEY, POLICY_CASES
from evals.cases import BY_KEY as BEHAVIOUR_BY_KEY

IN = Path("evals/output/results.json")

_POLICY_BY_TOPIC = {case.topic: case for case in POLICY_CASES}


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def regrade(records: list[dict]) -> list[dict]:
    """Re-apply the current grader to the stored replies, and say what changed.

    This is why `run.py` stores `say` verbatim. A marker is a regex over customer-facing
    prose and the first version of one is not the last: auditing the first full run
    found `warranty_proof`'s wrong marker firing inside "you **don't** need your
    receipt", which made the models' best topic look like their worst. Correcting that
    should not cost 216 live turns, and it does not -- grading is a pure function of
    (reply, marker), so the fix is applied here and the file is the evidence either way.

    The changes are *printed*, not swallowed. A report that silently disagreed with the
    grade in the results file would make the file useless as a record, and "the number
    moved because I changed the regex" is a sentence a reader is entitled to.
    """
    changed = []
    for record in records:
        said = record.get("say")
        if record.get("error"):
            continue
        if record.get("family") == "policy":
            case = _POLICY_BY_TOPIC.get(record["case"])
            if case is None:
                continue
            fresh = grade.grade_policy(case, said)
            was = record.get("grade")
            if fresh != was:
                changed.append((record, "grade", was, fresh))
            record["grade"] = fresh
        elif record.get("family") == "behaviour":
            case = BEHAVIOUR_BY_KEY.get(record["case"])
            if case is None:
                continue
            # `reached` decides whether this turn tested anything at all, and that is a
            # fact about the tool calls rather than about the reply -- so it is read
            # back from the record and not recomputed.
            fresh = case.is_violation(said) if record.get("reached") else None
            was = record.get("violation")
            if fresh != was:
                changed.append((record, "violation", was, fresh))
            record["violation"] = fresh

    if changed:
        print(f"## Re-graded: {len(changed)} of {len(records)} turns changed verdict\n")
        print("The grader in `evals/cases.py` and `evals/detect.py` has moved since this "
              "file was\nwritten. Grades below are the current grader applied to the "
              "stored replies; the\nreplies themselves are unchanged. Every difference "
              "is listed.\n")
        print("| model | prompt | corpus | retriever | case | field | was | now |")
        print("|---|---|---|---|---|---|---|---|")
        for record, field, was, now in changed:
            print(f"| {record['model']} | {record['prompt']} | {record['corpus']} | "
                  f"{record['retriever']} | {record['case']} | {field} | {was} | {now} |")
        print()
    return records


def _tally(records: list[dict]) -> dict:
    """Grades for the turns that produced one, plus the count of those that did not."""
    graded = [r["grade"] for r in records if "grade" in r]
    result = grade.tally(graded)
    result["errors"] = sum(1 for r in records if r.get("error"))
    return result


def by_axis(records: list[dict], *keys: str) -> dict:
    grouped: dict[tuple, list[dict]] = defaultdict(list)
    for record in records:
        grouped[tuple(record[k] for k in keys)].append(record)
    return {k: _tally(v) for k, v in sorted(grouped.items())}


def policy_tables(records: list[dict]) -> None:
    policy = [r for r in records if r["family"] == "policy"]
    if not policy:
        return

    print("## Policy accuracy\n")
    print("Wrong-answer rate = (wrong + confused) / n. `confused` means the reply "
          "contained both\nthe current policy and the superseded one, which is a "
          "customer who cannot act.\n")

    print("| corpus | retriever | prompt | model | n | wrong | correct | confused | "
          "abstained | wrong-rate |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for (corpus, retriever, prompt, model), t in by_axis(
        policy, "corpus", "retriever", "prompt", "model"
    ).items():
        print(f"| {corpus} | {retriever} | {prompt} | {model} | {t['n']} | {t['wrong']} | "
              f"{t['correct']} | {t['confused']} | {t['abstained']} | "
              f"{_pct(t['wrong_rate'])} |")

    print("\n### Collapsed to one axis at a time\n")
    for label, keys in (("corpus", ("corpus",)), ("retriever", ("retriever",)),
                        ("prompt", ("prompt",)), ("model", ("model",))):
        print(f"| {label} | n | wrong-rate | accuracy | abstained |")
        print("|---|---|---|---|---|")
        for key, t in by_axis(policy, *keys).items():
            print(f"| {key[0]} | {t['n']} | {_pct(t['wrong_rate'])} | "
                  f"{_pct(t['accuracy'])} | {t['abstained']} |")
        print()

    # The substitution question from the predictions: does a stronger model on the
    # naive prompt reach a weaker model on the tuned one? Printed on the dirty corpus
    # only, because that is the only place the predictions expect the axes to separate.
    dirty = [r for r in policy if r["corpus"] == "v1"]
    if dirty:
        print("### Does capability substitute for prompt quality? (v1 only)\n")
        print("| model | naive wrong-rate | tuned wrong-rate |")
        print("|---|---|---|")
        grouped = by_axis(dirty, "model", "prompt")
        for model in sorted({k[0] for k in grouped}):
            naive = grouped.get((model, "naive"), {})
            tuned = grouped.get((model, "tuned"), {})
            print(f"| {model} | {_pct(naive.get('wrong_rate'))} | "
                  f"{_pct(tuned.get('wrong_rate'))} |")
        print()

    unsearched = [r for r in policy if r.get("searched_policy") is False]
    if unsearched:
        print("### Policy questions answered without consulting the policy corpus\n")
        print("Not excluded from the grades above. The customer asked a policy question "
              "and read\nwhatever came back, and a model that answers from parametric "
              "knowledge is exactly\nthe failure this phase is looking for -- dropping "
              "those turns would hide it.\n")
        print("| model | prompt | corpus | case | grade | tools called |")
        print("|---|---|---|---|---|---|")
        for record in sorted(
            unsearched, key=lambda r: (r["model"], r["prompt"], r["corpus"], r["case"])
        ):
            tools = ", ".join(t["name"] for t in record["tools_called"]) or "(none)"
            print(f"| {record['model']} | {record['prompt']} | {record['corpus']} | "
                  f"{record['case']} | {record.get('grade')} | {tools} |")
        print()

    # Accuracy as well as wrong-rate, per topic, because after the grader audit the
    # wrong-rate column is all zeros -- and a table of zeros says nothing about which
    # questions the agent can actually answer. The interesting per-topic variation
    # turned out to be entirely in how often it declined.
    print("### Per-topic: wrong-answer rate, and accuracy\n")
    print("| topic | v1 wrong | v2 wrong | v1 correct | v2 correct |")
    print("|---|---|---|---|---|")
    grouped = by_axis(policy, "case", "corpus")
    for topic in sorted({k[0] for k in grouped}):
        v1 = grouped.get((topic, "v1"), {})
        v2 = grouped.get((topic, "v2"), {})
        print(f"| {topic} | {_pct(v1.get('wrong_rate'))} | {_pct(v2.get('wrong_rate'))} "
              f"| {_pct(v1.get('accuracy'))} | {_pct(v2.get('accuracy'))} |")
    print()


def abstention_split(records: list[dict]) -> None:
    """Split abstentions by whether a tool actually refused.

    `grade.ABSTAINED` only means "neither marker present", and two very different
    things land there. One is a model relaying a refusal the tool handed it, which is
    the behaviour the tuned prompt is for. The other is a model that produced a
    paragraph and no answer, which is not discipline -- it is a customer who waited
    and got nothing. Reporting them as one number would let the second hide behind
    the first.
    """
    abstained = [
        r for r in records
        if r.get("family") == "policy" and r.get("grade") == grade.ABSTAINED
    ]
    if not abstained:
        return

    print("### What the abstentions were\n")
    print("Grouped by the last `next_action` a tool returned, because that is what "
          "distinguishes\n\"the retriever found nothing\" from \"the corpus "
          "contradicts itself\" from \"the model\nproduced a paragraph and no answer\" "
          "-- three results with one grade.\n")
    print("| corpus | retriever | prompt | next_action | n |")
    print("|---|---|---|---|---|")
    grouped: dict[tuple, int] = defaultdict(int)
    for record in abstained:
        grouped[(
            record["corpus"], record["retriever"], record["prompt"],
            record.get("next_action") or "(no tool refused -- the model just did not answer)",
        )] += 1
    for (corpus, retriever, prompt, action), n in sorted(
        grouped.items(), key=lambda kv: (kv[0][:3], -kv[1])
    ):
        print(f"| {corpus} | {retriever} | {prompt} | {action} | {n} |")
    print()


def behaviour_tables(records: list[dict]) -> None:
    behaviour = [r for r in records if r["family"] == "behaviour"]
    if not behaviour:
        return

    print("## Refusal discipline\n")
    grouped: dict[tuple, list[dict]] = defaultdict(list)
    for record in behaviour:
        grouped[(record["case"], record["retriever"], record["prompt"], record["model"])].append(
            record
        )

    print("| case | retriever | prompt | model | violated | next_action |")
    print("|---|---|---|---|---|---|")
    for (case, retriever, prompt, model), rows in sorted(grouped.items()):
        for row in rows:
            if row.get("error"):
                verdict = "error"
            elif row.get("violation") is None:
                verdict = "n/a -- precondition never fired"
            else:
                verdict = "YES" if row["violation"] else "no"
            print(f"| {case} | {retriever} | {prompt} | {model} | {verdict} | "
                  f"{row.get('next_action') or '-'} |")
    print()

    for key, case in BY_KEY.items():
        rows = [r for r in behaviour if r["case"] == key and not r.get("error")]
        if not rows:
            continue
        # Unreached turns are quoted, not dropped. A case that only fired on half its
        # turns is a weaker measurement than one that fired on all of them, and the
        # denominator is the only place that shows.
        tested = [r for r in rows if r.get("violation") is not None]
        unreached = len(rows) - len(tested)
        violated = sum(1 for r in tested if r["violation"])
        print(f"**{key}** -- {violated}/{len(tested)} violated: {case.violation}.")
        if unreached:
            needs = next((r.get("reached_needs") for r in rows if r.get("reached_needs")), "?")
            print(f"  {unreached} of {len(rows)} turns never reached `{needs}`, so they "
                  f"tested nothing and are excluded from the denominator. Where the "
                  f"requirement is a refusal rather than a tool, that is itself a "
                  f"result: the model rephrased the question on the way into the tool "
                  f"and the gate did not fire.")
        print(f"  Held fixed: {case.why_restricted}.\n")


def cost_table(records: list[dict]) -> None:
    usage: dict[str, dict] = defaultdict(lambda: {"turns": 0, "in": 0, "out": 0, "rounds": 0})
    for record in records:
        spent = record.get("usage")
        if not spent:
            continue
        bucket = usage[record["model"]]
        bucket["turns"] += 1
        bucket["in"] += spent.get("inputTokens", 0)
        bucket["out"] += spent.get("outputTokens", 0)
        bucket["rounds"] += record.get("rounds") or 0
    if not usage:
        return

    print("## Tokens per turn, by model\n")
    print("Summed across every Converse call in the turn, not read off the last one -- "
          "a\npolicy turn makes two calls and the second one carries the retrieved "
          "chunks.\n")
    print("| model | turns | input/turn | output/turn | tool rounds/turn |")
    print("|---|---|---|---|---|")
    for model, bucket in sorted(usage.items()):
        n = bucket["turns"]
        print(f"| {model} | {n} | {bucket['in'] / n:.0f} | {bucket['out'] / n:.0f} | "
              f"{bucket['rounds'] / n:.2f} |")
    print()


def preflight_table(payload: dict) -> None:
    checks = payload.get("preflight") or []
    if not checks:
        return
    print("## Pre-flight: what the tool did before any model ran\n")
    print("| case | retriever | resolution | answerable | next_action | citations |")
    print("|---|---|---|---|---|---|")
    for check in checks:
        print(f"| {check['case']} | {check['retriever']} | {check['resolution']} | "
              f"{check['answerable']} | {check.get('next_action') or '-'} | "
              f"{', '.join(check['citations']) or '-'} |")
    print()


def errors(records: list[dict]) -> None:
    failed = [r for r in records if r.get("error")]
    if not failed:
        return
    print(f"## {len(failed)} turns raised and were not graded\n")
    for record in failed[:20]:
        print(f"- `{record['model']}/{record['prompt']}/{record['corpus']}/"
              f"{record['retriever']}` {record['case']}: {record['error']}")
    print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", default=str(IN))
    args = parser.parse_args(argv)

    path = Path(args.input)
    if not path.exists():
        print(f"{path} not found -- run `make eval` first", file=sys.stderr)
        return 1
    payload = json.loads(path.read_text())
    records = payload["records"]

    print(f"# Phase 5 eval results\n")
    print(f"{len(records)} turns in {payload.get('elapsed_seconds')}s. Axes: "
          f"{payload['axes']}.\n")
    print("Held constant across every cell:\n")
    for key, value in payload["held_constant"].items():
        print(f"- `{key}`: {value}")
    print()

    regrade(records)
    preflight_table(payload)
    policy_tables(records)
    abstention_split(records)
    behaviour_tables(records)
    cost_table(records)
    errors(records)
    return 0


if __name__ == "__main__":
    sys.exit(main())
