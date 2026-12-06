# MLflow → Mongo Sync Service — Plan (v1)

> **Historical document.** This is the original implementation plan, kept to show how the design decisions were made.
> Some details are out of date (for example the `certs/` folder and mkcert, dropped when HTTPS webhooks proved
> unworkable with a local CA). For the current state, see the [README](../README.md) and the [code walkthrough](../CODE_WALKTHROUGH.md).

## Goal
When the AI team registers a model version in MLflow, a document in the data team's format is created/updated in MongoDB automatically. MLflow is the source of truth; Mongo is a read-only projection written only by this service.

## Decisions (locked)
| Topic | Decision |
|---|---|
| Language / framework | Python 3.12 + FastAPI |
| Trigger | MLflow webhooks (primary) + manual sync/reconcile endpoints |
| Document shape | One document per model version |
| Unique key | `(name, version)` — compound unique index, `version` stored as int (maps to MLflow's registered model name + model version) |
| Events handled | `model_version.created`, `model_version_tag.set/deleted` (sync that version), `model_version_alias.created/deleted` (sync the whole model: alias moves only notify the new holder; alias.deleted has no version) |
| Event handling | Event is a trigger only → always re-fetch from MLflow, then upsert |
| Processing | Inline in the request (no queue, no BackgroundTasks); failure → 5xx so MLflow retries |
| Stale-write guard | Skip upsert only if Mongo has a strictly newer `sync.mlflow_last_updated` (equal must still write — tag/alias changes may not bump MLflow's timestamp) |
| Deletions | Soft delete (`deleted_at`) — detected only by reconcile (TODO) |
| Scheduling | None in v1. Daily full reconcile at 03:00 is a TODO |

## Stack & versions
- **MLflow**: must be **≥ 3.3** (webhooks were introduced in 3.3). **Pin the same version the AI team's server runs** (`mlflow --version` on their server / check the UI footer). If unknown, use the latest stable 3.x and pin it.
- **MLflow backend**: SQLite (`sqlite:///mlflow.db`) — webhooks don't work with the file backend.
- **Mongo**: `mongo:7` in Docker.
- **Python libs**: `fastapi`, `uvicorn[standard]`, `mlflow` (pinned), `pymongo`, `pydantic-settings`, `pytest`, `httpx`, `scikit-learn` (mock model only).
- **Env/package manager**: `uv` (or pip + venv).
- **Webhook transport (dev)**: plain HTTP via `MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https` — Phase 2 spike showed MLflow ignores `REQUESTS_CA_BUNDLE` for webhooks, so a local CA cannot work. Prod: publicly trusted cert.

## Repo layout
```
mlflow-mongo-sync/
  app/
    main.py                 # FastAPI app, routers, startup (create index)
    config.py               # pydantic-settings
    api/
      webhooks.py           # POST /webhooks/mlflow
      sync.py               # POST /sync/{name}, /sync/{name}/{version}, /sync/reconcile
      health.py             # GET /health
    core/
      sync.py               # sync_model_version(), sync_registered_model(), reconcile()
      mapper.py             # MLflow entities -> ModelDocument (pure function)
      signature.py          # webhook HMAC verification
    adapters/
      mlflow_client.py      # read-only wrapper around MlflowClient
      mongo_repo.py         # upsert / get / ensure_indexes
    schemas/
      model_document.py     # Pydantic contract with the data team (+ schema_version)
      webhook_payload.py    # incoming payload models
  scripts/
    register_mock_model.py  # trains + registers a dummy model (new version each run)
    register_webhook.py     # creates the webhook in MLflow + test_webhook()
  tests/
    test_mapper.py
    test_signature.py
    test_sync.py            # with fake adapters
  certs/                    # gitignored (mkcert output)
  docker-compose.yml
  Dockerfile
  .env.example
  pyproject.toml
  README.md
```

## Config (.env)
```
MLFLOW_TRACKING_URI=http://localhost:5000
MONGO_URI=mongodb://localhost:27017
MONGO_DB=models
MONGO_COLLECTION=model_versions
MLFLOW_WEBHOOK_SECRET=change-me
SYNC_API_KEY=change-me          # protects manual /sync endpoints
```

## Phases

### Phase 0 — Setup
- Repo, `pyproject.toml`, `.env.example`, `.gitignore` (certs, .env, mlflow.db, mlruns).
- `docker-compose.yml` with **Mongo only** for now.
- ✅ Done when: `docker compose up mongo` works and you can connect with Compass/mongosh.

### Phase 1 — MLflow + mock model
- Run MLflow locally (host, not Docker, for dev):
  `mlflow server --backend-store-uri sqlite:///mlflow.db --port 5000`
- `scripts/register_mock_model.py`: tiny sklearn model, logs params + metrics + a tag, registers under a fixed name (e.g. `demo-classifier`) → each run creates a new version.
- ✅ Done when: versions appear in the MLflow UI and `MlflowClient().list_webhooks()` doesn't error (confirms webhook support).

### Phase 2 — Webhook spike (do this early — highest risk)
- `mkcert -install && mkcert localhost 127.0.0.1` → certs in `certs/`.
- Minimal FastAPI endpoint that logs the raw body + headers, served with
  `uvicorn app.main:app --port 8443 --ssl-certfile certs/localhost+1.pem --ssl-keyfile certs/localhost+1-key.pem`
- Restart MLflow with:
  `MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true` and `REQUESTS_CA_BUNDLE="$(mkcert -CAROOT)/rootCA.pem"`
- `scripts/register_webhook.py` → create webhook to `https://localhost:8443/webhooks/mlflow` + `test_webhook()`.
- ✅ Done when: registering a mock model version hits the endpoint and you can see the real payload + `X-MLflow-*` headers.
- ❌ If blocked: fall back to manual/reconcile triggers only; nothing else in the plan changes.

### Phase 3 — Contract (mocked schema v1)
Target document:
```json
{
  "name": "demo-classifier",
  "version": 3,
  "metrics": { "accuracy": 0.94, "precision": 0.92, "recall": 0.95, "f1_score": 0.93 },
  "created_at": "2026-12-05T14:02:11Z",
  "tags": { "owner": "ai-team", "dataset": "v2" },
  "aliases": ["champion"],
  "config": { "n_estimators": 100, "max_depth": 5, "random_state": 42 },
  "sync": {
    "schema_version": 1,
    "mlflow_last_updated": "2026-12-05T14:02:11Z",
    "synced_at": "2026-12-05T14:02:12Z",
    "deleted_at": null
  }
}
```
Mapping:
| Field | Source |
|---|---|
| `name` | `ModelVersion.name` |
| `version` | `int(ModelVersion.version)` |
| `metrics` | run metrics, fixed keys `accuracy, precision, recall, f1_score`; missing → `null` |
| `created_at` | `ModelVersion.creation_timestamp` (ms → UTC datetime) |
| `tags` | model version tags, excluding `mlflow.*` system tags (mock script must set them with `set_model_version_tag`; run tags are NOT copied to versions) |
| `aliases` | `ModelVersion.aliases`, sorted |
| `champion` | `"champion" in aliases` (schema v2) |
| `config` | run params, coerced from string → bool / int / float when possible |
| `sync.*` | service metadata, not part of the data team's contract |

- `scripts/register_mock_model.py` must log exactly those 4 metrics and the model's hyperparameters as params.
- ✅ Done when: the schema is implemented as above. Contract is **provisional** — data team can change it after the demo (bump `schema_version`).

### Phase 4 — Core
- `adapters/mlflow_client.py`: `get_model_version`, `get_run`, `list_versions(name)`, `list_registered_models()`.
- `adapters/mongo_repo.py`: `ensure_indexes()`, `get(name, version)`, `upsert(doc)`.
- `core/mapper.py`: pure function → `ModelDocument`.
- `core/sync.py`:
  - `sync_model_version(name, version)` → fetch → map → stale-write guard → upsert.
  - `sync_registered_model(name)` → loop versions.
  - `reconcile()` → loop all registered models.
- Tests: mapper (pure), sync with fake adapters (idempotency + stale-write guard).
- ✅ Done when: tests pass and calling `sync_model_version` from a shell writes the doc to Mongo.

### Phase 5 — API
- `POST /webhooks/mlflow`: verify signature (HMAC-SHA256, `v1,` prefix, 5-min timestamp window) → 401 if invalid; ignore unhandled events (204); call `sync_model_version`; on failure → 503.
- `POST /sync/{name}/{version}`, `POST /sync/{name}`, `POST /sync/reconcile`: require `X-API-Key`.
- `GET /health`: pings MLflow + Mongo.
- Structured logs: `trigger`, `model`, `version`, `result`.
- Tests: signature verification (valid / bad sig / expired timestamp).
- ✅ Done when: all endpoints work via `/docs`.

### Phase 6 — End-to-end
- Fresh Mongo → `POST /sync/reconcile` → existing versions backfilled.
- Run `register_mock_model.py` → new doc appears automatically.
- Set a tag / alias in MLflow UI → doc updated.
- Re-send the same webhook → no duplicate; contract fields unchanged (only `sync.synced_at` moves).
- ✅ Done when: all four scenarios pass.

### Phase 7 — Packaging & demo
- `Dockerfile` for the API; full `docker-compose.yml` (mongo + mlflow + sync-api). In compose, MLflow calls `https://sync-api:8443/...` → generate cert with `mkcert sync-api localhost 127.0.0.1` and mount `rootCA.pem` into the MLflow container (`REQUESTS_CA_BUNDLE`).
- README: setup, run, demo steps, architecture diagram, TODOs.
- ✅ Done when: `docker compose up` + the demo script works on a clean machine.

## Implementation notes (reference for Claude Code)

### MLflow webhook delivery (MLflow ≥ 3.3, OSS only)
- Request body: JSON with `entity`, `action`, `timestamp`, `data`. For the events we handle, `data` includes `name` and `version`.
  - `model_version.created` → `entity="model_version"`, `action="created"`
  - `model_version_tag.set` → `entity="model_version_tag"`, `action="set"`
  - `model_version_alias.created` → `entity="model_version_alias"`, `action="created"`
- Headers: `X-MLflow-Signature` (`v1,<base64>`), `X-MLflow-Timestamp` (unix seconds), `X-MLflow-Delivery-Id`.
- Signature: `base64(HMAC_SHA256(secret, f"{delivery_id}.{timestamp}." + raw_body))`. Strip the `v1,` prefix, compare with `hmac.compare_digest`, reject timestamps older than 300s. Always verify against the **raw** request body (`await request.body()`), never re-serialized JSON.
- Retries: MLflow retries only on 429/500/502/503/504 → return 503 on sync failure, 401 on bad signature, 204 for ignored events, 200 on success.
- Creating the webhook: `MlflowClient().create_webhook(name=..., url=..., events=[...], secret=...)`, test with `client.test_webhook(webhook_id, event="model_version.created")`. URL must be HTTPS.
- Server env: `MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true` (local only), `REQUESTS_CA_BUNDLE=$(mkcert -CAROOT)/rootCA.pem`.

### Mock model
- `RandomForestClassifier` on sklearn's built-in iris dataset (train/test split).
- Log params: `n_estimators`, `max_depth`, `random_state` (vary `n_estimators`/`max_depth` per run via CLI args or random choice so versions differ).
- Log metrics on the test set: `accuracy`, `precision`, `recall`, `f1_score` (multiclass → `average="macro"`).
- Set run/version tags, e.g. `owner=ai-team`, `dataset=iris`.
- Register with `mlflow.sklearn.log_model(..., registered_model_name="demo-classifier")`.

### Mongo
- Write with `doc.model_dump()` (not `model_dump(mode="json")`) so datetimes are stored as BSON dates.
- `ensure_indexes()` on startup: unique compound index `[("name", 1), ("version", 1)]`.
- Upsert: `update_one({"name": ..., "version": ...}, {"$set": doc}, upsert=True)`.
- Stale-write guard: read existing doc first; skip only if `existing.sync.mlflow_last_updated > incoming.sync.mlflow_last_updated`.

### FastAPI
- Endpoints that call MLflow/pymongo (both blocking) should be plain `def`, not `async def`, so FastAPI runs them in its threadpool. The webhook handler needs the raw body → `async def` that reads `await request.body()` then calls the sync logic via `run_in_threadpool`.

## Demo script (presentation)
1. Show empty Mongo collection.
2. `POST /sync/reconcile` → existing models appear (backfill).
3. Run `register_mock_model.py` live → new version shows up in Mongo within a second.
4. Add an alias (`champion`) in the MLflow UI → document updates.
5. Show the code path: webhook → `sync_model_version` → mapper → upsert.
6. Present TODOs as deliberate scope.

## TODO (post-v1)
- Daily full reconcile at 03:00 (cron calling `POST /sync/reconcile`).
- Deletion detection → soft delete.
- Ownership: proposal — AI team owns the service, data team owns the schema.
- Real certificates / internal CA for production; decide on `MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS` with whoever runs MLflow.
- Optional `sync_events` audit collection.

## Working with Claude Code
- Work **one phase per session**: "Implement Phase 4 from PLAN.md".
- Commit at the end of each phase.
- Don't let it skip Phase 2 — validate the webhook path before building on it.
