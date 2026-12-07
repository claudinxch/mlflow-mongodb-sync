# AGENTS.md

Guidance for AI coding agents working in this repository.

## Required reading: before doing anything

**Before running commands, changing code, or helping with setup, read these files in full:**

1. `README.md`: what the service does, how to run it, the API.
2. `docs/ARCHITECTURE.md`: how every component works, why it was built that way, and its known limitations.
3. `docs/CONNECT_EXISTING_MLFLOW.md`: required as well when the task involves connecting to an MLflow server, webhooks, or deployment.

Do not rely on this file alone: it is a summary, and the docs above are the reference.
If something in the docs contradicts the code, trust the code and point out the mismatch to the user.
`docs/PLAN.md` is the original historical plan. Don't treat it as current.

## What this is

A FastAPI service that keeps a MongoDB collection in sync with an MLflow Model Registry. Each model version in MLflow
becomes one document in Mongo. MLflow webhooks trigger the sync, and manual endpoints allow backfill.

- **MLflow is the source of truth.** The service only *reads* from MLflow and never writes to it.
- **Mongo is a projection.** Only this service writes to the collection.

Details: `README.md` (usage), `docs/ARCHITECTURE.md` (how and why), `docs/CONNECT_EXISTING_MLFLOW.md` (setup against an external MLflow).

## Commands

```bash
uv sync                       # install dependencies (Python 3.12)
uv run pytest                 # all tests; no Docker or running services needed
uv run uvicorn app.main:app --port 8000   # run the API locally (needs Mongo + MLflow reachable)
```

Docker:

| Goal | Command |
|---|---|
| Full demo stack (Mongo + MLflow + API) | `docker compose up -d --build` |
| Mongo + API against an existing MLflow | `docker compose -f docker-compose.existing-mlflow.yml up -d --build` (needs `EXISTING_MLFLOW_URI` in `.env`) |
| Register the webhook in MLflow | `python -m scripts.register_webhook --url <sync API URL as seen from the MLflow server>` |
| Backfill everything | `curl -X POST -H "X-API-Key: $SYNC_API_KEY" localhost:8000/sync/reconcile` |
| Create a demo model version | `python -m scripts.register_mock_model` |

Both compose files use host ports 27017 and 8000, so run only one stack at a time.

## Helping a user set it up

If the user wants to connect their own MLflow server, follow `docs/CONNECT_EXISTING_MLFLOW.md` step by step.
Check each step before moving on:
- Step 2: `/health` returns `ok`.
- Step 3: the test delivery reports `success=True`.

Use its troubleshooting table before guessing.

Ask the user for these values instead of inventing them:
- the MLflow server URL
- the sync API's address as reachable from the MLflow server
- whether MLflow auth is enabled

## Code layout

| Path | Role |
|---|---|
| `app/api/` | HTTP layer: webhook receiver, manual sync endpoints, health, dependencies |
| `app/core/` | Business logic: `sync.py` (orchestration), `mapper.py` (pure mapping), `signature.py` (HMAC check) |
| `app/adapters/` | Read-only MLflow wrapper, Mongo repository |
| `app/schemas/` | Mongo document contract, webhook payload models |
| `scripts/` | Demo/setup helpers |
| `tests/` | Unit and API tests using fakes |

Core code depends on the `Protocol`s in `app/core/sync.py`, not on concrete adapters. Keep it that way, so tests can keep using fakes.

## Changing the document contract

Prefer **additive changes**: add fields, never rename or remove them, so existing readers keep working and simply ignore new fields. A breaking change (rename, removal, type change) needs a migration plan for readers: enable the commented-out schema versioning in `model_document.py`, or write the new shape to a new collection for a transition period.

1. Edit `app/schemas/model_document.py` (fields) and `app/core/mapper.py` (how they are filled).
2. Update the tests (`tests/test_mapper.py`) and the field table in `README.md`.
3. After deploying, call `POST /sync/reconcile` to rewrite existing documents.

## Invariants: do not break these

- **Always re-fetch from MLflow.** Never use webhook payload fields as data, because payloads can be incomplete
  (for example, `run_id` is `null` on `model_version.created`).
- **Stale-write guard is *strictly* newer.** Skip a write only when the stored `sync.mlflow_last_updated` is greater than
  the incoming one. Tag and alias changes don't update MLflow's timestamp, so equal timestamps must still write.
- **Alias events re-sync the whole model.** A moved alias only notifies the new holder, and `alias.deleted` has no version.
- **Webhook status codes control MLflow's retries:**
  - MLflow retries only on 429 and 5xx.
  - Transient failures → 503.
  - Bad signature → 401.
  - Unhandled event → 204.
  - Missing version → 200.
- **Verify the signature over the raw request body**, before parsing it.
- **Store datetimes as BSON dates** (`model_dump()`, not `mode="json"`).
- **Blocking I/O stays off the event loop.** Use plain `def` endpoints, or `run_in_threadpool` in `async` handlers.
- **Unique index on `(name, version)`**, and writes are upserts.
- **Syncs of the same version are serialized** by an in-process per-version lock in `SyncService`. Keep the API a
  single process (no `--workers`), or replace the lock with a distributed one before scaling out.

## MLflow pitfalls (verified with MLflow 3.18)

- Webhooks need MLflow ≥ 3.3 and a database backend store. The file store (`./mlruns`) doesn't support them.
- `MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY` must be set and kept fixed on the MLflow server. Otherwise webhook operations fail with 500.
- Webhook delivery ignores `REQUESTS_CA_BUNDLE`, so self-signed or private-CA certificates fail. For local or dev setups,
  use HTTP with `MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https`. Production needs a publicly trusted certificate.
- Private-network targets need `MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true` on the MLflow server.
- Creating webhooks requires an admin account when MLflow auth is enabled.
- Run tags are not copied to model versions. Version tags must be set on the version itself.
- `search_model_versions` does not populate `aliases`. Fetch each version with `get_model_version`.
- MLflow caches its webhook list for 60 seconds (`MLFLOW_WEBHOOK_CACHE_TTL`). Events right after registering a webhook may not be sent. Wait a minute
  before testing, and use `POST /sync/reconcile` to catch anything missed.
- `mlflow server --allowed-hosts` must include the host the sync API uses to reach MLflow.

## Conventions

- Never commit `.env` or real secrets. Add new settings to `app/config.py` and `.env.example`.
- New behaviour needs tests. Keep `uv run pytest` green and free of external services.
- Keep `mlflow` pinned to the version the target MLflow server runs.
