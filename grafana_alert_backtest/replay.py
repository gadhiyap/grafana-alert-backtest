"""Run one rule over a stretch of history, the way Grafana would have at the time."""

from dataclasses import dataclass, field

from . import NotReplayable
from .expressions import Math, Reduce, Threshold
from .plan import parse_duration
from .state import FIRING_STATES, NO_DATA, StateMachine

EXPRESSIONS = {"reduce": Reduce, "threshold": Threshold, "math": Math}


@dataclass
class Page:
    """One stretch of time in which the rule was firing without a break."""

    start: int
    end: int | None  # None: still firing when the replay ended
    labels: dict = field(default_factory=dict)  # of the first instance that fired
    no_data: bool = False  # a DatasourceNoData alert, not the alert itself


@dataclass
class Replay:
    pages: list
    evaluations: int
    without_data: int  # evaluations in which a query returned nothing
    first_data: int | None  # when the rule first had data to look at


class InstantQuery:
    def __init__(self, step, query, ticks, interval, source):
        offset = step.range_to
        series = source.query_range(step.datasource_uid, query, ticks[0] - offset, ticks[-1] - offset, interval)
        self.by_tick = {tick: [] for tick in ticks}
        for labels, points in series.items():
            for time, value in points.items():
                self.by_tick[time + offset].append((labels, value))

    def at(self, tick):
        return self.by_tick[tick]


def _without_name(labels):
    return frozenset((name, value) for name, value in labels if name != "__name__")


class ReducedRange:
    """A range query together with the reduce step that reads it.

    Grafana fetches the last few minutes at every evaluation, often one point a second. Doing
    that for weeks of history would be far too much data, so Prometheus does the reducing here,
    with a subquery that covers exactly the same points.
    """

    FUNCTIONS = {
        "last": "last_over_time({})",
        "mean": "avg_over_time({})",
        "min": "min_over_time({})",
        "max": "max_over_time({})",
        "sum": "sum_over_time({})",
        "count": "count_over_time({})",
        "median": "quantile_over_time(0.5, {})",
    }

    def __init__(self, step, query, reduce, ticks, interval, source):
        if reduce.mode == "replaceNN":
            raise NotReplayable("replacing non-numeric values in a range query is not supported")
        query = f"({query}\n)"  # on its own line, in case the query ends in a comment
        resolution = self._resolution(step, interval)
        length = step.range_from - step.range_to
        # Half a step more, so that the first point is inside whether or not the start counts.
        window = f"[{length * 1000 + resolution * 500}ms:{resolution}s]"
        first, last = ticks[0] - step.range_to, ticks[-1] - step.range_to

        def fetch(function, inner):
            text = function.format(f"({inner}){window}")
            return source.query_range(step.datasource_uid, text, first, last, interval, per_request=86400 // interval)

        # This also shows which series exist. It is the one function that keeps the metric name,
        # and Grafana needs the name when it matches the labels of two results.
        latest = fetch(self.FUNCTIONS["last"], query)
        full_labels = {_without_name(labels): labels for labels in latest}
        values = {}

        def keep(found):
            for labels, points in found.items():
                for time, value in points.items():
                    values[full_labels[_without_name(labels)], time + step.range_to] = value

        if reduce.mode == "strict":
            keep(latest if reduce.name == "last" else fetch(self.FUNCTIONS[reduce.name], query))
            if reduce.name in ("min", "max", "median"):
                # These skip NaN in Prometheus. In Grafana one NaN makes the result NaN.
                with_nan = fetch("count_over_time({}) * NaN", f"{query} != {query}")
                keep(with_nan)
        else:
            # A window with nothing but NaN sums up to 0. Any other reducer gives null.
            nothing = 0.0 if reduce.name in ("sum", "count") else None
            keep({labels: dict.fromkeys(points, nothing) for labels, points in latest.items()})
            keep(fetch(self.FUNCTIONS[reduce.name], f"{query} and abs{query} < Inf"))

        self.by_tick = {tick: [] for tick in ticks}
        for (labels, tick), value in values.items():
            self.by_tick[tick].append((labels, value))

    @staticmethod
    def _resolution(step, interval):
        """The step Grafana would use, in seconds."""
        model = step.model
        try:
            resolution = max((model.get("intervalMs") or 1000) / 1000, parse_duration(model.get("interval")))
        except ValueError as error:
            raise NotReplayable(f"query {step.ref_id}: {error}") from error
        length = step.range_from - step.range_to
        most_points = min(model.get("maxDataPoints") or 43200, 11000)
        if resolution < 1 or resolution % 1 or any(time % resolution for time in (interval, length, step.range_to)):
            raise NotReplayable(f"the step of range query {step.ref_id} does not fit the evaluation interval")
        if length / resolution > most_points:
            raise NotReplayable(f"range query {step.ref_id} covers too many points; Grafana would pick another step")
        return int(resolution)

    def at(self, tick):
        return self.by_tick[tick]


def _fill_in(query, rate_interval):
    """Replace the one Grafana variable we can know, and refuse the others."""
    for variable in ("$__rate_interval", "${__rate_interval}"):
        if variable in query:
            if not rate_interval:
                raise NotReplayable("the query uses $__rate_interval; pass its value with --rate-interval")
            query = query.replace(variable, rate_interval)
    if "$__" in query or "${__" in query:
        raise NotReplayable("the query uses a Grafana variable that is only known at run time")
    return query


def _is_range_query(step):
    """Grafana runs a range query unless the model asks for an instant one."""
    if step.model.get("instant") and step.model.get("range"):
        raise NotReplayable(f"query {step.ref_id} is both an instant and a range query")
    return not step.model.get("instant")


def _query_text(step, rate_interval):
    kind = (step.model.get("datasource") or {}).get("type") or "prometheus"
    if not step.model.get("expr") or step.query_type or "prometheus" not in kind:
        raise NotReplayable(f"query {step.ref_id} is not a Prometheus query")
    return _fill_in(step.model["expr"], rate_interval)


class Evaluator:
    """Computes the condition of a rule at one moment."""

    def __init__(self, rule, ticks, source, rate_interval):
        self.rule = rule
        self.expressions = {step.ref_id: self._expression(step) for step in rule.steps if step.is_expression}
        queries = {step.ref_id: step for step in rule.steps if not step.is_expression}
        texts = {ref_id: _query_text(step, rate_interval) for ref_id, step in queries.items()}
        ranged = {ref_id for ref_id, step in queries.items() if _is_range_query(step)}
        self._check(rule.condition, queries, ranged, above=())

        # Everything above can refuse the rule. Only now does the first request go out.
        self.data = {
            ref_id: InstantQuery(step, texts[ref_id], ticks, rule.interval, source)
            for ref_id, step in queries.items()
            if ref_id not in ranged
        }
        self.origin = {ref_id: ref_id for ref_id in self.data}  # which query each result comes from
        for ref_id, expression in self.expressions.items():
            if isinstance(expression, Reduce) and expression.source in ranged:
                query = expression.source
                self.data[ref_id] = ReducedRange(queries[query], texts[query], expression, ticks, rule.interval, source)
                self.origin[ref_id] = query
        for unread in ranged - set(self.origin.values()):
            raise NotReplayable(f"range query {unread} is used without a reduce step")
        self.datasources = {ref_id: step.datasource_uid for ref_id, step in queries.items()}

    @staticmethod
    def _expression(step):
        kind = step.model.get("type")
        if kind not in EXPRESSIONS:
            raise NotReplayable(f"the expression type {kind!r} is not supported")
        try:
            return EXPRESSIONS[kind](step.model)
        except (KeyError, IndexError, TypeError) as error:
            raise NotReplayable(f"step {step.ref_id} is incomplete") from error

    @staticmethod
    def _sources(expression):
        return expression.sources if isinstance(expression, Math) else [expression.source]

    def _check(self, ref_id, queries, ranged, above):
        """Walk down from the condition and make sure every step can be computed."""
        if ref_id in above:
            raise NotReplayable(f"step {ref_id} depends on itself")
        if ref_id in ranged and not (above and isinstance(self.expressions[above[-1]], Reduce)):
            raise NotReplayable(f"range query {ref_id} is used without a reduce step")
        if ref_id in queries:
            return
        if ref_id not in self.expressions:
            raise NotReplayable(f"the rule refers to step {ref_id!r}, which does not exist")
        for source in self._sources(self.expressions[ref_id]):
            self._check(source, queries, ranged, (*above, ref_id))

    def at(self, tick, active):
        """Return (result, labels for a no-data alert)."""
        results = {ref_id: data.at(tick) for ref_id, data in self.data.items()}
        empty = sorted({self.origin[ref_id] for ref_id, result in results.items() if not result})
        if empty:
            # One silent query is enough: Grafana then ignores what the others returned.
            return [], frozenset({("datasource_uid", self.datasources[empty[0]]), ("ref_id", ",".join(empty))})
        return self._result(self.rule.condition, results, active), frozenset()

    def _result(self, ref_id, results, active):
        if ref_id not in results:
            expression = self.expressions[ref_id]
            inputs = {source: self._result(source, results, active) for source in self._sources(expression)}
            if isinstance(expression, Math):
                results[ref_id] = expression.apply(inputs)
            elif isinstance(expression, Threshold):
                results[ref_id] = expression.apply(inputs[expression.source], active)
            else:
                results[ref_id] = expression.apply(inputs[expression.source])
        return results[ref_id]


class PageLog:
    """Merges the instances of a rule into pages: it is firing while any instance is."""

    def __init__(self, states, no_data):
        self.states, self.no_data = states, no_data
        self.pages = []

    def record(self, tick, machine):
        firing = machine.labels_in(self.states)
        open_page = self.pages[-1] if self.pages and self.pages[-1].end is None else None
        if firing and not open_page:
            first = min(firing, key=sorted)
            self.pages.append(Page(tick, None, dict(sorted(first)), self.no_data))
        elif open_page and not firing:
            open_page.end = tick


def evaluation_times(start, end, interval):
    """Grafana evaluates on multiples of the interval, counted from the Unix epoch."""
    first = -(-start // interval) * interval
    return list(range(first, end + 1, interval))


def replay(rule, start, end, source, rate_interval=""):
    """Replay `rule` from start to end (Unix seconds) and return what it would have done."""
    if rule.paused:
        return Replay([], evaluations=0, without_data=0, first_data=start)
    ticks = evaluation_times(start, end, rule.interval)
    if not ticks:
        raise NotReplayable("the time range is shorter than one evaluation interval")
    evaluator = Evaluator(rule, ticks, source, rate_interval)
    machine = StateMachine(rule)
    alerts, silences = PageLog(FIRING_STATES, False), PageLog({NO_DATA}, True)
    without_data, first_data = 0, None

    for tick in ticks:
        result, no_data_labels = evaluator.at(tick, machine.active())
        if len({labels for labels, _ in result}) != len(result):
            raise NotReplayable("two results have the same labels, which Grafana reports as an error")
        if result:
            first_data = first_data or tick
        else:
            without_data += 1
        machine.evaluate(tick, result, no_data_labels)
        alerts.record(tick, machine)
        silences.record(tick, machine)

    pages = sorted(alerts.pages + silences.pages, key=lambda page: page.start)
    return Replay(pages, len(ticks), without_data, first_data)
