"""Write two weeks of invented metrics for an invented shop, in OpenMetrics format.

Every number here is made up. The same seed gives the same file every time.
"""

import random
import sys
from datetime import UTC, datetime

START = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp())
END = int(datetime(2026, 12, 15, tzinfo=UTC).timestamp())
SCRAPE = 60  # seconds

BUCKETS = [0.1, 0.25, 0.5, 1.0, 2.5, 5.0]


def at(day, clock):
    return int(datetime.fromisoformat(f"2026-12-{day:02}T{clock}:00+00:00").timestamp())


# (start, end, share of requests that fail)
ERRORS = [
    (at(3, "10:12"), at(3, "10:58"), 0.35),  # payment provider outage
    (at(6, "14:00"), at(6, "20:00"), 0.03),  # a slow leak
    (at(8, "03:30"), at(8, "03:52"), 0.01),  # database failover
]
# (start, end, typical seconds per request)
SLOW = [
    (at(8, "03:30"), at(8, "03:52"), 0.45),  # database failover
    (at(10, "16:05"), at(10, "17:20"), 1.1),  # bad release
]
# Nobody calls these incidents: a nightly job makes the shop slow and drops a few requests.
for day in (2, 4, 5, 7, 9, 11, 13, 14):
    ERRORS.append((at(day, "02:00"), at(day, "02:14"), 0.07))
for day in (2, 3, 5, 6, 9, 12, 13):
    SLOW.append((at(day, "01:00"), at(day, "01:14"), 0.4))

# The queue worker runs out of memory. It reports for a few minutes, then it is gone.
QUEUE_GROWS, WORKER_DIES, WORKER_BACK = at(12, "22:40"), at(12, "22:44"), at(12, "23:35")


def value_at(periods, time, normal):
    return next((value for start, end, value in periods if start <= time < end), normal)


def simulate():
    """Return {metric family: {labels: [(time, value), ...]}}."""
    random.seed(20261201)
    ok = failed = 0
    buckets, count, total = [0] * len(BUCKETS), 0, 0.0
    requests = {'code="200"': [], 'code="500"': []}
    latency = {f'_bucket{{service="checkout",le="{limit}"}}': [] for limit in [*BUCKETS, "+Inf"]}
    latency |= {'_count{service="checkout"}': [], '_sum{service="checkout"}': []}
    queue = []

    for time in range(START, END + 1, SCRAPE):
        hour = time % 86400 / 3600
        traffic = random.randint(500, 700) if 6 <= hour < 22 else random.randint(200, 300)
        bad = round(traffic * value_at(ERRORS, time, 0.002) * random.uniform(0.8, 1.2))
        ok, failed = ok + traffic - bad, failed + bad
        requests['code="200"'].append((time, ok))
        requests['code="500"'].append((time, failed))

        # 60 sampled requests a minute are enough for a smooth 95th percentile.
        typical = value_at(SLOW, time, 0.12)
        for _ in range(60):
            seconds = random.lognormvariate(0, 0.35) * typical
            count, total = count + 1, total + seconds
            for index, limit in enumerate(BUCKETS):
                buckets[index] += seconds <= limit
        for index, limit in enumerate(BUCKETS):
            latency[f'_bucket{{service="checkout",le="{limit}"}}'].append((time, buckets[index]))
        latency['_bucket{service="checkout",le="+Inf"}'].append((time, count))
        latency['_count{service="checkout"}'].append((time, count))
        latency['_sum{service="checkout"}'].append((time, round(total, 3)))

        if not WORKER_DIES <= time < WORKER_BACK:
            grown = 150 * (time - QUEUE_GROWS) // 60 if QUEUE_GROWS <= time < WORKER_DIES else 0
            queue.append((time, random.randint(5, 40) + grown))
    return requests, latency, queue


def write(file):
    requests, latency, queue = simulate()
    file.write("# TYPE http_requests counter\n")
    for code, samples in requests.items():
        file.writelines(f'http_requests_total{{service="checkout",{code}}} {value} {time}\n' for time, value in samples)
    file.write("# TYPE http_request_duration_seconds histogram\n")
    for suffix, samples in latency.items():
        file.writelines(f"http_request_duration_seconds{suffix} {value} {time}\n" for time, value in samples)
    file.write("# TYPE email_queue_depth gauge\n")
    file.writelines(f"email_queue_depth {value} {time}\n" for time, value in queue)
    file.write("# EOF\n")


if __name__ == "__main__":
    write(sys.stdout)
