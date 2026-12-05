import hmac

from fastapi import Depends, Header, HTTPException, Request

from app.config import Settings, get_settings
from app.core.sync import SyncService


def get_sync_service(request: Request) -> SyncService:
    return request.app.state.sync_service


def require_api_key(
    x_api_key: str | None = Header(default=None),
    settings: Settings = Depends(get_settings),
) -> None:
    if not x_api_key or not hmac.compare_digest(
        x_api_key.encode("utf-8"), settings.sync_api_key.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="invalid API key")
