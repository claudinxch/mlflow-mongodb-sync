#!/usr/bin/env bash
# Local dev MLflow server with webhooks enabled.
# - ENCRYPTION_KEY must be fixed: otherwise each worker/restart generates its own
#   key and can't decrypt stored webhook secrets (500 on list/deliver).
# - ALLOW_PRIVATE_IPS + ALLOWED_SCHEMES=http are DEV ONLY (MLflow ignores
#   REQUESTS_CA_BUNDLE for webhook delivery, so a local CA can't be used).
set -euo pipefail
cd "$(dirname "$0")/.."
export $(grep -E '^MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY=' .env | xargs)
export MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https MLFLOW_DISABLE_AGENT_HINT=1
exec .venv/bin/mlflow server --backend-store-uri sqlite:///mlflow.db --port 5000
