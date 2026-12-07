# MLflow → Mongo Sync

When a model version is registered (or tagged / aliased) in **MLflow**, a document in the
data team's format is created or updated in **MongoDB** automatically.

MLflow is the source of truth. Mongo is a read-only projection, written only by this service.

```
┌────────────┐  webhook (HMAC-signed)   ┌──────────────────────────────────────────────┐   upsert    ┌─────────┐
│   MLflow   │ ───────────────────────▶ │ sync-api (FastAPI)                           │ ──────────▶ │ MongoDB │
│  registry  │ ◀─────────────────────── │ verify sig → re-fetch → map → stale guard    │             │         │
└────────────┘   re-fetch version+run   └──────────────────────────────────────────────┘             └─────────┘
                                          ▲ POST /sync/{name}/{version}, /sync/{name}, /sync/reconcile (API key)
```

- **Events handled:** `model_version.created`, `model_version_tag.set|deleted`, `model_version_alias.created|deleted`.
- **Alias events re-sync the whole model.** Moving `champion` from v4 to v5 only notifies v5, and
  `alias.deleted` carries no version. Re-syncing every version keeps exactly one `champion: true`.
- **The event is only a trigger.** The service always re-fetches the version and its run from
  MLflow, then upserts. The payload is never trusted for data: for example, MLflow 3 sends `run_id: null` on create.
- **Idempotent:** one document per `(name, version)`, enforced by a unique index. Replayed webhooks are harmless.
- **Serialized per version:** concurrent events for the same version (e.g. `created` plus its first tags) are synced
  one at a time, so an older fetch can't overwrite newer data. This assumes a single API process.
- **Stale-write guard:** a write is skipped only if Mongo already has a *strictly newer*
  `sync.mlflow_last_updated`. Equal timestamps still write, because tag and alias changes don't bump MLflow's timestamp.
- **Failures** return 503, so MLflow retries. A bad signature returns 401. Unhandled events return 204.

## Document

```json
{
  "name": "demo-classifier",
  "version": 3,
  "metrics": { "accuracy": 0.94, "precision": 0.92, "recall": 0.95, "f1_score": 0.93 },
  "created_at": "2026-12-05T14:02:11Z",
  "tags": { "owner": "ai-team", "dataset": "iris" },
  "aliases": ["champion"],
  "champion": true,
  "config": { "n_estimators": 100, "max_depth": 5, "random_state": 42 },
  "sync": { "mlflow_last_updated": "...", "synced_at": "...", "deleted_at": null }
}
```

| Field | Source |
|---|---|
| `name`, `version` | registered model name, `int(model version)` |
| `metrics` | run metrics `accuracy, precision, recall, f1_score`; missing → `null` |
| `created_at` | version creation time (UTC) |
| `tags` | model version tags, without `mlflow.*` |
| `aliases` | model version aliases, sorted |
| `champion` | `true` if the version holds the `champion` alias |
| `config` | run params, coerced to bool / int / float where possible |
| `sync.*` | service metadata, not part of the data contract |

Contract lives in `app/schemas/model_document.py`; mapping in `app/core/mapper.py` (pure function).
How every component works, and why: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).
Changing the contract = edit those two + `POST /sync/reconcile` to rewrite existing documents.
Prefer **additive changes**: add fields, never rename or remove them, so existing readers keep working and simply ignore new fields.

## Run it (Docker, full demo stack)

```bash
cp .env.example .env
# In .env: replace both `change-me` secrets (MLFLOW_WEBHOOK_SECRET, SYNC_API_KEY) with random strings, and set
# MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY to a key generated with:
uv run --no-project --with cryptography python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"

docker compose up -d --build           # mongo :27017, mlflow :5000, sync-api :8000
docker compose exec sync-api python -m scripts.register_webhook --url http://sync-api:8000/webhooks/mlflow
```

To show the backfill in the demo script below (step 2), run the `register_webhook` command *after* step 2 instead.
API docs are at http://localhost:8000/docs.

Live view of Mongo (prints every create/update as it lands):

```bash
docker compose exec mongo mongosh --quiet models /scripts/watch_mongo.js
```

All documents at once:

```bash
docker compose exec mongo mongosh --quiet models --eval 'db.model_versions.find({},{_id:0}).sort({version:1}).toArray()'
```

## Run it (local dev)

```bash
uv sync
docker compose up -d mongo
scripts/run_mlflow.sh                                    # MLflow on :5000 with webhooks enabled
uv run uvicorn app.main:app --port 8000                  # sync API
uv run python -m scripts.register_webhook --url http://localhost:8000/webhooks/mlflow
uv run pytest
```

## Connect an existing MLflow server

To use this service with an MLflow server that is already running (instead of the demo one), see
[`docs/CONNECT_EXISTING_MLFLOW.md`](docs/CONNECT_EXISTING_MLFLOW.md). It uses `docker-compose.existing-mlflow.yml`,
which runs only Mongo and the sync API.

## Using an AI coding agent

`AGENTS.md` has instructions for AI coding agents (commands, setup steps, invariants, MLflow pitfalls).
`CLAUDE.md` loads it, plus this README and `docs/ARCHITECTURE.md`, for Claude Code.

## API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/webhooks/mlflow` | HMAC signature | MLflow webhook receiver |
| POST | `/sync/{name}/{version}` | `X-API-Key` | sync one version (404 if not in MLflow) |
| POST | `/sync/{name}` | `X-API-Key` | sync all versions of a model |
| POST | `/sync/reconcile` | `X-API-Key` | backfill / re-sync everything |
| GET | `/health` | – | pings MLflow + Mongo (503 if either is down) |

## Demo script

1. Show the empty collection: `docker compose exec mongo mongosh models --eval 'db.model_versions.find()'`
2. Before registering the webhook, create a few versions with `uv run python -m scripts.register_mock_model`,
   then backfill them (use your `SYNC_API_KEY` from `.env`):
   `curl -X POST -H "X-API-Key: <SYNC_API_KEY>" localhost:8000/sync/reconcile`
   Then register the webhook (see "Run it" above), and wait about a minute before step 3: MLflow caches its
   webhook list for 60 seconds, so events right after registration may not be sent.
3. Run `uv run python -m scripts.register_mock_model` live. The new version shows up in Mongo within a second.
   To register a version from the MLflow UI instead, run it with `--no-register`. It logs the run without
   registering it, and prints the run's URL, where the "Register model" button is available.
   (Runs that are already registered don't show that button.)
4. In the MLflow UI (http://localhost:5000), add the alias `champion` to a version. Its document gets `champion: true`.
   Move the alias to another version: the old one flips back to `false`.
5. Walk through the code path: `api/webhooks.py` → `core/sync.py::sync_model_version` → `core/mapper.py` → `adapters/mongo_repo.py`.
6. Present the TODOs below as deliberate scope.

## Gotchas found during the build (MLflow 3.18)

- **Webhook delivery ignores `REQUESTS_CA_BUNDLE`.** MLflow's webhook session sets `trust_env=False`
  for SSRF protection, so it only trusts public CAs (certifi). A local or internal CA does not work.
  Local and compose use plain HTTP with `MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https`, which is dev only.
  Production needs a publicly trusted certificate on the sync API.
- **`MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY` must be set.** Otherwise every MLflow worker and every restart
  generates its own key, and stored webhooks can no longer be decrypted: listing and delivery return 500.
- **`MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true`** is needed when MLflow and the sync API share a private
  network. It relaxes MLflow's SSRF protection, so enable it deliberately on the MLflow server.
- **Webhooks need a database backend store** (sqlite, postgres, mysql…). The file store (`./mlruns`) doesn't support them.
- **Creating webhooks requires an admin account** when MLflow authentication is enabled.
- **`mlflow server --allowed-hosts`** must include the host the sync API uses to reach MLflow (e.g. `mlflow:5000`
  in compose). Otherwise MLflow rejects the requests.
- **MLflow caches its webhook list for 60 seconds (`MLFLOW_WEBHOOK_CACHE_TTL`).** Real events can start up to a minute after the webhook is registered
  (the script's test delivery isn't affected). Events missed in that window are fixed by `POST /sync/reconcile`.
- **Run tags are not copied to model versions.** Version tags must be set explicitly (see `scripts/register_mock_model.py`).
- **`search_model_versions` doesn't return aliases**, so per-model sync re-fetches each version.
- **The sklearn `log_model` in MLflow 3.18 uses skops**, so tree models need `skops_trusted_types`.

## TODO (post-v1)

- Daily full reconcile at 03:00 (a cron job calling `POST /sync/reconcile`).
- Deletion detection → soft delete (`sync.deleted_at`) during reconcile.
- Ownership proposal: the AI team owns the service and the data team owns the schema.
- Real TLS for webhooks in production, plus a decision on `ALLOW_PRIVATE_IPS`.
- Optional `sync_events` audit collection.
- Optional schema versioning (`sync.schema_version`), if the document shape is expected to evolve. It's commented out in `app/schemas/model_document.py`.
