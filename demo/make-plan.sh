#!/bin/sh
# Rebuild demo/plan.json: apply the old rules to a local Grafana, then plan the new ones.
# You only need this after changing demo/terraform. It needs Terraform and jq.
set -eu
cd "$(dirname "$0")/.."
export GRAFANA_URL=http://localhost:3000 GRAFANA_AUTH=admin:admin

docker compose --profile grafana up -d --wait grafana
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

cp demo/terraform/before/main.tf "$work/main.tf"
terraform -chdir="$work" init -input=false
terraform -chdir="$work" apply -input=false -auto-approve
cp demo/terraform/after/main.tf "$work/main.tf"
terraform -chdir="$work" plan -input=false -out=plan.out
# Keep only what the tool reads. A full plan also holds provider settings.
terraform -chdir="$work" show -json plan.out | jq '{format_version, resource_changes}' > demo/plan.json
terraform -chdir="$work" destroy -input=false -auto-approve
