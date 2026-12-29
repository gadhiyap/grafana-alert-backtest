import math
import unittest

from grafana_alert_backtest import NotReplayable
from grafana_alert_backtest.expressions import NO_LABELS, Math, Reduce, Threshold

A, B = frozenset({("pod", "a")}), frozenset({("pod", "b")})
A_ZONE = A | {("zone", "z")}


def calculate(text, **variables):
    results = {name: value if isinstance(value, list) else [(NO_LABELS, value)] for name, value in variables.items()}
    return Math({"expression": text}).apply(results)


def value(text, **variables):
    ((_, result),) = calculate(text, **variables)
    return result


class MathValues(unittest.TestCase):
    def test_precedence(self):
        self.assertEqual(value("2 + 3 * 4"), 14)
        self.assertEqual(value("(2 + 3) * 4"), 20)
        self.assertEqual(value("2 ** 3 ** 2"), 64)  # left to right, unlike Python
        self.assertEqual(value("1 > 0 && 2 > 3 || 1"), 1)
        self.assertEqual(value("-$x < -4 && !0", x=5.0), 1)

    def test_variables_and_numbers(self):
        self.assertEqual(value("${x} + $y", x=1.0, y=2.0), 3)
        self.assertEqual(value(".5e1 + 0x10"), 21)

    def test_nan_counts_as_firing(self):
        nan = math.nan
        self.assertTrue(math.isnan(value("$x > 1", x=nan)))
        self.assertTrue(math.isnan(value("$x && 1", x=nan)))
        self.assertEqual(value("0 && $x", x=nan), 0)  # the left side alone decides
        self.assertEqual(value("$x || 0", x=nan), 1)

    def test_null_stays_null(self):
        self.assertIsNone(value("$x > 1", x=None))
        self.assertEqual(value("is_null($x)", x=None), 1)
        self.assertTrue(math.isnan(value("abs($x)", x=None)))

    def test_functions_and_edges(self):
        self.assertEqual(value("round(2.5) + ceil(1.1) + floor(1.9)"), 6)
        self.assertEqual(value("round(-2.5)"), -3)
        self.assertEqual(value("is_inf(1 / 0) + is_nan(0 / 0)"), 2)
        self.assertEqual(value("is_number($x)", x=math.inf), 0)
        self.assertEqual(value("-7 % 4"), -3)
        self.assertEqual(value("log(0)"), -math.inf)

    def test_what_it_cannot_read(self):
        for text in ("$A >", "$A $B", "(1", "nope($A)", "$A & 1", ""):
            with self.assertRaises(NotReplayable, msg=text):
                Math({"expression": text})


class MathLabels(unittest.TestCase):
    def test_equal_labels_match(self):
        result = calculate("$x - $y", x=[(A, 5.0), (B, 7.0)], y=[(B, 1.0), (A, 2.0)])
        self.assertEqual(dict(result), {A: 3, B: 6})

    def test_a_subset_matches_and_the_larger_set_wins(self):
        self.assertEqual(calculate("$x - $y", x=[(A, 5.0)], y=[(A_ZONE, 1.0)]), [(A_ZONE, 4)])

    def test_series_without_a_partner_are_dropped(self):
        self.assertEqual(calculate("$x > $y", x=[(A, 5.0), (B, 7.0)], y=[(A, 1.0)]), [(A, 1)])

    def test_one_on_each_side_always_match_but_lose_their_labels(self):
        self.assertEqual(calculate("$x > $y", x=[(A, 5.0)], y=[(B, 1.0)]), [(NO_LABELS, 1)])


class Thresholds(unittest.TestCase):
    def check(self, kind, limits, expected):
        threshold = Threshold({"expression": "A", "conditions": [{"evaluator": {"type": kind, "params": limits}}]})
        for number, fires in expected.items():
            self.assertEqual(threshold.apply([(A, number)], set()), [(A, float(fires))], (kind, number))

    def test_every_type(self):
        self.check("gt", [5], {5.0: False, 6.0: True})
        self.check("gte", [5], {5.0: True, 4.0: False})
        self.check("lt", [5], {5.0: False, 4.0: True})
        self.check("lte", [5], {5.0: True, 6.0: False})
        self.check("eq", [5], {5.0: True, 6.0: False})
        self.check("ne", [5], {5.0: False, 6.0: True})
        self.check("within_range", [1, 3], {1.0: False, 2.0: True, 3.0: False})
        self.check("within_range_included", [1, 3], {1.0: True, 4.0: False})
        self.check("outside_range", [1, 3], {1.0: False, 0.0: True, 4.0: True})
        self.check("outside_range_included", [1, 3], {1.0: True, 2.0: False})

    def test_nan_does_not_fire(self):
        self.check("gt", [5], {math.nan: False})

    def test_a_recovery_threshold_only_applies_to_alerts_that_are_on(self):
        condition = {"evaluator": {"type": "gt", "params": [80]}, "unloadEvaluator": {"type": "lt", "params": [60]}}
        threshold = Threshold({"expression": "A", "conditions": [condition]})
        self.assertEqual(threshold.apply([(A, 70.0), (B, 70.0)], {A}), [(A, 1), (B, 0)])
        self.assertEqual(threshold.apply([(A, 59.0)], {A}), [(A, 0)])


class ReduceModes(unittest.TestCase):
    def test_after_an_instant_query(self):
        numbers = [(A, math.nan), (B, 3.0)]
        strict = Reduce({"expression": "A", "reducer": "last"})
        drop = Reduce({"expression": "$A", "reducer": "last", "settings": {"mode": "dropNN"}})
        replace = Reduce(
            {"expression": "A", "reducer": "last", "settings": {"mode": "replaceNN", "replaceWithValue": 9}}
        )
        self.assertEqual(strict.apply(numbers), numbers)
        self.assertEqual(drop.source, "A")
        self.assertEqual(drop.apply(numbers), [(B, 3)])
        self.assertEqual(replace.apply(numbers), [(A, 9), (B, 3)])

    def test_unknown_reducer(self):
        with self.assertRaises(NotReplayable):
            Reduce({"expression": "A", "reducer": "diff"})
