"""Turn the scores into text for a terminal, Markdown for a pull request, or JSON."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from .incidents import ALREADY_FIRING, CAUGHT, MISSED, UNKNOWN, Score
from .plan import RuleChange
from .replay import Replay


@dataclass
class Side:
    """What one version of a rule did."""

    replay: Replay
    score: Score


@dataclass
class RuleReport:
    change: RuleChange
    old: Side | None = None
    new: Side | None = None
    problem: str = ""  # why it could not be replayed

    @property
    def lost(self):
        """Incidents the old version caught and the new one does not."""
        if self.problem or not self.old:
            return []
        still_caught = self.new.score.caught if self.new else []
        return [incident for incident in self.old.score.caught if incident not in still_caught]


@dataclass
class Report:
    start: int
    end: int
    incidents: list
    rules: list
    unchanged: int = 0
    outside: int = 0  # incidents outside the replayed time range

    @property
    def passed(self):
        """False when an incident is lost, or when a rule could not be checked at all."""
        return not any(rule.problem or rule.lost for rule in self.rules)


def format_time(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M")


def format_duration(seconds):
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds}s"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, rest = divmod(rest, 60)
    parts = [f"{number}{unit}" for number, unit in ((days, "d"), (hours, "h"), (minutes, "m"), (rest, "s")) if number]
    return " ".join(parts[:2])


def _count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _outcome_text(side, incident):
    if side is None:
        return "-"
    outcome = side.score.outcomes[incident]
    if outcome.result == CAUGHT:
        return f"paged after {format_duration(outcome.delay)}" if outcome.delay else "paged at the start"
    return {
        MISSED: "missed",
        ALREADY_FIRING: "missed, was already firing",
        UNKNOWN: "no metrics from that time",
    }[outcome.result]


def _figures(side):
    """The summary row of one version, as text."""
    if side is None:
        return dict.fromkeys(("caught", "pages", "noise", "no_data"), "-")
    known = [outcome for outcome in side.score.outcomes.values() if outcome.result != UNKNOWN]
    return {
        "caught": f"{len(side.score.caught)} of {len(known)}",
        "pages": str(side.score.pages),
        "noise": str(side.score.noise),
        "no_data": str(side.score.no_data_pages),
    }


ROWS = {
    "caught": "Incidents caught",
    "pages": "Pages",
    "noise": "Pages outside incidents",
    "no_data": "Pages for missing data",
}


def _warnings(rule):
    """Things that make the numbers less certain than they look."""
    found = []
    for label, side in (("old", rule.old), ("new", rule.new)):
        if side is None or not side.replay.evaluations:
            continue
        if side.replay.first_data is None:
            found.append(f"The {label} rule never had any data. Check the query and the data source.")
        elif side.replay.without_data > side.replay.evaluations / 100:
            share = 100 * side.replay.without_data / side.replay.evaluations
            found.append(f"The {label} rule had no data in {share:.0f}% of its evaluations.")
    if rule.change.new and rule.change.new.paused:
        found.append("The new rule is paused, so it never pages.")
    return found


def _headline(report):
    problems = [rule for rule in report.rules if rule.problem]
    lines = [
        f"{rule.change.name} would no longer catch: {', '.join(incident.name for incident in rule.lost)}"
        for rule in report.rules
        if rule.lost
    ]
    if problems:
        lines.append(f"{_count(len(problems), 'rule')} could not be replayed")
    if not lines and report.incidents and any(rule.old for rule in report.rules):
        lines.append("No incident is lost")
    return lines


def _scope(report):
    text = (
        f"Replayed {format_time(report.start)} to {format_time(report.end)} UTC "
        f"({format_duration(report.end - report.start)}) against {_count(len(report.incidents), 'incident')}."
    )
    if report.outside:
        text += f" {_count(report.outside, 'incident')} outside that time left out."
    if report.unchanged:
        text += f" {_count(report.unchanged, 'rule')} in the plan with no change to when they fire."
    return text


def _table(rows):
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return ["  " + "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows]


def as_text(report):
    lines = [*_headline(report), _scope(report)]
    for rule in report.rules:
        lines += ["", f"{rule.change.group} / {rule.change.name} ({rule.change.kind})"]
        if rule.problem:
            lines.append(f"  not replayed: {rule.problem}")
            continue
        old, new = _figures(rule.old), _figures(rule.new)
        rows = [("", "old", "new")] + [(title, old[key], new[key]) for key, title in ROWS.items()]
        incidents = (rule.new or rule.old).score.outcomes
        rows += [
            (
                f"{format_time(incident.start)} {incident.name}",
                _outcome_text(rule.old, incident),
                _outcome_text(rule.new, incident),
            )
            for incident in incidents
        ]
        lines += _table(rows)
        lines += [f"  ! {warning}" for warning in _warnings(rule)]
    if not report.rules:
        lines.append("No alert rule changes when it fires.")
    return "\n".join(lines) + "\n"


def _escape(text):
    """Keep rule and incident names from breaking the table or adding markup."""
    for character in "\\`*_[]<>|":
        text = text.replace(character, "\\" + character)
    return " ".join(text.split())


def _arrow(old, new):
    """ "4" when nothing changed, "4 → **9**" when it did."""
    if old == "-" or new == "-":
        return new if old == "-" else f"{old} → removed"
    return new if old == new else f"{old} → **{new}**"


def as_markdown(report):
    lines = ["### Alert backtest", ""]
    icon = "✅" if report.passed else "⚠️"
    for line in _headline(report):
        lines += [f"{icon} {_escape(line)}", ""]
    lines += [_scope(report), ""]
    replayed = [rule for rule in report.rules if not rule.problem]
    if replayed:
        lines.append("| Rule | " + " | ".join(ROWS.values()) + " |")
        lines.append("| --- |" + " --- |" * len(ROWS))
        for rule in replayed:
            old, new = _figures(rule.old), _figures(rule.new)
            cells = [_arrow(old[key], new[key]) for key in ROWS]
            lines.append(f"| {_escape(rule.change.name)} ({rule.change.kind}) | " + " | ".join(cells) + " |")
        lines.append("")
    for rule in replayed:
        outcomes = (rule.new or rule.old).score.outcomes
        if outcomes:
            lines += [f"<details><summary>{_html(rule.change.name)}: each incident</summary>", ""]
            lines += ["| Incident | Started (UTC) | Old rule | New rule |", "| --- | --- | --- | --- |"]
            for incident in outcomes:
                old, new = _outcome_text(rule.old, incident), _outcome_text(rule.new, incident)
                lines.append(f"| {_escape(incident.name)} | {format_time(incident.start)} | {old} | {new} |")
            lines += ["", "</details>", ""]
        lines += [f"- {_escape(rule.change.name)}: {warning}" for warning in _warnings(rule)]
    lines += [
        f"- {_escape(rule.change.name)} was not replayed: {_escape(rule.problem)}"
        for rule in report.rules
        if rule.problem
    ]
    if not report.rules:
        lines.append("No alert rule changes when it fires.")
    return "\n".join(lines).rstrip() + "\n"


def _html(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _side_json(side):
    if side is None:
        return None
    return {
        "pages": [
            {
                "start": format_time(page.start),
                "end": page.end and format_time(page.end),
                "labels": page.labels,
                "no_data": page.no_data,
            }
            for page in side.replay.pages
        ],
        "pages_outside_incidents": side.score.noise,
        "evaluations": side.replay.evaluations,
        "evaluations_without_data": side.replay.without_data,
        "incidents": [
            {"name": incident.name, "result": outcome.result, "delay_seconds": outcome.delay}
            for incident, outcome in side.score.outcomes.items()
        ],
    }


def as_json(report):
    return (
        json.dumps(
            {
                "passed": report.passed,
                "from": format_time(report.start),
                "to": format_time(report.end),
                "unchanged_rules": report.unchanged,
                "rules": [
                    {
                        "group": rule.change.group,
                        "name": rule.change.name,
                        "change": rule.change.kind,
                        "not_replayed": rule.problem or None,
                        "lost_incidents": [incident.name for incident in rule.lost],
                        "old": _side_json(rule.old),
                        "new": _side_json(rule.new),
                    }
                    for rule in report.rules
                ],
            },
            indent=2,
        )
        + "\n"
    )


FORMATS = {"text": as_text, "markdown": as_markdown, "json": as_json}
