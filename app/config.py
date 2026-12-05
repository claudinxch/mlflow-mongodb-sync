from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    mlflow_tracking_uri: str = "http://localhost:5000"
    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db: str = "models"
    mongo_collection: str = "model_versions"
    mlflow_webhook_secret: str = "change-me"
    sync_api_key: str = "change-me"


@lru_cache
def get_settings() -> Settings:
    return Settings()
