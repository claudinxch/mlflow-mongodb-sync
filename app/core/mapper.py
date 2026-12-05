"""Pure mapping from MLflow entities to ModelDocument. No I/O."""

from datetime import UTC, datetime

from app.schemas.model_document import Metrics, ModelDocument, SyncInfo

METRIC_KEYS = ("accuracy", "precision", "recall", "f1_score")


def ms_to_utc(ms: int | None) -> datetime | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def coerce_param(value: str) -> bool | int | float | str | None:
    s = value.strip()
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if s in ("None", "null"):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    if low.lstrip("+-") in ("nan", "inf", "infinity"):
        return value
    try:
        return float(s)
    except ValueError:
        return value


def map_model_version(mv, run, synced_at: datetime) -> ModelDocument:
    if run is not None:
        run_metrics = run.data.metrics
        params = run.data.params
    else:
        run_metrics, params = {}, {}
    created_at = ms_to_utc(mv.creation_timestamp)
    last_updated = ms_to_utc(mv.last_updated_timestamp or mv.creation_timestamp)
    return ModelDocument(
        name=mv.name,
        version=int(mv.version),
        metrics=Metrics(**{k: run_metrics.get(k) for k in METRIC_KEYS}),
        created_at=created_at,
        tags={k: v for k, v in (mv.tags or {}).items() if not k.startswith("mlflow.")},
        aliases=sorted(mv.aliases or []),
        champion="champion" in (mv.aliases or []),
        config={k: coerce_param(v) for k, v in params.items()},
        sync=SyncInfo(mlflow_last_updated=last_updated, synced_at=synced_at),
    )
