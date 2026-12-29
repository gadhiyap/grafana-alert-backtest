"""Read the old and new alert rules out of `terraform show -json plan.out`."""

import json
import re
from dataclasses import dataclass, field

from . import NotReplayable

# Grafana marks an expression step (math, reduce, threshold) with one of these.
EXPRESSION_UIDS = {"__expr__", "-100"}

UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}


@dataclass(frozen=True)
class Step:
    """One `data` block of a rule: a query, or an expression over other steps."""

    ref_id: str
    datasource_uid: str
    model: dict = field(hash=False)
    query_type: str = ""
    range_from: int = 0  # seconds before the evaluation
    range_to: int = 0

    @property
    def is_expression(self):
        return self.datasource_uid in EXPRESSION_UIDS


@dataclass(frozen=True)
class Rule:
    """The parts of a Grafana-managed rule that decide when it fires."""

    name: str
    interval: int
    condition: str
    steps: tuple
    pending: float = 0  # `for`
    keep_firing: float = 0  # `keep_firing_for`
    no_data_state: str = "NoData"
    missing_evals: int = 2  # `missing_series_evals_to_resolve`
    paused: bool = False


@dataclass(frozen=True)
class RuleChange:
    """One rule before and after the plan. `None` means it does not exist on that side."""

    group: str
    name: str
    old: Rule | None
    new: Rule | None
    problem: str = ""  # why the rule could not even be read

    @property
    def kind(self):
        if self.problem:
            return "unreadable"
        if self.old is None:
            return "new"
        if self.new is None:
            return "removed"
        return "unchanged" if self.old == self.new else "changed"


def parse_duration(text):
    """Turn a Grafana duration such as "5m", "1h30m", "1d" or "0" into seconds."""
    text = str(text or "0").strip()
    if text == "0":
        return 0.0
    parts = re.findall(r"(\d+(?:\.\d+)?)(ms|[smhdwy])", text)
    if not parts or "".join(number + unit for number, unit in parts) != text:
        raise ValueError(f"cannot read the duration {text!r}")
    return sum(float(number) * UNIT_SECONDS[unit] for number, unit in parts)


def _parse_step(data):
    if not data.get("datasource_uid"):
        raise NotReplayable(f"the data source of query {data.get('ref_id')} is not known until apply")
    if not data.get("model"):
        raise NotReplayable(f"the model of query {data.get('ref_id')} is not known until apply")
    time_range = (data.get("relative_time_range") or [{}])[0]
    return Step(
        ref_id=data["ref_id"],
        datasource_uid=data["datasource_uid"],
        model=json.loads(data["model"]),
        query_type=data.get("query_type") or "",
        range_from=int(time_range.get("from") or 0),
        range_to=int(time_range.get("to") or 0),
    )


def _parse_rule(rule, interval):
    # An unset number arrives as null or 0. Grafana then resolves after 2 missing evaluations.
    return Rule(
        name=rule["name"],
        interval=int(interval),
        condition=rule.get("condition") or "",
        steps=tuple(_parse_step(data) for data in rule.get("data") or []),
        pending=parse_duration(rule.get("for")),
        keep_firing=parse_duration(rule.get("keep_firing_for")),
        no_data_state=rule.get("no_data_state") or "NoData",
        missing_evals=int(rule.get("missing_series_evals_to_resolve") or 2),
        paused=bool(rule.get("is_paused")),
    )


def _alert_rules(group):
    """The alert rules of one side of the change. Recording rules never page, so they are left out."""
    return [rule for rule in (group or {}).get("rule") or [] if not rule.get("record")]


def _pair(old_rules, new_rules):
    """Match old and new rules by UID, then by name, so that a renamed rule is still compared."""
    pairs = []
    waiting = list(old_rules)
    for new in new_rules:
        match = next((old for old in waiting if new.get("uid") and old.get("uid") == new["uid"]), None)
        match = match or next((old for old in waiting if old["name"] == new["name"]), None)
        if match:
            waiting.remove(match)
        pairs.append((match, new))
    return pairs + [(old, None) for old in waiting]


def read_plan(text):
    """Return a RuleChange for every Grafana alert rule in the plan."""
    try:
        plan = json.loads(text)
    except json.JSONDecodeError:
        plan = None
    if not isinstance(plan, dict) or "resource_changes" not in plan:
        raise ValueError("this is not a Terraform plan in JSON; make one with `terraform show -json plan.out`")

    changes = []
    for resource in plan["resource_changes"]:
        if resource.get("type") != "grafana_rule_group" or resource.get("mode") == "data":
            continue
        old_group, new_group = resource["change"].get("before"), resource["change"].get("after")
        group_name = (new_group or old_group)["name"]
        for old, new in _pair(_alert_rules(old_group), _alert_rules(new_group)):
            name = (new or old)["name"]
            try:
                changes.append(
                    RuleChange(
                        group=group_name,
                        name=name,
                        old=old and _parse_rule(old, old_group["interval_seconds"]),
                        new=new and _parse_rule(new, new_group["interval_seconds"]),
                    )
                )
            except (NotReplayable, ValueError, KeyError) as error:
                changes.append(RuleChange(group_name, name, None, None, problem=str(error)))
    return changes
