from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


def _ping(obj) -> bool:
    try:
        return bool(obj.ping())
    except Exception:
        return False


@router.get("/health")
def health(request: Request):
    mlflow_ok = _ping(request.app.state.mlflow_reader)
    mongo_ok = _ping(request.app.state.mongo_repo)
    body = {"status": "ok" if mlflow_ok and mongo_ok else "degraded", "mlflow": mlflow_ok, "mongo": mongo_ok}
    return JSONResponse(body, status_code=200 if mlflow_ok and mongo_ok else 503)
