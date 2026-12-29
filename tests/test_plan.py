import json
import pathlib
import unittest

from grafana_alert_backtest.plan import parse_duration, read_plan

DEMO_PLAN = pathlib.Path(__file__).parent.parent / "demo" / "plan.json"


def data(expr="up"):
    return {"ref_id": "A", "datasource_uid": "prom", "model": json.dumps({"expr": expr}), "relative_time_range": []}


def plan_rule(name, uid="", **settings):
    return {"name": name, "uid": uid, "condition": "A", "for": "5m", "data": [data()]} | settings


def plan(before, after, kind="grafana_rule_group"):
    def group(rules):
        return rules and {"name": "group", "interval_seconds": 60, "rule": rules}

    change = {"before": group(before), "after": group(after)}
    return json.dumps({"resource_changes": [{"type": kind, "mode": "managed", "change": change}]})


class Durations(unittest.TestCase):
    def test_formats(self):
        for text, seconds in {"0": 0, "0s": 0, "5m": 300, "10m0s": 600, "1h30m": 5400, "1d": 86400, "": 0}.items():
            self.assertEqual(parse_duration(text), seconds, text)
        self.assertEqual(parse_duration(None), 0)

    def test_rejects_what_it_cannot_read(self):
        for text in ("5", "m5", "5 minutes", "5m!"):
            with self.assertRaises(ValueError, msg=text):
                parse_duration(text)


class Plans(unittest.TestCase):
    def test_a_plan_made_by_terraform(self):
        changes = read_plan(DEMO_PLAN.read_text())
        self.assertEqual(
            [(change.name, change.kind) for change in changes],
            [("Checkout errors", "changed"), ("Checkout latency", "changed"), ("Email queue", "changed")],
        )
        errors = changes[0]
        self.assertEqual((errors.old.pending, errors.new.pending), (600, 0))
        self.assertEqual((errors.old.interval, errors.old.missing_evals), (60, 2))
        self.assertEqual([step.ref_id for step in errors.new.steps], ["A", "B", "C"])

    def test_new_removed_and_unchanged(self):
        before = [plan_rule("stays"), plan_rule("goes")]
        after = [plan_rule("stays"), plan_rule("comes")]
        kinds = {change.name: change.kind for change in read_plan(plan(before, after))}
        self.assertEqual(kinds, {"stays": "unchanged", "comes": "new", "goes": "removed"})

    def test_a_new_group_and_a_deleted_group(self):
        self.assertEqual(read_plan(plan(None, [plan_rule("a")]))[0].kind, "new")
        self.assertEqual(read_plan(plan([plan_rule("a")], None))[0].kind, "removed")

    def test_a_renamed_rule_is_matched_by_uid(self):
        (change,) = read_plan(plan([plan_rule("old name", "u1")], [plan_rule("new name", "u1", **{"for": "9m"})]))
        self.assertEqual((change.kind, change.name, change.old.name), ("changed", "new name", "old name"))

    def test_text_only_changes_do_not_count(self):
        after = plan_rule("a", annotations={"summary": "better words"}, labels={"team": "shop"})
        self.assertEqual(read_plan(plan([plan_rule("a")], [after]))[0].kind, "unchanged")

    def test_recording_rules_and_other_resources_are_left_out(self):
        recording = plan_rule("record", record=[{"metric": "x", "from": "A"}])
        self.assertEqual(read_plan(plan([recording], [recording])), [])
        self.assertEqual(read_plan(plan([plan_rule("a")], [plan_rule("a")], kind="grafana_folder")), [])

    def test_a_value_that_is_only_known_after_apply(self):
        unknown = plan_rule("a", data=[{"ref_id": "A", "model": "{}"}])
        (change,) = read_plan(plan(None, [unknown]))
        self.assertEqual(change.kind, "unreadable")
        self.assertIn("not known until apply", change.problem)

    def test_not_a_plan(self):
        for text in ("{}", "[]", "", "PK\x03\x04"):
            with self.assertRaisesRegex(ValueError, "terraform show -json", msg=text):
                read_plan(text)
