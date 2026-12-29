"""Check recovery thresholds against rules that really run in Grafana.

compare.py cannot do this, because Grafana's backtest ignores recovery thresholds. So this
script creates a few rules in a running Grafana, watches them for four minutes, then replays
the same minutes and compares the states.

    python3 tests/grafana/compare.py --keep   # starts the stack and leaves it on
    python3 tests/grafana/live.py
"""

import json
import sys
import time
import urllib.request

from compare import STATES, Prometheus, make_rule, math, query, threshold

from grafana_alert_backtest.replay import Evaluator, evaluation_times
from grafana_alert_backtest.state import StateMachine

GRAFANA = "http://localhost:3001"
INTERVAL, SECONDS = 10, 240

# Goes from 60 down to 0 and back up, every two minutes.
WAVE = "abs(vector(time() % 120 - 60))"
# The same wave, but gone for 40 of every 110 seconds.
GAPS = f"{WAVE} and vector(time() % 110) < 70"

RULES = {
    "no recovery threshold": ([query("A", WAVE), threshold("B", "A", "gt", 45)], {}),
    "recovery": ([query("A", WAVE), threshold("B", "A", "gt", 45, recovery=("lt", 15))], {}),
    "recovery, for": (
        [query("A", WAVE), threshold("B", "A", "gt", 35, recovery=("lt", 15))],
        {"pending": "20s"},
    ),
    "recovery, gaps, KeepLast": (
        [query("A", GAPS), threshold("B", "A", "gt", 35, recovery=("lt", 15))],
        {"no_data_state": "KeepLast"},
    ),
    "recovery, gaps, Alerting": (
        [query("A", GAPS), threshold("B", "A", "gt", 35, recovery=("lt", 15))],
        {"no_data_state": "Alerting", "pending": "10s"},
    ),
    "keep firing, gaps": (
        [query("A", GAPS), math("B", "$A > 40")],
        {"no_data_state": "OK", "keep_firing": "20s"},
    ),
}


def call(method, path, body=None):
    request = urllib.request.Request(
        GRAFANA + path,
        None if body is None else json.dumps(body).encode(),
        {"Content-Type": "application/json", "X-Disable-Provenance": "true"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or "null")


def create(rules):
    folder = call("POST", "/api/folders", {"title": f"live {time.time():.0f}"})["uid"]
    call(
        "PUT",
        f"/api/v1/provisioning/folder/{folder}/rule-groups/live",
        {
            "title": "live",
            "folderUid": folder,
            "interval": INTERVAL,
            "rules": [
                {
                    "title": name,
                    "ruleGroup": "live",
                    "folderUID": folder,
                    "condition": rule.condition,
                    "for": f"{rule.pending:.0f}s",
                    "keep_firing_for": f"{rule.keep_firing:.0f}s",
                    "noDataState": rule.no_data_state,
                    "execErrState": "Error",
                    "orgID": 1,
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
                for name, rule in rules.items()
            ],
        },
    )
    return folder


def current_states(folder):
    """Return {rule name: state}. These rules have one alert instance each."""
    answer = call("GET", f"/api/prometheus/grafana/api/v1/rules?folder_uid={folder}")
    found = {}
    for group in answer["data"]["groups"]:
        for rule in group["rules"]:
            states = [alert["state"].split(" (")[0] for alert in rule.get("alerts") or []]
            if "Error" in states:
                raise RuntimeError(f"Grafana could not evaluate {rule['name']}")
            found[rule["name"]] = STATES.get(states[0], "no data") if states else None
    return found


def replayed_states(rule, start, end):
    ticks = evaluation_times(start, end, INTERVAL)
    evaluator = Evaluator(rule, ticks, Prometheus(lambda uid: "http://localhost:9091"), "")
    machine, states = StateMachine(rule), {}
    for tick in ticks:
        machine.evaluate(tick, *evaluator.at(tick, machine.active()))
        states[tick] = next((instance.state for instance in machine.instances.values()), None)
    return states


def main():
    rules = {name: make_rule(steps, {"interval": INTERVAL} | settings) for name, (steps, settings) in RULES.items()}
    folder = create(rules)
    seen = {name: {} for name in rules}
    try:
        stop = time.time() + SECONDS
        while time.time() < stop:
            # Grafana spreads the rules over the interval, so read just before the next one starts.
            time.sleep(INTERVAL - (time.time() + 0.5) % INTERVAL)
            tick = int(time.time()) // INTERVAL * INTERVAL
            for name, state in current_states(folder).items():
                if state:
                    seen[name][tick] = state
    finally:
        call("DELETE", f"/api/folders/{folder}?forceDeleteRules=true")

    failed = 0
    for name, rule in rules.items():
        actual = replayed_states(rule, min(seen[name]), max(seen[name]))
        wrong = [(tick, state, actual[tick]) for tick, state in seen[name].items() if actual[tick] != state]
        failed += bool(wrong)
        changes = len(set(seen[name].values()))
        print(f"{'FAIL' if wrong else 'ok  '}  {name} ({len(seen[name])} evaluations, {changes} different states)")
        for tick, expected, got in wrong[:5]:
            print(f"        {time.strftime('%H:%M:%S', time.gmtime(tick))}: Grafana {expected}, this tool {got}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
