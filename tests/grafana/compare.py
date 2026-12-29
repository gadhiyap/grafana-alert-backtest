"""Check this tool against Grafana itself.

Grafana has an experimental backtest API that runs a rule through its real alerting engine.
This script sends the same rules to both, over the same random metrics, and compares every
state change of every alert instance: which one, when, and to what.

    python3 tests/grafana/compare.py

It needs Docker. It starts its own Prometheus and Grafana and removes them at the end.

Recovery thresholds are not in here. Grafana reads the alerts that are already firing once per
backtest instead of once per evaluation, so its backtest ignores them. live.py covers those.
"""

import json
import pathlib
import random
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))

from grafana_alert_backtest.plan import Rule, Step, parse_duration  # noqa: E402
from grafana_alert_backtest.prometheus import Prometheus  # noqa: E402
from grafana_alert_backtest.replay import Evaluator, evaluation_times  # noqa: E402
from grafana_alert_backtest.state import StateMachine  # noqa: E402

START = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp())
HOURS = 14
FROM, TO = START + 2 * 3600, START + HOURS * 3600
STATES = {"Normal": "normal", "Pending": "pending", "Alerting": "alerting", "Recovering": "recovering"}


# --- random metrics ---------------------------------------------------------


def write_metrics(file):
    """Series that jump around, vanish, come back, and are sometimes NaN."""
    random.seed(7)
    end = START + HOURS * 3600

    def samples(gap_chance, nan_chance):
        level, gap = 50.0, 0
        for time in range(START, end + 1, 30):
            level = min(100.0, max(0.0, level + random.uniform(-9, 9)))
            if gap == 0 and random.random() < gap_chance:
                gap = random.randint(5, 40)
            if gap:
                gap -= 1
                continue
            yield time, "NaN" if random.random() < nan_chance else round(level, 2)

    file.write("# TYPE load gauge\n")
    for pod in "abcd":
        for time, value in samples(0.004, 0.02):
            file.write(f'load{{pod="{pod}",zone="z1"}} {value} {time}\n')
    file.write("# TYPE quota gauge\n")
    for pod in "abc":  # none for pod d, so its series has nothing to join with
        for time, value in samples(0.003, 0):
            file.write(f'quota{{pod="{pod}"}} {value} {time}\n')
    file.write("# TYPE single gauge\n")
    for time, value in samples(0.006, 0.01):
        file.write(f"single {value} {time}\n")
    file.write("# EOF\n")


# --- the rules to compare ---------------------------------------------------


def query(ref_id, expr, **model):
    model = {"refId": ref_id, "expr": expr, "instant": True, "range": False, "intervalMs": 1000} | model
    return Step(ref_id, "prometheus", model, "", 600, 0)


def ranged(ref_id, expr, **model):
    return query(ref_id, expr, instant=False, range=True, **model)


def expression(ref_id, kind, **model):
    return Step(ref_id, "__expr__", {"refId": ref_id, "type": kind} | model)


def threshold(ref_id, source, kind, *limits, recovery=None):
    condition = {"evaluator": {"type": kind, "params": list(limits)}}
    if recovery:
        condition["unloadEvaluator"] = {"type": recovery[0], "params": [recovery[1]]}
    return expression(ref_id, "threshold", expression=source, conditions=[condition])


def math(ref_id, text):
    return expression(ref_id, "math", expression=text)


def reduce(ref_id, source, reducer, mode="", replacement=None):
    settings = {"mode": mode} | ({} if replacement is None else {"replaceWithValue": replacement})
    return expression(ref_id, "reduce", expression=source, reducer=reducer, settings=settings)


PODS = "max by (pod, zone) (load)"
LIMITS = "max by (pod) (quota)"


def cases():
    """Yield (name, steps, rule settings)."""
    plain = [query("A", PODS), threshold("B", "A", "gt", 70)]
    single = [query("A", "single"), threshold("B", "A", "gt", 60)]
    for state in ("NoData", "Alerting", "OK", "KeepLast"):
        for pending in ("0s", "3m"):
            for steps, label in ((plain, "pods"), (single, "single")):
                yield f"{label}, no data {state}, for {pending}", steps, {"no_data_state": state, "pending": pending}
    for state in ("NoData", "Alerting", "KeepLast"):
        yield f"keep firing, no data {state}", single, {"no_data_state": state, "keep_firing": "5m", "pending": "2m"}
    yield "keep firing, pods", plain, {"keep_firing": "4m"}
    yield "resolve after 1 missing", plain, {"missing_evals": 1}
    yield "resolve after 5 missing", plain, {"missing_evals": 5}
    yield "evaluated every 5m", plain, {"interval": 300, "pending": "5m"}

    for kind, limits in {
        "lt": [30], "eq": [50], "ne": [50], "gte": [70], "lte": [30], "within_range": [40, 60],
        "outside_range": [20, 80], "within_range_included": [40, 60], "outside_range_included": [20, 80],
    }.items():  # fmt: skip
        yield f"threshold {kind}", [query("A", PODS), threshold("B", "A", kind, *limits)], {}

    for text in (
        "$A > 70",
        "$A > $B",
        "$A - $B > 20 && $A > 60",
        "$A > 80 || $B > 80",
        "!($A > 30)",
        "-$A < -70",
        "2 ** 3 ** 2 > $A",
        "$A % 7 > 5 || is_nan($A)",
        "is_number($A) && ${A} / $B > 1.5",
        "round($A / 10) == 7 || floor($A) == 12 || ceil($A) == 90",
        "abs($A - 50) > 35 || log($B) > 4.5",
        "is_null($A) || is_inf($A / 0)",
        "$A * 1e0 >= .5e2 && $A <= 0x46",
        "$A",
    ):
        yield f"math {text}", [query("A", PODS), query("B", LIMITS), math("C", text)], {"pending": "1m"}
    yield "math, labels that do not match", [query("A", "load"), query("B", "quota"), math("C", "$A > $B")], {}
    yield "math on a threshold", [*plain, query("C", LIMITS), math("D", "$B && $C > 40")], {"pending": "2m"}

    plain_range_tail = [reduce("B", "A", "sum"), threshold("C", "B", "gt", 2400)]
    for reducer in ("last", "mean", "min", "max", "sum", "count", "median"):
        for mode in ("", "dropNN"):
            limit = {"sum": 36000, "count": 580}.get(reducer, 65)
            steps = [ranged("A", PODS), reduce("B", "A", reducer, mode), threshold("C", "B", "gt", limit)]
            yield f"range, {reducer} {mode or 'strict'}", steps, {}
    yield (
        "range queries joined in math",
        [
            ranged("A", PODS),
            reduce("B", "A", "mean"),
            ranged("C", LIMITS),
            reduce("D", "C", "max"),
            math("E", "$B > $D"),
        ],
        {},
    )
    names = [ranged("A", "load"), reduce("B", "A", "max"), ranged("C", "sum by (__name__, pod, zone) (load)")]
    yield "range queries keep the metric name", [*names, reduce("D", "C", "last"), math("E", "$B > $D")], {}
    yield "range with a 15s interval", [ranged("A", PODS, intervalMs=15000), *plain_range_tail], {}
    unset = Step("A", "prometheus", {"refId": "A", "expr": f"{PODS} # with a comment"}, "", 600, 0)
    yield "neither instant nor range", [unset, reduce("B", "A", "max", "dropNN"), threshold("C", "B", "gt", 65)], {}
    shifted = Step("A", "prometheus", ranged("A", PODS).model, "", 900, 300)
    yield "range with an offset", [shifted, *plain_range_tail], {}
    yield (
        "range with a 1m minimum step",
        [ranged("A", "single", interval="1m"), reduce("B", "A", "mean"), threshold("C", "B", "gt", 55)],
        {"no_data_state": "KeepLast"},
    )
    for mode, replacement in (("", None), ("dropNN", None), ("replaceNN", 99)):
        steps = [query("A", PODS), reduce("B", "A", "last", mode, replacement), threshold("C", "B", "gt", 70)]
        yield f"instant, reduce {mode or 'strict'}", steps, {}
    yield "query with an offset", [Step("A", "prometheus", plain[0].model, "", 900, 300), plain[1]], {}
    filtered = [query("A", "load > 80"), threshold("B", "A", "gt", 0)]
    yield "comparison inside the query", filtered, {"no_data_state": "OK"}


def make_rule(steps, settings):
    settings = {"interval": 60, "missing_evals": 2, "no_data_state": "NoData"} | settings
    settings["pending"] = parse_duration(settings.get("pending"))
    settings["keep_firing"] = parse_duration(settings.get("keep_firing"))
    return Rule(name="compare", condition=steps[-1].ref_id, steps=tuple(steps), **settings)


# --- the two engines --------------------------------------------------------


def from_grafana(rule):
    """Return {(time, labels, state)} for every state change that Grafana reports."""
    body = {
        "from": datetime.fromtimestamp(FROM, UTC).isoformat(),
        # Grafana leaves out the last evaluation, this tool does not.
        "to": datetime.fromtimestamp(TO + rule.interval, UTC).isoformat(),
        "interval": f"{rule.interval}s",
        "title": rule.name,
        "condition": rule.condition,
        "for": f"{rule.pending:.0f}s",
        "keep_firing_for": f"{rule.keep_firing:.0f}s",
        "no_data_state": rule.no_data_state,
        "exec_err_state": "Error",
        "missing_series_evals_to_resolve": rule.missing_evals,
        "data": [
            {
                "refId": step.ref_id,
                "datasourceUid": step.datasource_uid,
                "relativeTimeRange": {"from": step.range_from, "to": step.range_to},
                "model": step.model,
            }
            for step in rule.steps
        ],
    }
    request = urllib.request.Request(
        "http://localhost:3001/api/v1/rule/backtest",
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            times, lines, _ = json.load(response)["data"]["values"]
    except urllib.error.HTTPError as error:
        raise RuntimeError(error.read().decode()) from error

    changes = set()
    for time, line in zip(times, lines):
        previous, current = (line[key].split(" (")[0] for key in ("previous", "current"))
        if current == "Error":
            raise RuntimeError(f"Grafana could not evaluate the rule: {line}")
        if previous != current:
            labels = line["labels"].items() - {("alertname", rule.name), ("grafana_folder", "Backtesting")}
            changes.add((time // 1000, frozenset(labels), STATES.get(current, "no data")))
    return changes


def from_this_tool(rule):
    ticks = evaluation_times(FROM, TO, rule.interval)
    source = Prometheus(lambda uid: "http://localhost:9091")
    evaluator, machine = Evaluator(rule, ticks, source, ""), StateMachine(rule)
    changes, before = set(), {}
    for tick in ticks:
        machine.evaluate(tick, *evaluator.at(tick, machine.active()))
        after = {labels: instance.state for labels, instance in machine.instances.items()}
        for labels in before.keys() | after.keys():
            state = after.get(labels, "normal")
            if before.get(labels, "normal") != state:
                shown = frozenset((name, value) for name, value in labels if name != "__name__")
                changes.add((tick, shown, state))
        before = after
    return changes


def compare(case):
    name, steps, settings = case
    rule = make_rule(steps, settings)
    try:
        expected, actual = from_grafana(rule), from_this_tool(rule)
    except Exception as error:  # noqa: BLE001 - report it with the name of the case
        return name, None, [f"{type(error).__name__}: {error}"]
    differences = [
        f"{who}: {datetime.fromtimestamp(time, UTC):%H:%M} {dict(sorted(labels))} -> {state}"
        for who, group in (("only Grafana", expected - actual), ("only this tool", actual - expected))
        for time, labels, state in sorted(group, key=lambda change: change[0])
    ]
    return name, len(expected), differences


def main():
    compose = ["docker", "compose", "-f", str(HERE / "docker-compose.yml")]
    (HERE / "data").mkdir(exist_ok=True)
    with open(HERE / "data" / "metrics.om", "w", encoding="utf-8") as file:
        write_metrics(file)
    try:
        subprocess.run([*compose, "up", "-d", "--wait", "grafana"], check=True, stdout=sys.stderr)
        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(compare, cases()))
    finally:
        if "--keep" not in sys.argv:
            subprocess.run([*compose, "down", "-v"], check=False, stdout=sys.stderr)

    failed = 0
    for name, changes, differences in results:
        failed += bool(differences)
        print(f"{'FAIL' if differences else 'ok  '}  {name} ({changes} state changes)")
        for line in differences[:6]:
            print(f"        {line}")
        if len(differences) > 6:
            print(f"        and {len(differences) - 6} more")
    print(f"\n{len(results) - failed} of {len(results)} rules behave the same as in Grafana")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
