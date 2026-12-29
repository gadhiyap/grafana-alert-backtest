"""Build rules and fake metrics for the tests."""

from grafana_alert_backtest.plan import Rule, Step

MINUTE = 60


class FakePrometheus:
    """Answers every query from a table: {query: {labels: {minute: value}}}."""

    def __init__(self, table):
        self.table = table

    def query_range(self, datasource_uid, query, start, end, step, per_request=None):
        return {
            frozenset(dict(labels).items()): {
                minute * MINUTE: value for minute, value in points.items() if start <= minute * MINUTE <= end
            }
            for labels, points in self.table[query].items()
        }


def every_minute(values):
    """[1, None, 3] -> {0: 1, 2: 3}: None means there was no sample."""
    return {minute: float(value) for minute, value in enumerate(values) if value is not None}


def query(ref_id, expr):
    return Step(ref_id, "prom", {"expr": expr, "instant": True}, "", 600, 0)


def threshold(ref_id, source, kind, *limits):
    condition = {"evaluator": {"type": kind, "params": list(limits)}}
    return Step(ref_id, "__expr__", {"type": "threshold", "expression": source, "conditions": [condition]})


def rule(**settings):
    """A rule that fires while the metric `x` is above 5, evaluated every minute."""
    steps = (query("A", "x"), threshold("B", "A", "gt", 5))
    return Rule(**({"name": "test", "steps": steps, "condition": "B", "interval": MINUTE} | settings))
