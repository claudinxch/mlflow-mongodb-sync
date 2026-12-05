import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import ValidationError

from app.api.deps import get_sync_service
from app.config import Settings, get_settings
from app.core.signature import verify_signature
from app.core.sync import SyncService
from app.schemas.webhook_payload import (
    HANDLED_EVENTS,
    MODEL_EVENTS,
    VERSION_EVENTS,
    WebhookData,
    WebhookPayload,
)

log = logging.getLogger("webhooks")
router = APIRouter()


@router.post("/webhooks/mlflow")
async def mlflow_webhook(
    request: Request,
    settings: Settings = Depends(get_settings),
    service: SyncService = Depends(get_sync_service),
):
    body = await request.body()
    if not verify_signature(
        settings.mlflow_webhook_secret,
        body,
        request.headers.get("X-MLflow-Delivery-Id"),
        request.headers.get("X-MLflow-Timestamp"),
        request.headers.get("X-MLflow-Signature"),
    ):
        raise HTTPException(status_code=401, detail="invalid signature")

    try:
        payload = WebhookPayload.model_validate_json(body)
    except ValidationError:
        raise HTTPException(status_code=400, detail="invalid payload")

    if (payload.entity, payload.action) not in HANDLED_EVENTS:
        return Response(status_code=204)

    try:
        data = WebhookData.model_validate(payload.data)
    except ValidationError:
        raise HTTPException(status_code=400, detail="invalid payload data")

    event = (payload.entity, payload.action)
    trigger = f"webhook:{payload.entity}.{payload.action}"
    if event in VERSION_EVENTS and data.version is None:
        raise HTTPException(status_code=400, detail="payload data has no version")

    try:
        if event in MODEL_EVENTS:
            results = await run_in_threadpool(
                service.sync_registered_model, data.name, trigger=trigger
            )
        else:
            results = [
                await run_in_threadpool(
                    service.sync_model_version, data.name, data.version, trigger=trigger
                )
            ]
    except Exception:
        log.exception("webhook sync failed model=%s version=%s", data.name, data.version)
        raise HTTPException(status_code=503, detail="sync failed")

    return {
        "name": data.name,
        "results": [{"version": r.version, "result": str(r.outcome)} for r in results],
    }
