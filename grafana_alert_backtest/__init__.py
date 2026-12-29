"""Replay a Grafana alert rule change over past metrics and past incidents."""

__version__ = "0.1.0"


class NotReplayable(Exception):
    """The rule uses something this tool cannot replay faithfully.

    It is always shown in the report. A rule is never skipped in silence.
    """
