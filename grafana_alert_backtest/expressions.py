"""Grafana's server-side expressions: reduce, threshold and math.

A result is a list of (labels, value) pairs. `labels` is a frozenset of (name, value)
pairs, and a value of None is Grafana's null, which later counts as "no data".
"""

import math
import operator
import re

from . import NotReplayable

NO_LABELS = frozenset()


# --- reduce -----------------------------------------------------------------


def _is_non_number(value):
    return value is None or math.isnan(value) or math.isinf(value)


class Reduce:
    """Turns a time series into one number.

    For a range query, replay.py lets Prometheus do that work. After an instant query there is
    already one value per series, so only the mode matters: what to do with NaN and infinity.
    """

    def __init__(self, model):
        self.source = str(model.get("expression", "")).removeprefix("$")
        self.name = str(model.get("reducer", "")).lower()
        if self.name not in ("last", "mean", "min", "max", "sum", "count", "median"):
            raise NotReplayable(f"the reducer {self.name!r} is not supported")
        settings = model.get("settings") or {}
        self.mode = settings.get("mode") or "strict"
        if self.mode not in ("strict", "dropNN", "replaceNN"):
            raise NotReplayable(f"the reduce mode {self.mode!r} is not supported")
        self.replacement = settings.get("replaceWithValue")

    def apply(self, numbers):
        if self.mode == "dropNN":
            return [(labels, value) for labels, value in numbers if not _is_non_number(value)]
        if self.mode == "replaceNN":
            return [(labels, self.replacement if _is_non_number(value) else value) for labels, value in numbers]
        return numbers


# --- threshold --------------------------------------------------------------

COMPARISONS = {
    "gt": lambda value, limits: value > limits[0],
    "lt": lambda value, limits: value < limits[0],
    "eq": lambda value, limits: value == limits[0],
    "ne": lambda value, limits: value != limits[0],
    "gte": lambda value, limits: value >= limits[0],
    "lte": lambda value, limits: value <= limits[0],
    "within_range": lambda value, limits: limits[0] < value < limits[1],
    "outside_range": lambda value, limits: value < limits[0] or value > limits[1],
    "within_range_included": lambda value, limits: limits[0] <= value <= limits[1],
    "outside_range_included": lambda value, limits: value <= limits[0] or value >= limits[1],
}


class Threshold:
    def __init__(self, model):
        self.source = str(model.get("expression", "")).removeprefix("$")
        conditions = model.get("conditions") or []
        if len(conditions) != 1:
            raise NotReplayable("a threshold needs exactly one condition")
        self.fires = self._comparison(conditions[0]["evaluator"])
        recovery = conditions[0].get("unloadEvaluator")
        self.recovers = self._comparison(recovery) if recovery else None

    @staticmethod
    def _comparison(evaluator):
        kind, limits = evaluator["type"], evaluator["params"]
        if kind not in COMPARISONS:
            raise NotReplayable(f"the threshold type {kind!r} is not supported")
        return lambda value: COMPARISONS[kind](value, limits)

    def apply(self, numbers, active):
        """`active` holds the labels that are already pending or firing.

        With a recovery threshold, those stay on until the recovery condition is true.
        """
        result = []
        for labels, value in numbers:
            if value is None:
                result.append((labels, None))
            elif self.recovers and labels in active:
                result.append((labels, float(not self.recovers(value))))
            else:
                result.append((labels, float(self.fires(value))))
        return result


# --- math -------------------------------------------------------------------

TOKEN = re.compile(
    r"\s*(?:(?P<number>0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    r"|\$(?:\{(?P<braced>[\w\s]+)\}|(?P<variable>\w+))"
    r"|(?P<function>[A-Za-z]\w*)"
    r"|(?P<symbol>\|\||&&|\*\*|==|!=|>=|<=|[-+*/%<>!(),]))"
)

# From the loosest to the tightest. Operators on one level run left to right, `**` included.
PRECEDENCE = [["||"], ["&&"], ["==", "!=", ">", ">=", "<", "<="], ["+", "-"], ["*", "/", "%"], ["**"]]

CONSTANTS = {"nan": math.nan, "inf": math.inf, "infn": -math.inf, "null": None}


def _divide(a, b):
    if b == 0:
        return math.nan if a == 0 else math.copysign(math.inf, a) * math.copysign(1, b)
    return a / b


def _power(a, b):
    try:
        result = a**b
    except OverflowError:
        return math.inf
    except ZeroDivisionError:
        return math.inf
    return math.nan if isinstance(result, complex) else result


def _log(value):
    if value == 0:
        return -math.inf
    return math.nan if value < 0 else math.log(value)


def _remainder(a, b):
    return math.nan if b == 0 or math.isinf(a) else math.fmod(a, b)


def _round_half_away(value):
    return math.copysign(math.floor(abs(value) + 0.5), value)


ARITHMETIC = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": _divide,
    "%": _remainder,
    "**": _power,
    "==": operator.eq,
    "!=": operator.ne,
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "||": lambda a, b: a != 0 or b != 0,
    "&&": lambda a, b: a != 0 and b != 0,
}


def binary(symbol, a, b):
    """One operation on two values, with Grafana's rules for null and NaN."""
    if a is None or b is None:
        return None
    # These two decide on the left side alone, even when the right side is NaN.
    if symbol == "||" and a != 0:
        return 1.0
    if symbol == "&&" and a == 0:
        return 0.0
    # Any other NaN stays NaN. NaN is not 0, so Grafana then treats the rule as firing.
    if math.isnan(a) or math.isnan(b):
        return math.nan
    return float(ARITHMETIC[symbol](a, b))


def _on_number(function):
    """Most functions return NaN for null and leave the infinities to `function`."""
    return lambda value: math.nan if value is None else float(function(value))


def _keep_non_finite(function):
    return _on_number(lambda value: value if math.isnan(value) or math.isinf(value) else function(value))


FUNCTIONS = {
    "abs": _on_number(abs),
    "log": _on_number(lambda value: value if math.isnan(value) else _log(value)),
    "round": _keep_non_finite(_round_half_away),
    "ceil": _keep_non_finite(math.ceil),
    "floor": _keep_non_finite(math.floor),
    "is_nan": _on_number(math.isnan),
    "is_inf": _on_number(math.isinf),
    "is_null": lambda value: float(value is None),
    "is_number": lambda value: float(not _is_non_number(value)),
}


def join(left, right):
    """Pair up two results by labels, the way Grafana does before `$A + $B`.

    Two series match when their labels are equal, or when one set contains the other.
    A series with no match is dropped, which is an easy way to lose an alert.
    """
    pairs = []
    for left_labels, a in left:
        for right_labels, b in right:
            if left_labels == right_labels or left_labels > right_labels:
                pairs.append((left_labels, a, b))
            elif right_labels > left_labels:
                pairs.append((right_labels, a, b))
    if not pairs and len(left) == 1 and len(right) == 1:
        # One series on each side is always combined, and the labels are lost.
        return [(NO_LABELS, left[0][1], right[0][1])]
    return pairs


class Math:
    def __init__(self, model):
        self.text = str(model.get("expression", ""))
        self.sources = []
        self._tokens = self._tokenize(self.text)
        self._position = 0
        self._tree = self._parse_level(0)
        if self._peek()[0] != "end":
            self._fail()

    @staticmethod
    def _tokenize(text):
        tokens, position, text = [], 0, text.rstrip()
        while position < len(text):
            match = TOKEN.match(text, position)
            if not match:
                raise NotReplayable(f"cannot read the math expression {text!r}")
            kind = "variable" if match.lastgroup == "braced" else match.lastgroup
            tokens.append((kind, match[match.lastgroup]))
            position = match.end()
        return tokens + [("end", "")]

    def _fail(self):
        raise NotReplayable(f"cannot read the math expression {self.text!r}")

    def _peek(self):
        return self._tokens[self._position]

    def _take(self, expected=None):
        token = self._peek()
        if expected and token[1] != expected:
            self._fail()
        self._position += 1
        return token

    def _parse_level(self, level):
        """Precedence climbing: each level is a chain of operands from the next, tighter level."""
        if level == len(PRECEDENCE):
            return self._parse_operand()
        node = self._parse_level(level + 1)
        while self._peek()[0] == "symbol" and self._peek()[1] in PRECEDENCE[level]:
            symbol = self._take()[1]
            node = ("binary", symbol, node, self._parse_level(level + 1))
        return node

    def _parse_operand(self):
        kind, text = self._take()
        if kind == "number":
            return ("number", float(int(text, 16)) if text[:2] in ("0x", "0X") else float(text))
        if kind == "variable":
            self.sources.append(text)
            return ("variable", text)
        if kind == "symbol" and text in "!-":
            return ("unary", text, self._parse_operand())
        if kind == "symbol" and text == "(":
            node = self._parse_level(0)
            self._take(")")
            return node
        if kind == "function" and text in CONSTANTS:
            self._take("(")
            self._take(")")
            return ("number", CONSTANTS[text])
        if kind == "function" and text in FUNCTIONS:
            self._take("(")
            node = self._parse_level(0)
            self._take(")")
            return ("function", text, node)
        return self._fail()

    def apply(self, results):
        """`results` maps each ref ID to its list of (labels, value)."""
        return self._walk(self._tree, results)

    def _walk(self, node, results):
        kind = node[0]
        if kind == "number":
            return [(NO_LABELS, node[1])]
        if kind == "variable":
            return results[node[1]]
        if kind == "function":
            return [(labels, FUNCTIONS[node[1]](value)) for labels, value in self._walk(node[2], results)]
        if kind == "unary":
            return [(labels, self._unary(node[1], value)) for labels, value in self._walk(node[2], results)]
        left, right = self._walk(node[2], results), self._walk(node[3], results)
        return [(labels, binary(node[1], a, b)) for labels, a, b in join(left, right)]

    @staticmethod
    def _unary(symbol, value):
        if value is None or math.isnan(value):
            return value
        return -value if symbol == "-" else float(value == 0)
