import io
import unittest

from grafana_alert_backtest.incidents import (
    ALREADY_FIRING,
    CAUGHT,
    MISSED,
    UNKNOWN,
    Incident,
    parse_time,
    read_incidents,
    score,
)
from grafana_alert_backtest.replay import Page, Replay

INCIDENT = Incident("outage", 1000, 2000)


def outcome(*pages, first_data=0, tolerance=100, **settings):
    replay = Replay([Page(start, end) for start, end in pages], 100, 0, first_data)
    result = score("rule", replay, [INCIDENT], tolerance, **settings)
    found = result.outcomes[INCIDENT]
    return found.result, found.delay, result.noise


class Outcomes(unittest.TestCase):
    def test_caught(self):
        self.assertEqual(outcome((1300, 1500)), (CAUGHT, 300, 0))
        self.assertEqual(outcome((1300, None)), (CAUGHT, 300, 0))

    def test_the_first_page_counts(self):
        self.assertEqual(outcome((1300, 1400), (1600, 1700)), (CAUGHT, 300, 0))

    def test_a_page_shortly_before_counts(self):
        self.assertEqual(outcome((950, 1500)), (CAUGHT, 0, 0))

    def test_an_alert_that_was_already_on_catches_nothing(self):
        self.assertEqual(outcome((100, 1500)), (ALREADY_FIRING, None, 0))
        self.assertEqual(outcome((100, 1200), (1400, 1500)), (CAUGHT, 400, 0))

    def test_missed(self):
        self.assertEqual(outcome(), (MISSED, None, 0))
        self.assertEqual(outcome((2050, 2100)), (MISSED, None, 0))  # too late, but not noise either
        self.assertEqual(outcome((300, 400)), (MISSED, None, 1))
        self.assertEqual(outcome((2200, 2300)), (MISSED, None, 1))

    def test_no_history(self):
        self.assertEqual(outcome(first_data=None), (UNKNOWN, None, 0))
        self.assertEqual(outcome(first_data=5000), (UNKNOWN, None, 0))
        self.assertEqual(outcome(first_data=None, empty_is_healthy=True), (MISSED, None, 0))

    def test_an_incident_for_other_rules(self):
        mine = Incident("mine", 1000, 2000, ("Check*",))
        replay = Replay([Page(1100, 1200)], 100, 0, 0)
        self.assertIn(mine, score("Checkout", replay, [mine], 0).outcomes)
        other = score("Queue", replay, [mine], 0)
        self.assertEqual((other.outcomes, other.noise), ({}, 0))


class Files(unittest.TestCase):
    def test_read(self):
        text = (
            "name,start,end,rules\n"
            "B,2026-01-02T00:00:00Z,2026-01-02T01:00:00Z,a; b*\n"
            "A,2026-01-01T05:30:00+05:30,2026-01-01 01:00,\n"
        )
        first, second = read_incidents(io.StringIO(text))
        self.assertEqual((first.name, first.start), ("A", parse_time("2026-01-01T00:00:00Z")))
        self.assertEqual(second.rules, ("a", "b*"))

    def test_errors_name_the_line(self):
        for row, message in {
            "A,yesterday,2026-01-01": "line 2",
            "A,2026-01-02,2026-01-01": "ends before it starts",
            "A,2026-01-02": "line 2",
        }.items():
            with self.assertRaisesRegex(ValueError, message):
                read_incidents(io.StringIO(f"name,start,end\n{row}\n"))
        with self.assertRaisesRegex(ValueError, "no column end"):
            read_incidents(io.StringIO("name,start\n"))
