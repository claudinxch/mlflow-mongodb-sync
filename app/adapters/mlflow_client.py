"""Read-only wrapper around MlflowClient."""
from __future__ import annotations

import mlflow
import requests
from mlflow.entities import Run
from mlflow.entities.model_registry import ModelVersion
from mlflow.exceptions import MlflowException
from mlflow.protos.databricks_pb2 import RESOURCE_DOES_NOT_EXIST, ErrorCode


class MlflowReader:
    def __init__(self, tracking_uri: str):
        self.tracking_uri = tracking_uri.rstrip("/")
        self._client = mlflow.MlflowClient(
            tracking_uri=tracking_uri, registry_uri=tracking_uri
        )

    def get_model_version(self, name: str, version: int) -> ModelVersion:
        """Fetch one version (aliases populated). MlflowException propagates."""
        return self._client.get_model_version(name, str(version))

    def get_run(self, run_id: str | None) -> Run | None:
        if not run_id:
            return None
        try:
            return self._client.get_run(run_id)
        except MlflowException as e:
            if e.error_code == ErrorCode.Name(RESOURCE_DOES_NOT_EXIST):
                return None
            raise

    def list_versions(self, name: str) -> list[ModelVersion]:
        """All versions of a model.

        NOTE: search results may not have `aliases` populated; callers needing
        aliases should re-fetch each with get_model_version().
        """
        escaped = name.replace("'", "''")
        out: list[ModelVersion] = []
        token = None
        while True:
            page = self._client.search_model_versions(
                filter_string=f"name='{escaped}'", page_token=token
            )
            out.extend(page)
            token = page.token
            if not token:
                return out

    def list_registered_model_names(self) -> list[str]:
        names: list[str] = []
        token = None
        while True:
            page = self._client.search_registered_models(page_token=token)
            names.extend(m.name for m in page)
            token = page.token
            if not token:
                return names

    def ping(self) -> bool:
        try:
            return requests.get(f"{self.tracking_uri}/health", timeout=3).ok
        except Exception:
            return False
