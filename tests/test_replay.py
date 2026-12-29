import unittest

from grafana_alert_backtest import NotReplayable
from grafana_alert_backtest.plan import Step
from grafana_alert_backtest.replay import evaluation_times, replay

from .helpers import MINUTE, FakePrometheus, every_minute, query, rule, threshold


def pages(tested, minutes, **series):
    """Replay a rule and return its pages as (start minute, end minute, no data)."""
    table = {"x": {(("pod", name),): every_minute(values) for name, values in series.items()}}
    result = replay(tested, 0, minutes * MINUTE, FakePrometheus(table))
    return [(p.start // MINUTE, p.end and p.end // MINUTE, p.no_data) for p in result.pages]


class Firing(unittest.TestCase):
    def test_fires_and_resolves(self):
        self.assertEqual(pages(rule(), 5, a=[1, 9, 9, 1, 1, 1]), [(1, 3, False)])

    def test_for_must_pass_first(self):
        waits = rule(pending=2 * MINUTE)
        self.assertEqual(pages(waits, 5, a=[9, 9, 9, 9, 1, 1]), [(2, 4, False)])
        self.assertEqual(pages(waits, 5, a=[9, 9, 1, 9, 9, 1]), [])

    def test_still_firing_at_the_end(self):
        self.assertEqual(pages(rule(), 2, a=[1, 9, 9]), [(1, None, False)])

    def test_overlapping_instances_are_one_page(self):
        self.assertEqual(pages(rule(), 5, a=[1, 9, 9, 1, 1, 1], b=[1, 1, 9, 9, 1, 1]), [(1, 4, False)])

    def test_keep_firing_for(self):
        keeps = rule(keep_firing=2 * MINUTE)
        self.assertEqual(pages(keeps, 6, a=[9, 1, 1, 1, 1, 1, 1]), [(0, 3, False)])
        self.assertEqual(pages(keeps, 6, a=[9, 1, 9, 1, 1, 1, 1]), [(0, 5, False)])

    def test_a_paused_rule_never_pages(self):
        self.assertEqual(pages(rule(paused=True), 3, a=[9, 9, 9, 9]), [])


class MissingData(unittest.TestCase):
    """The query returns nothing at all."""

    values = [9, 9, None, None, None, 1, 1]

    def test_no_data_sends_its_own_alert(self):
        # The alert that was firing resolves after two missing evaluations.
        self.assertEqual(pages(rule(), 6, a=self.values), [(0, 3, False), (2, 5, True)])

    def test_ok_resolves_at_once(self):
        self.assertEqual(pages(rule(no_data_state="OK"), 6, a=self.values), [(0, 2, False)])

    def test_alerting_and_keep_last_stay_on(self):
        for state in ("Alerting", "KeepLast"):
            self.assertEqual(pages(rule(no_data_state=state), 6, a=self.values), [(0, 5, False)], state)

    def test_only_alerting_starts_an_alert(self):
        self.assertEqual(pages(rule(no_data_state="KeepLast"), 3, a=[1, None, None, 1]), [])
        self.assertEqual(pages(rule(no_data_state="Alerting"), 3, a=[1, None, None, 1]), [(1, 3, False)])


class MissingSeries(unittest.TestCase):
    """One series disappears while another one is still there."""

    def test_a_firing_alert_resolves_when_its_series_goes_away(self):
        for state in ("NoData", "Alerting", "KeepLast", "OK"):
            found = pages(rule(no_data_state=state), 5, a=[9, 9, None, None, None, None], b=[1] * 6)
            self.assertEqual(found, [(0, 3, False)], state)

    def test_missing_series_evals_to_resolve(self):
        found = pages(rule(missing_evals=4), 7, a=[9, 9] + [None] * 6, b=[1] * 8)
        self.assertEqual(found, [(0, 5, False)])


class Evaluation(unittest.TestCase):
    def test_times_are_multiples_of_the_interval(self):
        self.assertEqual(evaluation_times(61, 240, 60), [120, 180, 240])

    def test_one_empty_query_means_no_data(self):
        steps = (query("A", "x"), query("B", "y"), Step("C", "__expr__", {"type": "math", "expression": "$A > 5"}))
        table = {"x": {(): every_minute([9, 9])}, "y": {(): {}}}
        result = replay(rule(steps=steps, condition="C"), 0, MINUTE, FakePrometheus(table))
        self.assertEqual([page.no_data for page in result.pages], [True])
        self.assertEqual((result.evaluations, result.without_data, result.first_data), (2, 2, None))

    def test_offset(self):
        shifted = Step("A", "prom", {"expr": "x", "instant": True}, "", 180, 60)
        steps = (shifted, threshold("B", "A", "gt", 5))
        result = replay(rule(steps=steps), MINUTE, 3 * MINUTE, FakePrometheus({"x": {(): every_minute([9, 1, 1])}}))
        self.assertEqual([page.start for page in result.pages], [MINUTE])


class NotSupported(unittest.TestCase):
    def refuse(self, reason, *steps, **settings):
        with self.assertRaisesRegex(NotReplayable, reason):
            replay(rule(steps=steps, condition=steps[-1].ref_id, **settings), 0, MINUTE, FakePrometheus({}))

    def test_it_says_why(self):
        above = threshold("B", "A", "gt", 5)
        ranged = Step("A", "prom", {"expr": "x", "range": True}, "", 600, 0)
        self.refuse("classic_conditions", query("A", "x"), Step("B", "__expr__", {"type": "classic_conditions"}))
        self.refuse("not a Prometheus query", Step("A", "loki", {"expr": "x"}, "instant"), above)
        self.refuse("not a Prometheus query", Step("A", "sql", {"rawSql": "select 1"}), above)
        self.refuse("rate-interval", query("A", "rate(x[$__rate_interval])"), above)
        self.refuse("Grafana variable", query("A", "rate(x[$__interval])"), above)
        self.refuse("without a reduce step", ranged, above)
        self.refuse("does not exist", query("A", "x"), threshold("B", "Z", "gt", 5))
        self.refuse("depends on itself", query("A", "x"), threshold("B", "B", "gt", 5))
        self.refuse("incomplete", query("A", "x"), Step("B", "__expr__", {"type": "threshold", "conditions": [{}]}))
        reduce = Step("B", "__expr__", {"type": "reduce", "expression": "A", "reducer": "last"})
        self.refuse("too many points", Step("A", "prom", ranged.model, "", 86400, 0), reduce)
