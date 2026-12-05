from datetime import datetime

from pydantic import BaseModel

SCHEMA_VERSION = 2  # v2: added `champion`


class Metrics(BaseModel):
    accuracy: float | None = None
    precision: float | None = None
    recall: float | None = None
    f1_score: float | None = None


class SyncInfo(BaseModel):
    schema_version: int = SCHEMA_VERSION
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
