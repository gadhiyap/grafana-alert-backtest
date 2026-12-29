"""Read the list of past incidents and score a replay against it."""

import csv
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatch


@dataclass(frozen=True)
class Incident:
    name: str
    start: int
    end: int
    rules: tuple = ()  # name patterns of the rules that should catch it; empty means all

    def concerns(self, rule_name):
        return not self.rules or any(fnmatch(rule_name, pattern) for pattern in self.rules)


def parse_time(text):
    """Read an ISO 8601 time. Without a time zone it counts as UTC."""
    time = datetime.fromisoformat(text.strip())
    return int((time if time.tzinfo else time.replace(tzinfo=UTC)).timestamp())


def read_incidents(file):
    """Read a CSV with the columns name, start, end and, if wanted, rules (separated by ;)."""
    reader = csv.DictReader(file)
    missing = {"name", "start", "end"} - set(reader.fieldnames or [])
    if missing:
        raise ValueError(f"the incident file has no column {', '.join(sorted(missing))}")
    incidents = []
    for row in reader:
        try:
            start, end = parse_time(row["start"]), parse_time(row["end"])
        except (ValueError, AttributeError) as error:
            raise ValueError(f"line {reader.line_num} of the incident file: {error}") from error
        if end < start:
            raise ValueError(f"line {reader.line_num} of the incident file: it ends before it starts")
        rules = tuple(rule.strip() for rule in (row.get("rules") or "").split(";") if rule.strip())
        incidents.append(Incident(row["name"].strip(), start, end, rules))
    return sorted(incidents, key=lambda incident: incident.start)


# What a rule did about one incident.
CAUGHT, MISSED, ALREADY_FIRING, UNKNOWN = "caught", "missed", "already firing", "no history"


@dataclass(frozen=True)
class Outcome:
    result: str
    delay: int | None = None  # seconds from the start of the incident to the page, never below 0


@dataclass(frozen=True)
class Score:
    outcomes: dict  # Incident -> Outcome, only for the incidents this rule should catch
    pages: int
    noise: int  # pages that belong to no incident at all
    no_data_pages: int  # how many of `pages` say "no data"

    @property
    def caught(self):
        return [incident for incident, outcome in self.outcomes.items() if outcome.result == CAUGHT]


def _outcome(incident, replay, tolerance, empty_is_healthy):
    if not empty_is_healthy and (replay.first_data is None or replay.first_data > incident.end):
        # The metrics do not reach back that far, so silence proves nothing.
        return Outcome(UNKNOWN)
    during = [
        page for page in replay.pages if page.start <= incident.end and (page.end is None or page.end > incident.start)
    ]
    fresh = [page for page in during if page.start >= incident.start - tolerance]
    if fresh:
        return Outcome(CAUGHT, max(0, fresh[0].start - incident.start))
    # An alert that has been on for hours tells nobody that something new broke.
    return Outcome(ALREADY_FIRING if during else MISSED)


def _is_noise(page, incidents, tolerance):
    """A page is noise when it overlaps no incident, give or take the tolerance."""
    return not any(
        page.start <= incident.end + tolerance and (page.end is None or page.end >= incident.start - tolerance)
        for incident in incidents
    )


def score(rule_name, replay, incidents, tolerance, empty_is_healthy=False):
    """`tolerance` is in seconds. A page may come that much before an incident and still count.

    `empty_is_healthy` is for rules with `no_data_state = "OK"`. Those often filter inside the
    query (`errors > 5`), so an empty result is normal and does not mean that history is missing.
    """
    return Score(
        outcomes={
            incident: _outcome(incident, replay, tolerance, empty_is_healthy)
            for incident in incidents
            if incident.concerns(rule_name)
        },
        pages=len(replay.pages),
        # Pages during somebody else's incident are not noise, so this looks at every incident.
        noise=sum(_is_noise(page, incidents, tolerance) for page in replay.pages),
        no_data_pages=sum(page.no_data for page in replay.pages),
    )
