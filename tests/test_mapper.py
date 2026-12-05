from datetime import UTC, datetime

import pytest
from mlflow.entities import Metric, Param, Run, RunData, RunInfo
from mlflow.entities.model_registry import ModelVersion, ModelVersionTag

from app.core.mapper import coerce_param, map_model_version, ms_to_utc

SYNCED = datetime(2025, 1, 1, tzinfo=UTC)


def make_run(metrics: dict[str, float] | None = None, params: dict[str, str] | None = None) -> Run:
    info = RunInfo("r1", "0", "u", "FINISHED", 0, 1, "active")
    data = RunData(
        metrics=[Metric(k, v, 0, 0) for k, v in (metrics or {}).items()],
        params=[Param(k, v) for k, v in (params or {}).items()],
    )
    return Run(info, data)


def make_mv(**kw) -> ModelVersion:
    args = dict(name="m", version="3", creation_timestamp=1_700_000_000_000,
                last_updated_timestamp=1_700_000_500_000, run_id="r1")
    args.update(kw)
    return ModelVersion(**args)


def test_full_mapping():
    mv = make_mv(tags=[ModelVersionTag("team", "x")], aliases=["champion"])
    run = make_run(
        {"accuracy": 0.9, "precision": 0.8, "recall": 0.7, "f1_score": 0.75, "loss": 1.0},
        {"lr": "0.01", "epochs": "10", "gpu": "True"},
    )
    doc = map_model_version(mv, run, SYNCED)
    assert doc.name == "m" and doc.version == 3
    assert doc.metrics.model_dump() == {
        "accuracy": 0.9, "precision": 0.8, "recall": 0.7, "f1_score": 0.75}
    assert doc.tags == {"team": "x"}
    assert doc.aliases == ["champion"]
    assert doc.config == {"lr": 0.01, "epochs": 10, "gpu": True}
    assert doc.created_at == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
    assert doc.sync.mlflow_last_updated == datetime(2023, 11, 14, 22, 21, 40, tzinfo=UTC)
    assert doc.sync.synced_at == SYNCED
    assert doc.sync.deleted_at is None
    assert doc.sync.schema_version == 2


def test_missing_metrics_none():
    doc = map_model_version(make_mv(), make_run({"accuracy": 0.5}), SYNCED)
    assert doc.metrics.accuracy == 0.5
    assert doc.metrics.precision is None and doc.metrics.f1_score is None


def test_mlflow_tags_filtered():
    mv = make_mv(tags=[ModelVersionTag("mlflow.user", "a"), ModelVersionTag("k", "v")])
    assert map_model_version(mv, None, SYNCED).tags == {"k": "v"}


def test_aliases_sorted():
    mv = make_mv(aliases=["b", "a", "c"])
    assert map_model_version(mv, None, SYNCED).aliases == ["a", "b", "c"]


def test_run_none():
    doc = map_model_version(make_mv(), None, SYNCED)
    assert doc.metrics.model_dump() == dict.fromkeys(
        ("accuracy", "precision", "recall", "f1_score"))
    assert doc.config == {}


def test_last_updated_falls_back_to_creation():
    doc = map_model_version(make_mv(last_updated_timestamp=None), None, SYNCED)
    assert doc.sync.mlflow_last_updated == doc.created_at


def test_ms_to_utc():
    assert ms_to_utc(None) is None
    d = ms_to_utc(1500)
    assert d == datetime(1970, 1, 1, 0, 0, 1, 500000, tzinfo=UTC)
    assert d.utcoffset().total_seconds() == 0


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("true", True), ("False", False), ("TRUE", True),
        ("None", None), ("null", None),
        ("42", 42), ("-7", -7), ("0.5", 0.5), ("1.0", 1.0), ("1e-3", 0.001),
        ("nan", "nan"), ("inf", "inf"), ("-inf", "-inf"),
        ("adam", "adam"), ("", ""), ("1,2", "1,2"),
    ],
)
def test_coerce_param(raw, expected):
    result = coerce_param(raw)
    assert result == expected
    assert type(result) is type(expected)


@pytest.mark.parametrize(
    "aliases, expected",
    [(["champion"], True), (["challenger", "champion"], True), (["challenger"], False), ([], False), (None, False)],
)
def test_champion_flag(aliases, expected):
    assert map_model_version(make_mv(aliases=aliases), None, SYNCED).champion is expected
