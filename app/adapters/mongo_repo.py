from __future__ import annotations

from datetime import timezone
from typing import TYPE_CHECKING

from pymongo import ASCENDING, MongoClient

if TYPE_CHECKING:
    from app.schemas.model_document import ModelDocument


class MongoRepo:
    def __init__(self, uri: str, db: str, collection: str):
        self._client = MongoClient(
            uri, tz_aware=True, tzinfo=timezone.utc, serverSelectionTimeoutMS=3000
        )
        self._coll = self._client[db][collection]

    def ensure_indexes(self) -> None:
        self._coll.create_index(
            [("name", ASCENDING), ("version", ASCENDING)],
            unique=True,
            name="name_version_unique",
        )

    def get(self, name: str, version: int) -> dict | None:
        return self._coll.find_one({"name": name, "version": version}, {"_id": 0})

    def upsert(self, doc: "ModelDocument") -> None:
        self._coll.update_one(
            {"name": doc.name, "version": doc.version},
            {"$set": doc.model_dump()},
            upsert=True,
        )

    def ping(self) -> bool:
        try:
            self._client.admin.command("ping")
            return True
        except Exception:
            return False

    def close(self) -> None:
        self._client.close()
