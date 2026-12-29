# The same rules with three changes, as a pull request would have them.

terraform {
  required_providers {
    grafana = {
      source  = "grafana/grafana"
      version = "~> 5.0"
    }
  }
}

provider "grafana" {}

locals {
  error_ratio = "sum(rate(http_requests_total{service=\"checkout\",code=\"500\"}[%s])) / sum(rate(http_requests_total{service=\"checkout\"}[%s]))"
  latency_p95 = "histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service=\"checkout\"}[5m])))"
}

resource "grafana_folder" "shop" {
  uid   = "shop"
  title = "Shop"
}

resource "grafana_rule_group" "shop" {
  name             = "shop"
  folder_uid       = grafana_folder.shop.uid
  interval_seconds = 60

  rule {
    uid           = "checkout-errors"
    name          = "Checkout errors"
    condition     = "C"
    for           = "0s" # Two windows instead of a wait: see the math step.
    no_data_state = "NoData"
    annotations   = { summary = "Checkout requests are failing" }

    data {
      ref_id         = "A"
      datasource_uid = "prometheus"
      model = jsonencode({
        refId   = "A"
        expr    = format(local.error_ratio, "5m", "5m")
        instant = true
      })
      relative_time_range {
        from = 600
        to   = 0
      }
    }

    data {
      ref_id         = "B"
      datasource_uid = "prometheus"
      model = jsonencode({
        refId   = "B"
        expr    = format(local.error_ratio, "1h", "1h")
        instant = true
      })
      relative_time_range {
        from = 600
        to   = 0
      }
    }

    data {
      ref_id         = "C"
      datasource_uid = "__expr__"
      model = jsonencode({
        refId      = "C"
        type       = "math"
        expression = "$A > 0.02 && $B > 0.02"
      })
      relative_time_range {
        from = 0
        to   = 0
      }
    }
  }

  rule {
    uid           = "checkout-latency"
    name          = "Checkout latency"
    condition     = "B"
    for           = "18m" # Longer than the nightly job, shorter than a real incident.
    no_data_state = "NoData"
    annotations   = { summary = "Checkout is slow" }

    data {
      ref_id         = "A"
      datasource_uid = "prometheus"
      model = jsonencode({
        refId   = "A"
        expr    = local.latency_p95
        instant = true
      })
      relative_time_range {
        from = 600
        to   = 0
      }
    }

    data {
      ref_id         = "B"
      datasource_uid = "__expr__"
      model = jsonencode({
        refId      = "B"
        type       = "threshold"
        expression = "A"
        conditions = [{ evaluator = { type = "gt", params = [0.5] } }]
      })
      relative_time_range {
        from = 0
        to   = 0
      }
    }
  }

  rule {
    uid           = "email-queue"
    name          = "Email queue"
    condition     = "B"
    for           = "10m"
    no_data_state = "Alerting" # A dead worker reports no queue.
    annotations   = { summary = "Emails are waiting to be sent" }

    data {
      ref_id         = "A"
      datasource_uid = "prometheus"
      model = jsonencode({
        refId   = "A"
        expr    = "email_queue_depth"
        instant = true
      })
      relative_time_range {
        from = 600
        to   = 0
      }
    }

    data {
      ref_id         = "B"
      datasource_uid = "__expr__"
      model = jsonencode({
        refId      = "B"
        type       = "threshold"
        expression = "A"
        conditions = [{ evaluator = { type = "gt", params = [200] } }]
      })
      relative_time_range {
        from = 0
        to   = 0
      }
    }
  }
}
