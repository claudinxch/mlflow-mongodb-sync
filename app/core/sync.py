"""Sync logic: MLflow (source of truth) -> Mongo (read-only projection)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Callable, Protocol

from mlflow.exceptions import MlflowException
from mlflow.protos.databricks_pb2 import RESOURCE_DOES_NOT_EXIST, ErrorCode

from app.core.mapper import map_model_version
from app.schemas.model_document import ModelDocument

log = logging.getLogger("sync")


class MlflowSource(Protocol):
    def get_model_version(self, name: str, version: int): ...
    def get_run(self, run_id: str | None): ...
    def list_versions(self, name: str) -> list: ...
    def list_registered_model_names(self) -> list[str]: ...


class DocumentStore(Protocol):
    def get(self, name: str, version: int) -> dict | None: ...
    def upsert(self, doc: ModelDocument) -> None: ...


class SyncOutcome(StrEnum):
    WRITTEN = "written"
    SKIPPED_STALE = "skipped_stale"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class SyncResult:
    name: str
    version: int
    outcome: SyncOutcome


def _is_not_found(exc: MlflowException) -> bool:
    return exc.error_code == ErrorCode.Name(RESOURCE_DOES_NOT_EXIST)


class SyncService:
    def __init__(
        self,
        mlflow: MlflowSource,
        repo: DocumentStore,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.mlflow = mlflow
        self.repo = repo
        self.clock = clock
        # One lock per (name, version): syncs of the same version run one at a time, so an older
        # fetch can never overwrite a newer one (MLflow delivers events in parallel, e.g. a version's
        # `created` and its first `tag.set` arrive together). Different versions still sync in parallel.
        # In-process only: running several workers/replicas would need a distributed lock.
        self._locks: dict[tuple[str, int], threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, name: str, version: int) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault((name, version), threading.Lock())

    def sync_model_version(self, name: str, version: int, *, trigger: str = "manual") -> SyncResult:
        """Fetch -> map -> stale-write guard -> upsert, serialized per version.

        Other errors propagate (caller maps to 5xx).
        """
        version = int(version)
        with self._lock_for(name, version):
            return self._sync_locked(name, version, trigger)

    def _sync_locked(self, name: str, version: int, trigger: str) -> SyncResult:
        try:
            mv = self.mlflow.get_model_version(name, version)
        except MlflowException as exc:
            if not _is_not_found(exc):
                raise
            return self._done(name, version, SyncOutcome.NOT_FOUND, trigger)

        run = self.mlflow.get_run(mv.run_id)
        doc = map_model_version(mv, run, synced_at=self.clock())

        existing = self.repo.get(name, version)
        if existing is not None:
            current = existing.get("sync", {}).get("mlflow_last_updated")
            # Strictly newer only: tag/alias changes may not bump MLflow's timestamp.
            if current is not None and _as_utc(current) > doc.sync.mlflow_last_updated:
                return self._done(name, version, SyncOutcome.SKIPPED_STALE, trigger)

        self.repo.upsert(doc)
        return self._done(name, version, SyncOutcome.WRITTEN, trigger)

    def sync_registered_model(self, name: str, *, trigger: str = "manual") -> list[SyncResult]:
        # search results don't carry aliases -> re-fetch each version via sync_model_version.
        return [
            self.sync_model_version(name, int(v.version), trigger=trigger)
            for v in self.mlflow.list_versions(name)
        ]

    def reconcile(self, *, trigger: str = "reconcile") -> list[SyncResult]:
        results: list[SyncResult] = []
        for name in self.mlflow.list_registered_model_names():
            results.extend(self.sync_registered_model(name, trigger=trigger))
        return results

    @staticmethod
    def _done(name: str, version: int, outcome: SyncOutcome, trigger: str) -> SyncResult:
        log.info(
            "sync trigger=%s model=%s version=%s result=%s", trigger, name, version, outcome,
            extra={"trigger": trigger, "model": name, "version": version, "result": str(outcome)},
        )
        return SyncResult(name, version, outcome)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
