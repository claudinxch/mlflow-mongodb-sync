import json
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.core.signature import compute_signature
from app.core.sync import SyncOutcome, SyncResult
from app.main import create_app

SECRET = "whsec"
KEY = "k3y"


class FakeService:
    def __init__(self):
        self.calls = []
        self.outcome = SyncOutcome.WRITTEN
        self.exc = None

    def sync_model_version(self, name, version, *, trigger="manual"):
        self.calls.append(("version", name, version, trigger))
        if self.exc:
            raise self.exc
        return SyncResult(name, version, self.outcome)

    def sync_registered_model(self, name, *, trigger="manual"):
        self.calls.append(("model", name))
        return [SyncResult(name, 1, self.outcome)]

    def reconcile(self, *, trigger="reconcile"):
        self.calls.append(("reconcile",))
        return [SyncResult("a", 1, self.outcome), SyncResult("b", 2, self.outcome)]


class FakePing:
    def __init__(self, ok=True):
        self.ok = ok

    def ping(self):
        return self.ok


@pytest.fixture
def svc():
    return FakeService()


@pytest.fixture
def client(svc):
    app = create_app(lifespan_enabled=False)
    app.state.sync_service = svc
    app.state.mlflow_reader = FakePing()
    app.state.mongo_repo = FakePing()
    app.dependency_overrides[get_settings] = lambda: Settings(
        mlflow_webhook_secret=SECRET, sync_api_key=KEY
    )
    return TestClient(app)


def body_for(entity="model_version", action="created", data=None):
    data = data or {"name": "demo-classifier", "version": "1"}
    return json.dumps(
        {"entity": entity, "action": action, "timestamp": "2026-01-01T00:00:00Z", "data": data}
    ).encode()


def post(client, raw, *, ts=None, secret=SECRET, sig=None):
    ts = str(int(time.time())) if ts is None else ts
    sig = sig or compute_signature(secret, "d-1", ts, raw)
    return client.post(
        "/webhooks/mlflow",
        content=raw,
        headers={"X-MLflow-Signature": sig, "X-MLflow-Timestamp": ts, "X-MLflow-Delivery-Id": "d-1"},
    )


def test_valid_webhook(client, svc):
    r = post(client, body_for())
    assert r.status_code == 200
    assert r.json() == {"name": "demo-classifier", "results": [{"version": 1, "result": "written"}]}
    assert svc.calls == [("version", "demo-classifier", 1, "webhook:model_version.created")]


def test_bad_signature(client, svc):
    assert post(client, body_for(), secret="wrong").status_code == 401
    assert svc.calls == []


def test_expired_timestamp(client, svc):
    assert post(client, body_for(), ts=str(int(time.time()) - 1000)).status_code == 401
    assert svc.calls == []


def test_unhandled_event(client, svc):
    r = post(client, body_for("registered_model", "created", {"name": "x"}))
    assert r.status_code == 204
    assert svc.calls == []


def test_tag_event(client, svc):
    r = post(client, body_for("model_version_tag", "set",
                              {"name": "m", "version": "3", "key": "k", "value": "v"}))
    assert r.status_code == 200
    assert svc.calls[0][:3] == ("version", "m", 3)


def test_service_error_503(client, svc):
    svc.exc = RuntimeError("boom")
    assert post(client, body_for()).status_code == 503


def test_not_found_is_200(client, svc):
    svc.outcome = SyncOutcome.NOT_FOUND
    assert post(client, body_for()).status_code == 200


def test_invalid_json_400(client, svc):
    assert post(client, b"not json").status_code == 400
    assert svc.calls == []


def test_sync_requires_key(client):
    assert client.post("/sync/reconcile").status_code == 401
    assert client.post("/sync/x").status_code == 401
    assert client.post("/sync/x/1", headers={"X-API-Key": "bad"}).status_code == 401


def test_reconcile_routing(client, svc):
    r = client.post("/sync/reconcile", headers={"X-API-Key": KEY})
    assert r.status_code == 200
    assert r.json()["count"] == 2
    assert svc.calls == [("reconcile",)]


def test_sync_model(client, svc):
    r = client.post("/sync/x", headers={"X-API-Key": KEY})
    assert r.status_code == 200
    assert r.json() == [{"name": "x", "version": 1, "result": "written"}]


def test_sync_version_ok_and_not_found(client, svc):
    h = {"X-API-Key": KEY}
    assert client.post("/sync/x/5", headers=h).json()["version"] == 5
    svc.outcome = SyncOutcome.NOT_FOUND
    assert client.post("/sync/x/5", headers=h).status_code == 404


def test_sync_upstream_error_503(client, svc):
    svc.exc = RuntimeError("down")
    assert client.post("/sync/x/5", headers={"X-API-Key": KEY}).status_code == 503


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "mlflow": True, "mongo": True}
    client.app.state.mongo_repo = FakePing(False)
    r = client.get("/health")
    assert r.status_code == 503
    assert r.json()["mongo"] is False and r.json()["mlflow"] is True


def test_tag_deleted_syncs_version(client, svc):
    r = post(client, body_for("model_version_tag", "deleted", {"name": "m", "version": "2", "key": "k"}))
    assert r.status_code == 200
    assert svc.calls == [("version", "m", 2, "webhook:model_version_tag.deleted")]


def test_alias_created_syncs_whole_model(client, svc):
    # Moving an alias only notifies the NEW holder; the old holder must be refreshed too.
    r = post(client, body_for("model_version_alias", "created",
                              {"name": "m", "alias": "champion", "version": "5"}))
    assert r.status_code == 200
    assert svc.calls == [("model", "m")]


def test_alias_deleted_without_version_syncs_whole_model(client, svc):
    # Real MLflow alias.deleted payload has no "version".
    r = post(client, body_for("model_version_alias", "deleted", {"name": "m", "alias": "champion"}))
    assert r.status_code == 200
    assert svc.calls == [("model", "m")]


def test_version_event_without_version_400(client, svc):
    r = post(client, body_for("model_version", "created", {"name": "m"}))
    assert r.status_code == 400
    assert svc.calls == []
