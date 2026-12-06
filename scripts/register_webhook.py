"""Create (or replace) the MLflow webhook pointing at the sync API, then fire a test event.

Usage: python scripts/register_webhook.py [--url http://localhost:8000/webhooks/mlflow]

--url is where MLflow will POST events, as seen FROM THE MLFLOW SERVER (not from this machine).
"""
import argparse
import os

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

from mlflow import MlflowClient

from app.config import get_settings

WEBHOOK_NAME = "mongo-sync"
EVENTS = [
    "model_version.created",
    "model_version_tag.set",
    "model_version_tag.deleted",
    "model_version_alias.created",
    "model_version_alias.deleted",
]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000/webhooks/mlflow")
    args = p.parse_args()

    s = get_settings()
    client = MlflowClient(tracking_uri=s.mlflow_tracking_uri)
    for wh in client.list_webhooks():
        if wh.name == WEBHOOK_NAME:
            client.delete_webhook(wh.webhook_id)
            print(f"deleted old webhook {wh.webhook_id}")

    wh = client.create_webhook(name=WEBHOOK_NAME, url=args.url, events=EVENTS, secret=s.mlflow_webhook_secret)
    print(f"created webhook {wh.webhook_id} -> {args.url}")
    result = client.test_webhook(wh.webhook_id, event="model_version.created")
    print(f"test delivery: success={result.success} status={result.response_status} error={result.error_message}")


if __name__ == "__main__":
    main()
