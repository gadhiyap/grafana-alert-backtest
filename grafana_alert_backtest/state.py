"""Grafana's alert state machine, one evaluation at a time.

Each set of labels a rule returns is an alert instance with a state of its own. Grafana
differs from Prometheus in what it does when data goes missing, and that is where most
surprises come from:

- The whole query returns nothing: `no_data_state` decides.
- Some series are gone and others are left: the missing ones resolve on their own after
  `missing_series_evals_to_resolve` evaluations, even if they were firing.
"""

import math

from .expressions import NO_LABELS

NORMAL, PENDING, ALERTING, RECOVERING, NO_DATA = "normal", "pending", "alerting", "recovering", "no data"

# Grafana still notifies while an alert is recovering (`keep_firing_for`).
FIRING_STATES = {ALERTING, RECOVERING}


class Instance:
    __slots__ = ("state", "since", "last_seen", "from_no_data")

    def __init__(self):
        self.state = NORMAL
        self.since = None
        self.last_seen = None
        self.from_no_data = False  # the current state comes from missing data, not from a value

    def move(self, state, now):
        self.state, self.since = state, now


class StateMachine:
    def __init__(self, rule):
        self.rule = rule
        self.instances = {}

    def active(self):
        """Labels a recovery threshold applies to: pending or firing because of a real value."""
        return {
            labels
            for labels, instance in self.instances.items()
            if instance.state in (PENDING, ALERTING) and not instance.from_no_data
        }

    def labels_in(self, states):
        return [labels for labels, instance in self.instances.items() if instance.state in states]

    def evaluate(self, now, result, no_data_labels=NO_LABELS):
        """Feed in one evaluation. An empty result, or only nulls, means the rule has no data."""
        if not result:
            result = [(no_data_labels, None)]
        all_missing = all(value is None for _, value in result)

        if all_missing and self.rule.no_data_state != "NoData" and self.instances:
            # The setting applies to every instance there is, so none of them counts as missing.
            for instance in self.instances.values():
                self._update(instance, None, now)
        else:
            for labels, value in result:
                self._update(self.instances.setdefault(labels, Instance()), value, now)

        self._resolve_missing(now)

    def _update(self, instance, value, now):
        instance.last_seen = now
        if value is not None:
            instance.from_no_data = False
            self._on_alerting(instance, now) if value != 0 or math.isnan(value) else self._on_normal(instance, now)
            return

        setting = self.rule.no_data_state
        if setting == "Alerting":
            self._on_alerting(instance, now)
        elif setting == "OK":
            self._on_normal(instance, now)
        elif setting == "KeepLast":
            self._on_keep_last(instance, now)
        else:
            self._on_no_data(instance, now)
        instance.from_no_data = instance.state != NO_DATA

    def _waited_long_enough(self, instance, now):
        return now - instance.since >= self.rule.pending

    def _on_alerting(self, instance, now):
        if instance.state == ALERTING:
            return
        if instance.state == PENDING:
            if self._waited_long_enough(instance, now):
                instance.move(ALERTING, now)
        elif self.rule.pending > 0 and instance.state != RECOVERING:
            instance.move(PENDING, now)
        else:
            instance.move(ALERTING, now)

    def _on_normal(self, instance, now):
        if instance.state == ALERTING and self.rule.keep_firing > 0:
            instance.move(RECOVERING, now)
        elif instance.state == RECOVERING:
            if now - instance.since >= self.rule.keep_firing:
                instance.move(NORMAL, now)
        elif instance.state != NORMAL:
            instance.move(NORMAL, now)

    def _on_no_data(self, instance, now):
        """`no_data_state = "NoData"`: Grafana sends a separate DatasourceNoData alert."""
        if instance.state == NO_DATA:
            return
        if instance.state == PENDING:
            if self._waited_long_enough(instance, now):
                instance.move(NO_DATA, now)
        elif self.rule.pending > 0 and instance.state != RECOVERING:
            instance.move(PENDING, now)
        else:
            instance.move(NO_DATA, now)

    def _on_keep_last(self, instance, now):
        if instance.state == ALERTING:
            return
        if instance.state == PENDING:
            if self._waited_long_enough(instance, now):
                instance.move(ALERTING, now)
        else:
            self._on_normal(instance, now)

    def _resolve_missing(self, now):
        for labels, instance in list(self.instances.items()):
            if instance.last_seen == now:
                continue
            # A no-data alert, or one still waiting to fire, goes as soon as the data is back.
            waiting = instance.state == PENDING and instance.from_no_data and self.rule.no_data_state != "KeepLast"
            quick = instance.state == NO_DATA or waiting
            allowed = 1 if quick else self.rule.missing_evals
            if now - instance.last_seen >= allowed * self.rule.interval:
                del self.instances[labels]
