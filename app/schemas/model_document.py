from datetime import datetime

from pydantic import BaseModel

# Optional idea: schema versioning. The document shape is currently a fixed, agreed contract, so it is not versioned.
# If the shape is ever expected to evolve, uncomment SCHEMA_VERSION and the `schema_version` field in SyncInfo.
# Every write then records the version, and readers can find documents still in an old shape
# (e.g. {"sync.schema_version": {"$lt": 2}}) until a reconcile rewrites them. Bump it on every shape change.
# SCHEMA_VERSION = 1


class Metrics(BaseModel):
    accuracy: float | None = None
    precision: float | None = None
    recall: float | None = None
    f1_score: float | None = None


class SyncInfo(BaseModel):
    # schema_version: int = SCHEMA_VERSION  # optional, see the note at the top
    mlflow_last_updated: datetime
    synced_at: datetime
    deleted_at: datetime | None = None


class ModelDocument(BaseModel):
    name: str
    version: int
    metrics: Metrics
    created_at: datetime
    tags: dict[str, str]
    aliases: list[str]
    champion: bool  # True when "champion" is in aliases
    config: dict[str, bool | int | float | str | None]
    sync: SyncInfo
