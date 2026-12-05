import logging

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import get_sync_service, require_api_key
from app.core.sync import SyncOutcome, SyncResult, SyncService

log = logging.getLogger("api.sync")
router = APIRouter(prefix="/sync", dependencies=[Depends(require_api_key)])


def _dump(r: SyncResult) -> dict:
    return {"name": r.name, "version": r.version, "result": str(r.outcome)}


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception:
        log.exception("manual sync failed")
        raise HTTPException(status_code=503, detail="upstream error")


# Declared before /{name} so "reconcile" is not captured as a model name.
@router.post("/reconcile")
def reconcile(service: SyncService = Depends(get_sync_service)):
    results = _guard(service.reconcile, trigger="api:reconcile")
    return {"count": len(results), "results": [_dump(r) for r in results]}


@router.post("/{name}/{version}")
def sync_version(name: str, version: int, service: SyncService = Depends(get_sync_service)):
    r = _guard(service.sync_model_version, name, version, trigger="api:version")
    if r.outcome == SyncOutcome.NOT_FOUND:
        raise HTTPException(status_code=404, detail=_dump(r))
    return _dump(r)


@router.post("/{name}")
def sync_model(name: str, service: SyncService = Depends(get_sync_service)):
    results = _guard(service.sync_registered_model, name, trigger="api:model")
    return [_dump(r) for r in results]
