"""Train a tiny RandomForest on iris and register it as a new version of `demo-classifier`.

Each run creates a new model version with different hyperparameters.
Usage: python -m scripts.register_mock_model [--n-estimators N] [--max-depth D] [--no-register]

--no-register logs the run + model WITHOUT registering it, so you can register it from the MLflow UI.
"""
import argparse
import os
import random

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

import mlflow
from mlflow import MlflowClient
from sklearn.datasets import load_iris
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, f1_score, precision_score, recall_score
from sklearn.model_selection import train_test_split

from app.config import get_settings

MODEL_NAME = "demo-classifier"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--n-estimators", type=int, default=random.choice([10, 50, 100, 200]))
    p.add_argument("--max-depth", type=int, default=random.choice([2, 3, 5, 8]))
    p.add_argument("--random-state", type=int, default=42)
    p.add_argument("--no-register", action="store_true", help="log the model but do not register it")
    args = p.parse_args()

    mlflow.set_tracking_uri(get_settings().mlflow_tracking_uri)
    mlflow.set_experiment("demo-classifier")

    X, y = load_iris(return_X_y=True)
    X_tr, X_te, y_tr, y_te = train_test_split(X, y, test_size=0.3, random_state=args.random_state)
    params = {"n_estimators": args.n_estimators, "max_depth": args.max_depth, "random_state": args.random_state}

    with mlflow.start_run() as run:
        model = RandomForestClassifier(**params).fit(X_tr, y_tr)
        pred = model.predict(X_te)
        mlflow.log_params(params)
        mlflow.log_metrics({
            "accuracy": accuracy_score(y_te, pred),
            "precision": precision_score(y_te, pred, average="macro"),
            "recall": recall_score(y_te, pred, average="macro"),
            "f1_score": f1_score(y_te, pred, average="macro"),
        })
        mlflow.set_tags({"owner": "ai-team", "dataset": "iris"})
        # We trained this model ourselves in this process, so its tree type is safe to trust.
        info = mlflow.sklearn.log_model(
            model,
            name="model",
            registered_model_name=None if args.no_register else MODEL_NAME,
            skops_trusted_types=["sklearn.tree._tree.Tree"],
        )

    if args.no_register:
        print(f"logged run {run.info.run_id} (model NOT registered) params={params}")
        print(f"register it in the UI: {mlflow.get_tracking_uri()}/#/experiments/{run.info.experiment_id}/runs/{run.info.run_id}")
        return

    # Run tags are NOT copied to the model version -> set version tags explicitly.
    version = info.registered_model_version
    client = MlflowClient()
    client.set_model_version_tag(MODEL_NAME, version, "owner", "ai-team")
    client.set_model_version_tag(MODEL_NAME, version, "dataset", "iris")
    print(f"registered {MODEL_NAME} v{version} (run {run.info.run_id}) params={params}")


if __name__ == "__main__":
    main()
