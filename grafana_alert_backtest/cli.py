"""The command line."""

import argparse
import os
import sys
import time
from urllib.parse import quote

from . import NotReplayable, __version__
from .incidents import parse_time, read_incidents, score
from .plan import parse_duration, read_plan
from .prometheus import Prometheus
from .replay import replay
from .report import FORMATS, Report, RuleReport, Side


def _parser():
    parser = argparse.ArgumentParser(
        prog="grafana-alert-backtest",
        description="Replay the Grafana alert rules in a Terraform plan over past metrics, old version against new.",
    )
    parser.add_argument("plan", help="output of `terraform show -json plan.out`, or - to read it from a pipe")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--grafana-url", help="query through Grafana, which finds the data source of each rule (reads GRAFANA_AUTH)"
    )
    source.add_argument("--prometheus-url", help="send every query to this Prometheus instead (reads PROMETHEUS_AUTH)")
    parser.add_argument("--incidents", help="CSV file with the columns name, start, end and, if wanted, rules")
    parser.add_argument("--from", dest="start", default="30d", help='a time, or how far back, like "30d" (default)')
    parser.add_argument("--to", dest="end", default="now", help="a time, or now (default)")
    parser.add_argument(
        "--tolerance",
        default="10m",
        help="a page this long before an incident still counts as catching it, and one this long after it "
        "is not counted as noise (default 10m)",
    )
    parser.add_argument("--rate-interval", default="", help='the value to use for $__rate_interval, like "1m"')
    parser.add_argument("--all", action="store_true", help="also replay the rules that do not change")
    parser.add_argument("--format", choices=FORMATS, default="text")
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit with 1 if a change loses an incident, or if a rule could not be replayed",
    )
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def _time_range(start, end):
    end = int(time.time()) if end == "now" else parse_time(end)
    try:
        start = end - int(parse_duration(start))
    except ValueError:
        start = parse_time(start)
    if start >= end:
        raise ValueError("--from must be before --to")
    return start, end


def _source(options):
    if options.prometheus_url:
        url = options.prometheus_url.rstrip("/")
        return Prometheus(lambda uid: url, os.environ.get("PROMETHEUS_AUTH", ""))
    url = options.grafana_url.rstrip("/")
    return Prometheus(
        lambda uid: f"{url}/api/datasources/proxy/uid/{quote(uid, safe='')}", os.environ.get("GRAFANA_AUTH", "")
    )


def build_report(changes, incidents, start, end, source, tolerance, rate_interval="", include_unchanged=False):
    """Replay every change and score it."""
    inside = [incident for incident in incidents if incident.end >= start and incident.start <= end]

    def run(name, rule):
        if rule is None:
            return None
        result = replay(rule, start, end, source, rate_interval)
        return Side(result, score(name, result, inside, tolerance, empty_is_healthy=rule.no_data_state == "OK"))

    unchanged = 0
    rules = []
    for change in changes:
        if change.kind == "unchanged" and not include_unchanged:
            unchanged += 1
            continue
        report = RuleReport(change, problem=change.problem)
        if not report.problem:
            try:
                report.old, report.new = run(change.name, change.old), run(change.name, change.new)
            except NotReplayable as error:
                report.problem = str(error)
        rules.append(report)
    return Report(start, end, inside, rules, unchanged, outside=len(incidents) - len(inside))


def main(arguments=None):
    options = _parser().parse_args(arguments)
    try:
        if options.plan == "-":
            changes = read_plan(sys.stdin.read())
        else:
            with open(options.plan, encoding="utf-8") as file:
                changes = read_plan(file.read())
        incidents = []
        if options.incidents:
            with open(options.incidents, encoding="utf-8", newline="") as file:
                incidents = read_incidents(file)
        start, end = _time_range(options.start, options.end)
        report = build_report(
            changes,
            incidents,
            start,
            end,
            _source(options),
            int(parse_duration(options.tolerance)),
            options.rate_interval,
            options.all,
        )
    except (OSError, ValueError) as error:
        print(f"grafana-alert-backtest: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(FORMATS[options.format](report))
    return 1 if options.check and not report.passed else 0
