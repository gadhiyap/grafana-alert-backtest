"""Fetch history from Prometheus, or from anything that speaks its query API."""

import base64
import json
import urllib.error
import urllib.parse
import urllib.request

from . import NotReplayable

# Prometheus refuses a range query with more than 11,000 points per series.
MAX_POINTS = 10_000


class Prometheus:
    """`url_for` turns a Grafana data source UID into the base URL to query."""

    def __init__(self, url_for, auth="", timeout=60):
        self.url_for = url_for
        self.timeout = timeout
        self.headers = {"User-Agent": "grafana-alert-backtest"}
        if auth:
            # The Terraform provider reads GRAFANA_AUTH the same way: "user:password" or a token.
            basic = "Basic " + base64.b64encode(auth.encode()).decode()
            self.headers["Authorization"] = basic if ":" in auth else f"Bearer {auth}"
        self._cache = {}

    def query_range(self, datasource_uid, query, start, end, step, per_request=MAX_POINTS):
        """Return {labels: {timestamp: value}}, evaluated at start, start + step, ... up to end."""
        key = (datasource_uid, query, start, end, step)
        if key not in self._cache:
            series = {}
            chunk = step * (max(1, min(per_request, MAX_POINTS)) - 1)
            for chunk_start in range(start, end + 1, chunk + step):
                chunk_end = min(chunk_start + chunk, end)
                for found in self._request(datasource_uid, query, chunk_start, chunk_end, step):
                    points = series.setdefault(frozenset(found["metric"].items()), {})
                    points.update((int(time), float(value)) for time, value in found.get("values", []))
                    if found.get("histograms"):
                        raise NotReplayable("a query returns native histograms, not numbers")
            self._cache[key] = series
        return self._cache[key]

    def _request(self, datasource_uid, query, start, end, step):
        url = self.url_for(datasource_uid) + "/api/v1/query_range"
        body = urllib.parse.urlencode({"query": query, "start": start, "end": end, "step": step}).encode()
        request = urllib.request.Request(url, data=body, headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as error:
            raise NotReplayable(f"the query failed: {_explain(error)}") from error
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            raise ConnectionError(f"cannot read from {url}: {error}") from error
        return answer["data"]["result"]


def _explain(error):
    """Prometheus puts the useful message in the body of the error."""
    try:
        return json.load(error)["error"]
    except (ValueError, KeyError, TypeError):
        return f"HTTP {error.code} from data source"
