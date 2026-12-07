import threading
import time
from datetime import UTC, datetime

import pytest
from mlflow.entities import Metric, Param, Run, RunData, RunInfo
from mlflow.entities.model_registry import ModelVersion, ModelVersionTag
from mlflow.exceptions import MlflowException
from mlflow.protos.databricks_pb2 import INTERNAL_ERROR, RESOURCE_DOES_NOT_EXIST

from app.core.mapper import map_model_version
from app.core.sync import SyncOutcome, SyncResult, SyncService

NOW = datetime(2025, 6, 1, tzinfo=UTC)
CREATED_MS = 1_700_000_000_000
UPDATED_MS = 1_700_000_500_000
UPDATED_DT = datetime.fromtimestamp(UPDATED_MS / 1000, tz=UTC)


def make_run(metrics=None, params=None, run_id="r1") -> Run:
    info = RunInfo(run_id, "0", "u", "FINISHED", 0, 1, "active")
    data = RunData(
        metrics=[Metric(k, v, 0, 0) for k, v in (metrics or {}).items()],
        params=[Param(k, v) for k, v in (params or {}).items()],
    )
    return Run(info, data)


def make_mv(**kw) -> ModelVersion:
    args = dict(name="m", version="3", creation_timestamp=CREATED_MS,
                last_updated_timestamp=UPDATED_MS, run_id="r1")
    args.update(kw)
    return ModelVersion(**args)


class FakeMlflow:
    def __init__(self, versions=None, runs=None, error=None):
        self.versions = {(mv.name, int(mv.version)): mv for mv in (versions or [])}
        self.runs = runs or {}
        self.error = error

    def get_model_version(self, name, version):
        if self.error:
            raise self.error
        try:
            return self.versions[(name, int(version))]
        except KeyError:
            raise MlflowException("not found", error_code=RESOURCE_DOES_NOT_EXIST)

    def get_run(self, run_id):
        return self.runs.get(run_id) if run_id else None

    def list_versions(self, name):
        return [mv for (n, _), mv in sorted(self.versions.items()) if n == name]

    def list_registered_model_names(self):
        return sorted({n for n, _ in self.versions})


class FakeRepo:
    def __init__(self):
        self.docs = {}
        self.upserts = 0

    def get(self, name, version):
        return self.docs.get((name, version))

    def upsert(self, doc):
        self.upserts += 1
        self.docs[(doc.name, doc.version)] = doc.model_dump()


def build(mvs, runs=None, repo=None, clock=lambda: NOW):
    runs = runs if runs is not None else {"r1": make_run({"accuracy": 0.9}, {"lr": "0.01"})}
    mlflow = FakeMlflow(mvs, runs)
    repo = repo or FakeRepo()
    return SyncService(mlflow, repo, clock), mlflow, repo


def seed(repo, last_updated, **kw):
    doc = map_model_version(make_mv(**kw), None, NOW).model_dump()
    doc["sync"]["mlflow_last_updated"] = last_updated
    repo.docs[("m", 3)] = doc


def test_new_version_written_matches_mapper():
    mv = make_mv(tags=[ModelVersionTag("team", "x")], aliases=["champion"])
    run = make_run({"accuracy": 0.9}, {"lr": "0.01"})
    svc, _, repo = build([mv], {"r1": run})
    res = svc.sync_model_version("m", 3)
    assert res == SyncResult("m", 3, SyncOutcome.WRITTEN)
    assert repo.docs[("m", 3)] == map_model_version(mv, run, NOW).model_dump()
    assert repo.upserts == 1


def test_idempotent_double_sync():
    ticks = iter([NOW, datetime(2025, 7, 1, tzinfo=UTC)])
    svc, _, repo = build([make_mv()], clock=lambda: next(ticks))
    svc.sync_model_version("m", 3)
    first = repo.docs[("m", 3)]
    assert svc.sync_model_version("m", 3).outcome == SyncOutcome.WRITTEN
    second = repo.docs[("m", 3)]
    assert len(repo.docs) == 1
    assert first["sync"]["synced_at"] != second["sync"]["synced_at"]
    for d in (first, second):
        d["sync"].pop("synced_at")
    assert first == second


def test_stale_guard_skips():
    svc, _, repo = build([make_mv()])
    newer = datetime.fromtimestamp((UPDATED_MS + 1000) / 1000, tz=UTC)
    seed(repo, newer)
    res = svc.sync_model_version("m", 3)
    assert res.outcome == SyncOutcome.SKIPPED_STALE
    assert repo.upserts == 0
    assert repo.docs[("m", 3)]["sync"]["mlflow_last_updated"] == newer


def test_equal_timestamp_still_written():
    svc, _, repo = build([make_mv(tags=[ModelVersionTag("new", "tag")])])
    seed(repo, UPDATED_DT)
    assert svc.sync_model_version("m", 3).outcome == SyncOutcome.WRITTEN
    assert repo.upserts == 1
    assert repo.docs[("m", 3)]["tags"] == {"new": "tag"}


def test_older_existing_written():
    svc, _, repo = build([make_mv()])
    seed(repo, datetime.fromtimestamp((UPDATED_MS - 1000) / 1000, tz=UTC))
    assert svc.sync_model_version("m", 3).outcome == SyncOutcome.WRITTEN
    assert repo.upserts == 1


def test_naive_existing_datetime_treated_as_utc():
    svc, _, repo = build([make_mv()])
    seed(repo, UPDATED_DT.replace(tzinfo=None))  # equal -> written
    assert svc.sync_model_version("m", 3).outcome == SyncOutcome.WRITTEN
    # naive and 1s newer than UPDATED_DT (22:21:40 UTC) -> stale
    newer_naive = datetime(2023, 11, 14, 22, 21, 41)
    seed(repo, newer_naive)
    assert svc.sync_model_version("m", 3).outcome == SyncOutcome.SKIPPED_STALE


def test_missing_version_not_found():
    svc, _, repo = build([])
    res = svc.sync_model_version("m", 9)
    assert res == SyncResult("m", 9, SyncOutcome.NOT_FOUND)
    assert repo.upserts == 0


def test_other_mlflow_error_propagates():
    mlflow = FakeMlflow(error=MlflowException("boom", error_code=INTERNAL_ERROR))
    repo = FakeRepo()
    svc = SyncService(mlflow, repo, lambda: NOW)
    with pytest.raises(MlflowException):
        svc.sync_model_version("m", 3)
    assert repo.upserts == 0


def test_string_version():
    svc, _, repo = build([make_mv()])
    res = svc.sync_model_version("m", "3")
    assert res == SyncResult("m", 3, SyncOutcome.WRITTEN)
    assert ("m", 3) in repo.docs


def test_sync_registered_model_all_versions():
    mvs = [make_mv(version=str(v)) for v in (1, 2, 3)] + [make_mv(name="other", version="1")]
    svc, _, repo = build(mvs)
    results = svc.sync_registered_model("m")
    assert [r.version for r in results] == [1, 2, 3]
    assert all(r.outcome == SyncOutcome.WRITTEN for r in results)
    assert set(repo.docs) == {("m", 1), ("m", 2), ("m", 3)}


def test_reconcile_all_models():
    mvs = [make_mv(version="1"), make_mv(version="2"), make_mv(name="other", version="1")]
    svc, _, repo = build(mvs)
    results = svc.reconcile()
    assert len(results) == 3
    assert set(repo.docs) == {("m", 1), ("m", 2), ("other", 1)}


def test_run_id_none():
    svc, _, repo = build([make_mv(run_id=None)])
    assert svc.sync_model_version("m", 3).outcome == SyncOutcome.WRITTEN
    doc = repo.docs[("m", 3)]
    assert doc["config"] == {}
    assert set(doc["metrics"].values()) == {None}


class SlowFirstFetchMlflow(FakeMlflow):
    """The first fetch returns the version as it is *now*, then stalls until released,
    reproducing a `created` event whose fetch happens before a tag is set but finishes last."""

    def __init__(self, mv, runs):
        super().__init__([mv], runs)
        self.first_fetched = threading.Event()
        self.release_first = threading.Event()
        self.calls = 0
        self.calls_guard = threading.Lock()

    def get_model_version(self, name, version):
        with self.calls_guard:
            self.calls += 1
            first = self.calls == 1
        snapshot = super().get_model_version(name, version)
        if first:
            self.first_fetched.set()
            assert self.release_first.wait(5)
        return snapshot


def test_concurrent_syncs_of_same_version_keep_newest_data():
    runs = {"r1": make_run({"accuracy": 0.9}, {"lr": "0.01"})}
    mlflow = SlowFirstFetchMlflow(make_mv(tags=[ModelVersionTag("owner", "a")]), runs)
    repo = FakeRepo()
    svc = SyncService(mlflow, repo, lambda: NOW)

    a = threading.Thread(target=svc.sync_model_version, args=("m", 3))
    a.start()
    assert mlflow.first_fetched.wait(5)  # A holds the old snapshot (owner only)

    # A tag is added in MLflow (same last_updated timestamp), and its event triggers a second sync.
    mlflow.versions[("m", 3)] = make_mv(tags=[ModelVersionTag("owner", "a"), ModelVersionTag("dataset", "d")])
    b = threading.Thread(target=svc.sync_model_version, args=("m", 3))
    b.start()
    time.sleep(0.2)  # without the per-version lock, B would finish here and A would overwrite it
    mlflow.release_first.set()
    a.join(5)
    b.join(5)

    assert repo.docs[("m", 3)]["tags"] == {"owner": "a", "dataset": "d"}


def test_different_versions_are_not_serialized():
    svc, _, _ = build([make_mv()])
    assert svc._lock_for("m", 3) is svc._lock_for("m", 3)
    assert svc._lock_for("m", 3) is not svc._lock_for("m", 4)
