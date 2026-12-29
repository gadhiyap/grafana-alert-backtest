import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
from urllib.parse import parse_qs

from grafana_alert_backtest.cli import main
from grafana_alert_backtest.prometheus import MAX_POINTS, Prometheus

HOUR = 3600


def value(time):
    """A metric that goes from 1 to 9 for ten minutes in the second hour, and to 4 in the fourth."""
    if HOUR <= time < HOUR + 600:
        return 9
    return 4 if 3 * HOUR <= time < 3 * HOUR + 1800 else 1


class Handler(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        start, end, step = (int(form[key][0]) for key in ("start", "end", "step"))
        self.requests.append((self.path, self.headers.get("Authorization"), start, end))
        if form["query"] == ["broken("]:
            status, answer = 400, {"status": "error", "error": "unclosed left parenthesis"}
        else:
            values = [[time, str(value(time))] for time in range(start, end + 1, step)]
            status, answer = 200, {"data": {"result": [{"metric": {"pod": "a|b"}, "values": values}]}}
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(answer).encode())

    def log_message(self, *arguments):
        pass


def plan_rule(name, limit, expr="x"):
    def data(ref_id, uid, model):
        time_range = [{"from": 600, "to": 0}]
        return {"ref_id": ref_id, "datasource_uid": uid, "model": json.dumps(model), "relative_time_range": time_range}

    condition = {"evaluator": {"type": "gt", "params": [limit]}}
    return {
        "name": name,
        "condition": "B",
        "for": "0s",
        "data": [
            data("A", "prom/1", {"expr": expr, "instant": True}),
            data("B", "__expr__", {"type": "threshold", "expression": "A", "conditions": [condition]}),
        ],
    }


class CommandLine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.requests.clear()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def write(self, name, text):
        path = os.path.join(self.folder, name)
        with open(path, "w", encoding="utf-8") as file:
            file.write(text)
        return path

    def run_tool(self, before, after, *arguments, source="--prometheus-url", environment=None):
        def group(rules):
            return rules and {"name": "shop", "interval_seconds": 60, "rule": rules}

        change = {"before": group(before), "after": group(after)}
        plan = json.dumps({"resource_changes": [{"type": "grafana_rule_group", "change": change}]})
        incidents = (
            "name,start,end\n"
            "Big outage,1970-01-01T01:00,1970-01-01T01:10\n"
            "Small <b>|1,1970-01-01T03:00,1970-01-01T03:30\n"
        )
        command = [
            self.write("plan.json", plan), source, self.url,
            "--incidents", self.write("incidents.csv", incidents),
            "--from", "1970-01-01T00:00", "--to", "1970-01-01T05:00", *arguments,
        ]  # fmt: skip
        out, errors = io.StringIO(), io.StringIO()
        variables = mock.patch.dict(os.environ, environment or {})
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errors), variables:
            status = main(command)
        return status, out.getvalue(), errors.getvalue()

    def test_a_lost_incident(self):
        old, new = [plan_rule("Errors", 3)], [plan_rule("Errors", 5)]
        status, text, _ = self.run_tool(old, new)
        self.assertEqual(status, 0)
        self.assertTrue(text.startswith("Errors would no longer catch: Small <b>|1\n"), text)
        self.assertRegex(text, r"Incidents caught +2 of 2 +1 of 2")
        self.assertRegex(text, r"01:00 Big outage +paged at the start +paged at the start")
        self.assertRegex(text, r"03:00 Small <b>\|1 +paged at the start +missed")
        self.assertEqual(self.run_tool(old, new, "--check")[0], 1)
        self.assertEqual(self.run_tool(new, old, "--check")[0], 0)

    def test_markdown_cannot_be_broken_by_names(self):
        _, text, _ = self.run_tool([plan_rule("A|<i>B", 3)], [plan_rule("A|<i>B", 5)], "--format", "markdown")
        self.assertIn("| A\\|\\<i\\>B (changed) | 2 of 2 → **1 of 2** |", text)
        self.assertIn("Small \\<b\\>\\|1", text)
        self.assertNotIn("<i>", text.replace("\\<i\\>", ""))

    def test_json(self):
        _, text, _ = self.run_tool([plan_rule("Errors", 3)], [plan_rule("Errors", 5)], "--format", "json")
        report = json.loads(text)
        (rule,) = report["rules"]
        self.assertEqual((report["passed"], rule["lost_incidents"]), (False, ["Small <b>|1"]))
        page = {"start": "1970-01-01 01:00", "end": "1970-01-01 01:10", "labels": {"pod": "a|b"}, "no_data": False}
        self.assertEqual(rule["new"]["pages"], [page])

    def test_a_rule_that_cannot_be_replayed_is_shown_and_fails_the_check(self):
        status, text, _ = self.run_tool(None, [plan_rule("Errors", 3, expr="broken(")], "--check")
        self.assertEqual(status, 1)
        self.assertIn("not replayed: the query failed: unclosed left parenthesis", text)

    def test_unchanged_rules_are_counted_or_replayed(self):
        same = [plan_rule("Errors", 3)]
        self.assertIn("1 rule in the plan with no change", self.run_tool(same, same)[1])
        self.assertIn("shop / Errors (unchanged)", self.run_tool(same, same, "--all")[1])

    def test_new_and_removed_rules(self):
        rules = [plan_rule("Errors", 3)]
        _, text, _ = self.run_tool(None, rules)
        self.assertRegex(text, r"Incidents caught +- +2 of 2")
        self.assertNotIn("No incident is lost", text)  # a new rule has nothing to lose
        self.assertIn("No incident is lost", self.run_tool(rules, [plan_rule("Errors", 2)])[1])
        status, text, _ = self.run_tool(rules, None, "--check")
        self.assertEqual(status, 1)
        self.assertIn("Errors would no longer catch: Big outage, Small", text)

    def test_through_grafana(self):
        rules = [plan_rule("Errors", 3)]
        for auth, header in {"user:pass": "Basic dXNlcjpwYXNz", "token": "Bearer token"}.items():
            Handler.requests.clear()
            self.run_tool(None, rules, source="--grafana-url", environment={"GRAFANA_AUTH": auth})
            path, sent, _, _ = Handler.requests[0]
            self.assertEqual((path, sent), ("/api/datasources/proxy/uid/prom%2F1/api/v1/query_range", header))

    def test_grafana_credentials_do_not_go_to_prometheus(self):
        self.run_tool(None, [plan_rule("Errors", 3)], environment={"GRAFANA_AUTH": "token"})
        self.assertEqual({sent for _, sent, _, _ in Handler.requests}, {None})

    def test_mistakes_are_explained(self):
        rules = [plan_rule("Errors", 3)]
        for arguments, message in {
            ("--incidents", "nowhere.csv"): "nowhere.csv",
            ("--from", "1971-01-01"): "--from must be before --to",
            ("--prometheus-url", "http://127.0.0.1:9"): "cannot read from",
        }.items():
            status, _, errors = self.run_tool(None, rules, *arguments)
            self.assertEqual(status, 2)
            self.assertIn(message, errors)

    def test_long_ranges_are_split(self):
        end = 60 * (2 * MAX_POINTS + 5)
        series = Prometheus(lambda uid: self.url).query_range("prom", "x", 0, end, 60)
        (points,) = series.values()
        self.assertEqual(len(points), 2 * MAX_POINTS + 6)
        spans = [(start, stop) for _, _, start, stop in Handler.requests]
        self.assertEqual(len(spans), 3)
        self.assertTrue(all((stop - start) // 60 < MAX_POINTS for start, stop in spans))
