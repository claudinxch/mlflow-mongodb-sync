import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.adapters.mlflow_client import MlflowReader
from app.adapters.mongo_repo import MongoRepo
from app.api import health, sync, webhooks
from app.config import get_settings
from app.core.sync import SyncService

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    reader = MlflowReader(s.mlflow_tracking_uri)
    repo = MongoRepo(s.mongo_uri, s.mongo_db, s.mongo_collection)
    repo.ensure_indexes()
    app.state.mlflow_reader = reader
    app.state.mongo_repo = repo
    app.state.sync_service = SyncService(reader, repo)
    try:
        yield
    finally:
        repo.close()


def create_app(lifespan_enabled: bool = True) -> FastAPI:
    app = FastAPI(title="MLflow → Mongo Sync", lifespan=lifespan if lifespan_enabled else None)
    app.include_router(webhooks.router)
    app.include_router(sync.router)
    app.include_router(health.router)
    return app


app = create_app()
