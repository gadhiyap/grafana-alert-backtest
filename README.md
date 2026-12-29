# grafana-alert-backtest

Before you merge a change to a Grafana alert, see what it would have done. This tool takes the old and the new version of each rule from a Terraform plan, replays both over your past metrics, and checks them against a list of your past incidents:

- Which incidents would the rule have caught, and how fast?
- Which would it have missed?
- How often would it have paged for nothing?

This is the output for the sample data in this repository, as a comment on a pull request would show it:

> ### Alert backtest
>
> ⚠️ Checkout latency would no longer catch: Database failover
>
> Replayed 2026-12-01 06:00 to 2026-12-15 00:00 UTC (13d 18h) against 5 incidents.
>
> | Rule | Incidents caught | Pages | Pages outside incidents | Pages for missing data |
> | --- | --- | --- | --- | --- |
> | Checkout errors (changed) | 1 of 2 → **2 of 2** | 9 → **2** | 8 → **0** | 0 |
> | Checkout latency (changed) | 2 of 2 → **1 of 2** | 9 → **1** | 7 → **0** | 0 |
> | Email queue (changed) | 0 of 1 → **1 of 1** | 0 → **1** | 0 | 0 |

The second rule is the reason this exists. Raising its threshold and its wait got rid of seven false pages, and also of the page for a real incident. In a diff, that change looks like an improvement.

## Try it

You need Docker with Compose and Python 3.11 or later. There is nothing to install.

```bash
git clone https://github.com/gadhiyap/grafana-alert-backtest
cd grafana-alert-backtest
demo/run.sh
```

It loads two weeks of invented metrics into a local Prometheus and replays [three rule changes](demo/terraform/after/main.tf) against [five invented incidents](demo/incidents.csv). One of the three:

```
shop / Checkout errors (changed)
                                                 old              new
  Incidents caught                               1 of 2           2 of 2
  Pages                                          9                2
  Pages outside incidents                        8                0
  Pages for missing data                         0                0
  2026-12-03 10:12 Payment provider outage       paged after 10m  paged after 3m
  2026-12-06 14:00 Slow leak of failed payments  missed           paged after 39m
```

`docker compose down -v` removes everything again.

## Use it on your own rules

Install it:

```bash
pipx install git+https://github.com/gadhiyap/grafana-alert-backtest
```

Write down when things really broke, in a CSV file. Times without a zone are UTC. `rules` is optional: it says which rules should catch the incident, by name, with `*` as a wildcard and `;` between names. Without it, every rule should.

```csv
name,start,end,rules
Payment provider outage,2026-12-03T10:12:00Z,2026-12-03T10:58:00Z,Checkout errors
```

Then make a plan and replay it:

```bash
terraform plan -out=plan.out
terraform show -json plan.out > plan.json

export GRAFANA_AUTH=...   # a service account token, the same variable the Terraform provider uses
grafana-alert-backtest plan.json --grafana-url https://grafana.example.com --incidents incidents.csv --from 30d
```

It asks Grafana for the data of each rule's own data source, so it needs a token that may query them. It only reads. To skip Grafana and ask one Prometheus directly, use `--prometheus-url`.

| Option | |
| --- | --- |
| `--from`, `--to` | the time to replay: a date, or how far back, like `30d` (default: the last 30 days) |
| `--format` | `text`, `markdown` for a pull request, or `json` with every single page |
| `--check` | exit with 1 if a change loses an incident, or if a rule could not be replayed |
| `--tolerance` | how long before an incident a page still counts as catching it, and how long after it a page is not noise (default `10m`) |
| `--rate-interval` | the value for `$__rate_interval`, if your queries use it |
| `--all` | also replay the rules that do not change, to see how your alerts are doing today |

[examples/pull-request.yml](examples/pull-request.yml) is a GitHub Actions workflow that puts the report on a pull request.

## Why Grafana rules need their own tool

A Grafana-managed rule is not a Prometheus rule with another syntax. It is a small pipeline of queries and expressions, and it has its own ideas about missing data:

- **The query returns nothing.** `no_data_state` decides: fire, resolve, keep the last state, or send a separate "no data" alert. Some of the most painful misses come from here. The third sample rule watches a worker that dies and takes its metric with it. The old version says `OK` for no data, so it never pages.
- **One series disappears and others stay.** `no_data_state` does not apply. The alert for that series resolves by itself after two evaluations, even if it was firing.
- **NaN is firing** in a math expression, but not in a threshold.
- **`$A > $B` drops series** whose labels do not match, without an error.

The replay follows these rules, and shows them in the result.

## How do I know the replay is right?

Grafana has a backtest API of its own. It is experimental and off by default, but it runs the real alerting engine, so it makes a good referee. `tests/grafana/compare.py` sends the same rules to Grafana 13.4 and to this tool, over random metrics with gaps and NaN values, and compares every state change of every alert instance.

**All 73 rules give the same result**: each `no_data_state`, waits, `keep_firing_for`, missing series, thresholds, math, and range queries with each reducer.

Grafana's backtest ignores recovery thresholds, so `tests/grafana/live.py` checks those against six rules that run live in Grafana for four minutes. Those agree at every evaluation too.

```bash
python3 -m unittest discover -t . -s tests   # 60 quick tests, no Docker
python3 tests/grafana/compare.py --keep      # about a minute, needs Docker
python3 tests/grafana/live.py                # four minutes, after compare.py --keep
```

## How it counts

- **A page** starts when the first instance of a rule fires and ends when the last one stops. It is not the number of notifications: grouping, silences, mute timings and repeats are not replayed.
- **Caught** means that a page started during the incident, or up to 10 minutes before it. A rule that was already firing for hours has not caught anything, and the report says so.
- **Outside incidents** means that the page overlaps no incident in your file, not even another rule's. It is only noise if your list is complete.
- **No metrics from that time** means that the history does not reach back to the incident. It does not count as a miss.

## What is left out

A rule that cannot be replayed is always listed, with the reason, and fails `--check`. These are:

- **Other data sources**, such as Loki or SQL. Only Prometheus and what speaks its query API.
- **Classic conditions, resample and SQL expressions.**
- **Range queries that replace NaN with a number**, or that read more than 11,000 points per evaluation.

And some things are different from the real past:

- **Late data.** Prometheus only has what arrived in the end. A sample that came in late looks as if it had been on time.
- **Failed queries.** History does not record when the data source was down, so `exec_err_state` is not replayed.
- **Jitter.** Grafana spreads evaluations over the interval. The replay evaluates on the exact minute, so times can be off by up to one interval.
- **State from before the replay.** It starts with nothing firing.

## Similar tools

- [alert-backtest](https://github.com/gkoufie1/alert-backtest) and [alert-tuner](https://github.com/adiac-dev/alert-tuner) also score alerts against incidents. Both read Prometheus rule files. alert-tuner suggests a better threshold too, which this tool does not.
- [alertreplay](https://github.com/steved/alertreplay) replays a Prometheus rule and compares two rule files, without incidents.
- [pint](https://github.com/cloudflare/pint) checks Prometheus rules for mistakes, and can tell how often a rule would have fired.

If your alerts are Prometheus rule files, use one of those. This one is for alerts that live in Grafana and are managed with Terraform.

## How it works

| File | What it does |
| --- | --- |
| [plan.py](grafana_alert_backtest/plan.py) | reads the old and new rules from the plan |
| [prometheus.py](grafana_alert_backtest/prometheus.py) | fetches the history, in pieces that Prometheus accepts |
| [expressions.py](grafana_alert_backtest/expressions.py) | reduce, threshold and math |
| [state.py](grafana_alert_backtest/state.py) | the state of each alert instance, one evaluation at a time |
| [replay.py](grafana_alert_backtest/replay.py) | runs a rule over the history with the three above |
| [incidents.py](grafana_alert_backtest/incidents.py) | reads the incidents and scores a replay |
| [report.py](grafana_alert_backtest/report.py) | text, Markdown and JSON |

It uses only the Python standard library.

This project is not affiliated with Grafana Labs. All sample metrics, rules and incidents are invented.
