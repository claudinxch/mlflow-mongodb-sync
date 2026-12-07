# Architecture

This document explains what each part of the service does and why it was built that way. It starts with the overall
picture, then covers each file, the design decisions with their trade-offs, and the known limitations.

---

## 1. Overview

The service answers one question: **"MLflow changed, so what should Mongo look like now?"**

```
MLflow ──webhook──▶ api/webhooks.py ──▶ core/sync.py ──▶ adapters/mlflow_client.py   (re-fetch)
                    (check signature)        │
                                             ├──▶ core/mapper.py                 (MLflow objects → document)
                                             └──▶ adapters/mongo_repo.py         (stale guard + upsert)
```

The code is organised in three layers. Each layer only depends on the one below it:

| Layer | Folder | Responsibility |
|---|---|---|
| **API** | `app/api/` | HTTP: headers, status codes, JSON |
| **Core** | `app/core/` | Business rules: what a sync is, the mapping, the signature |
| **Adapters** | `app/adapters/` | External systems: MLflow and Mongo |

**Rationale:**
- Each piece can be tested in isolation. The core logic is tested against fake MLflow and Mongo implementations, so
  the suite runs in milliseconds and needs no running services.
- Replacing a storage backend (for example Mongo with Postgres) only touches the matching adapter.

---

## 2. How MLflow knows where to send events

The repository contains no MLflow code. MLflow runs as the standard, unmodified `mlflow` package, and the service is
connected to it through a **webhook registration** stored in MLflow's own database.

**1. Registration**, performed once by `scripts/register_webhook.py`:

```python
client.create_webhook(
    name="mongo-sync",
    url=args.url,                     # where MLflow will send events
    events=EVENTS,                    # which events (the 5 the service handles)
    secret=s.mlflow_webhook_secret,   # shared secret used for the signature
)
```

MLflow stores the name, URL, events and secret in its backend database. The secret is encrypted with
`MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY`. That key must stay fixed: if it changes, MLflow can no longer decrypt the
stored secrets, and listing or delivering webhooks fails with HTTP 500.

**2. Delivery**, performed by MLflow: when a subscribed event happens (a version is registered, an alias is set…),
MLflow signs the request body with the stored secret and POSTs it to the stored URL.

**3. Reception**, performed by `app/api/webhooks.py`: the service verifies the signature with the same secret,
taken from its own configuration. Only MLflow and the service know the secret, so a valid signature proves the
request came from MLflow.

```
register_webhook.py ──create_webhook(url, events, secret)──▶ MLflow DB (stored once)
                                                                  │
         model registered / alias set ────────────────────────────┘
                                                                  ▼
                              MLflow POSTs the signed event → http://sync-api:8000/webhooks/mlflow
```

**Resolving the URL:** MLflow resolves the URL **from the MLflow server's point of view**, not from the machine
that registered it.
- In the demo stack, Docker Compose puts the containers on one private network, where each service name is a
  hostname. `http://sync-api:8000` therefore reaches the API container.
- `localhost` would not work there: inside the MLflow container, it refers to the MLflow container itself.

For the same reason, the demo stack sets two MLflow server flags:

- **`MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true`:** `sync-api` resolves to a private IP, and MLflow blocks private
  addresses by default to protect against SSRF (a server being tricked into calling internal addresses).
- **`MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https`:** MLflow only allows `https` by default, and the demo uses plain `http`.

Registered webhooks can be inspected with `MlflowClient().list_webhooks()`.

**Delay after registering:** MLflow caches its webhook list for 60 seconds (`MLFLOW_WEBHOOK_CACHE_TTL`). Real events can take up to a minute after
registration to start arriving. The test delivery `register_webhook.py` sends bypasses that cache, so it succeeds immediately.

To connect the service to an MLflow server that already exists, see [CONNECT_EXISTING_MLFLOW.md](CONNECT_EXISTING_MLFLOW.md).

---

## 3. Components

### `app/config.py`: settings

A `Settings` class (pydantic-settings) reads configuration from environment variables or `.env`. `get_settings()`
is wrapped in `@lru_cache`, so the settings are built once.

- **Why pydantic-settings:** all configuration lives in one typed place. Containers use real environment variables,
  local development uses `.env`, and the code handles both the same way.
- **Why a function instead of a module-level global:** tests can replace the settings
  (`dependency_overrides[get_settings]`) without depending on a local `.env`.
- **Limitation:** the secrets default to `change-me`. If no configuration is provided, the service starts with a
  well-known secret. A production deployment should refuse to start instead (see section 8).

### `app/schemas/model_document.py`: the document contract

Pydantic models for the Mongo document: `ModelDocument`, which contains `Metrics` and `SyncInfo`.

- **Purpose:** this is the contract with the collection's consumers. Expressing it as a typed model means a wrong
  field type fails in Python, before an invalid document reaches Mongo.
- **Fixed metric fields** (`accuracy`, `precision`, `recall`, `f1_score`) instead of copying every metric the run
  logged:
  - Consumers get a stable shape.
  - A missing metric becomes `null` instead of a missing key.
  - Runs can log hundreds of metrics, so copying all of them would make the document unpredictable.
- **`sync` is a separate sub-object** holding the service's own bookkeeping:
  - `synced_at`: when the document was last written
  - `mlflow_last_updated`: MLflow's timestamp, used by the stale-write guard
  - `deleted_at`: reserved for soft delete

  Keeping these apart from the contract fields means consumers can ignore them.
- **No schema versioning:** the document shape is a fixed, agreed contract. If it ever changes, the change is made
  in the schema and mapper, and a reconcile rewrites every existing document to the new shape.
  Versioning is left as an option: `model_document.py` contains a commented-out `SCHEMA_VERSION` and
  `sync.schema_version` field. Enabled, every document records its shape version, so readers can find documents still
  in an old shape (for example `{"sync.schema_version": {"$lt": 2}}`) until a reconcile rewrites them.
- **Contract changes should be additive:** add fields, never rename or remove them. Existing readers keep working and
  ignore the new fields (adding `champion` was such a change). Skipping existing documents during reconcile would *not*
  preserve an old shape, because any webhook event rewrites a document in the current shape.

### `app/schemas/webhook_payload.py`: incoming events

`WebhookPayload` and `WebhookData`, plus two event sets:

- `VERSION_EVENTS` (version created, tag set, tag deleted) → re-sync **that version**.
- `MODEL_EVENTS` (alias created, alias deleted) → re-sync **every version of the model**.

**Why two sets:** moving an alias only produces an event for the *new* holder, and `alias.deleted` carries no
version at all. Re-syncing the whole model is the only way to also update the previous holder. Without it, two
versions could show `champion: true` at the same time.

**`version: int | None`:** MLflow sends the version as a string (`"1"`), and pydantic converts it to an int. It is
optional because `alias.deleted` has no version.

### `app/core/mapper.py`: MLflow entities → document

`map_model_version(mv, run, synced_at)` is a **pure function**: it makes no network or database calls, and the same
input always produces the same output.

- **Why pure:** the mapping is the part most likely to change when the contract changes. A pure function is the
  easiest to test, and it carries the largest share of the test suite.
- **`synced_at` is a parameter** rather than a call to `now()`, so tests can use a fixed time and compare outputs exactly.
- **`coerce_param`:** MLflow stores every param as a string (`"100"`, `"True"`, `"None"`). Consumers expect typed
  values (`100`, `true`, `null`), so the function tries each type in order:
  1. Strip whitespace.
  2. `true` / `false` → bool.
  3. `None` / `null` → null.
  4. int.
  5. `nan` / `inf` stay strings on purpose: NaN values in Mongo behave unexpectedly in queries and comparisons.
  6. float.
  7. Otherwise, keep the original string.
- **`mlflow.*` tags are dropped:** they are MLflow's internal bookkeeping, not model metadata.
- **`aliases` are sorted**, so the same aliases always produce the same document content.
- **`champion = "champion" in aliases`:** derived from the aliases, so the two fields can never disagree.
- **`mlflow_last_updated`** uses `last_updated_timestamp` and falls back to `creation_timestamp`.
- **`run=None`** (the run was deleted) → null metrics and an empty config instead of an error.

### `app/core/signature.py`: webhook authenticity

`verify_signature()` recomputes MLflow's HMAC-SHA256 signature and compares it with the request header:

```
f"{delivery_id}.{timestamp}." + raw_body   →  "v1," + base64(hmac_sha256(secret, content))
```

- **Why it exists:** `/webhooks/mlflow` is reachable over the network. Without verification, anyone could post fake
  events. The service always re-fetches data from MLflow, so the impact would be limited, but forged events could
  still be used to flood MLflow with requests.
- **5-minute timestamp window:** blocks **replay attacks**, where a captured, validly signed request is sent again later.
- **`hmac.compare_digest` instead of `==`:** a plain comparison returns at the first differing character, which
  can leak the signature through response timing. `compare_digest` takes constant time.
- **The raw bytes are signed:** parsing and re-serializing the JSON can change whitespace or key order and break a
  valid signature. This is also why the webhook handler is `async`: it needs `await request.body()`.
- **It never raises:** malformed input (a missing header, no `v1,` prefix, a timestamp that isn't a number) returns
  `False`, which becomes a 401.
- A test compares the function against MLflow's own signing code (`_generate_hmac_signature`), so a change in
  MLflow's format fails the suite.

### `app/core/sync.py`: sync logic

`SyncService` exposes three operations.

**`sync_model_version(name, version)`**:

1. **Re-fetch** the version from MLflow, ignoring the payload's data. Payloads can be incomplete: MLflow 3 sends
   `run_id: null` on `model_version.created`, even when the version has a run. The event is only a trigger, and
   MLflow is the source of truth.
2. Fetch the **run**, which holds the metrics and params.
3. **Map** both to a document.
4. **Stale-write guard:** skip the write only if Mongo already holds a **strictly newer** `mlflow_last_updated`.
   It has to be strict because tag and alias changes don't update MLflow's timestamp. With `>=`, those changes would
   be silently dropped.
5. **Upsert.**

Results:
- A version that doesn't exist returns `NOT_FOUND`. That isn't an error, because retrying won't make the version appear.
- Any other MLflow or Mongo error **propagates**, and the API layer turns it into a 503 so MLflow retries the delivery.

**`sync_registered_model(name)`** syncs every version of a model. It calls `sync_model_version` for each one instead
of using the search results directly, because `search_model_versions` does not populate `aliases`.

**`reconcile()`** syncs every registered model. It is the safety net for missed webhooks and the mechanism for the
initial backfill.

Supporting design:

- **`Protocol` classes** (`MlflowSource`, `DocumentStore`) describe what the service needs, not which concrete class
  provides it. That's what lets the tests use fake implementations.
- **`clock` is injectable**, like `synced_at` in the mapper, to keep tests deterministic.
- **Per-version lock:** syncs of the *same* `(name, version)` run one at a time, while different versions still run in
  parallel. MLflow delivers events in parallel: a new version's `created` event and its first `tag.set` events arrive
  together. Without the lock, a sync that fetched *before* a tag was set could finish *last* and overwrite the newer
  data. Both carry the same MLflow timestamp, so the stale-write guard can't catch this. With the lock, each sync's
  fetch happens after the previous sync's write, so the last write always holds the newest data. The lock is
  in-process: it assumes a single API process (see section 8).
- **One structured log line per sync**, which makes it possible to trace any write back to its trigger:
  ```
  sync trigger=webhook:model_version_alias.created model=demo-classifier version=5 result=written
  ```

### `app/adapters/mlflow_client.py`: read-only MLflow access

`MlflowReader` wraps `MlflowClient` and exposes only read operations:

- `get_model_version`
- `get_run`
- `list_versions`
- `list_registered_model_names`
- `ping`

Design notes:

- **Why wrap the client:** `MlflowClient` has hundreds of methods, including destructive ones. The service must never
  write to MLflow, and the wrapper makes that structural: methods that aren't exposed can't be called.
- **`get_run` returns `None` for a missing run:** a version can outlive its run. That results in null metrics, not a failed sync.
- **Pagination loops:** MLflow returns results in pages. Without the loops, anything after the first page would never be synced.
- **`name.replace("'", "''")`:** escapes quotes in search filters, so model names containing `'` don't break queries.

### `app/adapters/mongo_repo.py`: Mongo access

- **`ensure_indexes()`:** creates a **unique index on `(name, version)`**. Duplicates become impossible at the database
  level, even when concurrent requests race. It runs on every startup and does nothing if the index already exists.
- **`upsert`** uses `update_one(..., {"$set": doc}, upsert=True)`. It creates or updates the document in one atomic
  operation, which makes replayed events harmless.
- **`model_dump()`, not `model_dump(mode="json")`:** datetimes are stored as native **BSON dates**. JSON mode would
  store them as strings, which can't be sorted or range-filtered correctly.
- **`tz_aware=True`:** dates read back from Mongo carry UTC, so the stale-write guard compares like with like. Naive
  datetimes are also handled and covered by a test.
- **`serverSelectionTimeoutMS=3000`:** if Mongo is unavailable, calls fail within 3 seconds instead of waiting for the
  30-second default.
- **`get` excludes `_id`:** Mongo's internal identifier is not part of the contract.

### `app/api/webhooks.py`: webhook receiver

The checks run in a deliberate order, from cheapest to most expensive:

| Step | On failure | Reason |
|---|---|---|
| 1. Signature | **401** | A forged or tampered request must never be retried |
| 2. Parse the JSON payload | **400** | Malformed input won't improve on retry |
| 3. Is the event handled? | **204** | Acknowledged and ignored, so subscribing to more events later breaks nothing |
| 4. Version event without a version | **400** | Malformed |
| 5. Sync | **503** | A dependency is unavailable, so a retry is wanted |
| Success (including `NOT_FOUND`) | **200** | Done. Retrying a missing version can't succeed. |

**Why these exact codes:** MLflow **retries only on 429 and 5xx**, so each status code encodes whether a retry is wanted.

**`run_in_threadpool`:** pymongo and the MLflow client are blocking libraries. Calling them directly in an `async`
handler would block the event loop for every request, so the work runs in a worker thread.

### `app/api/sync.py`: manual sync endpoints

`POST /sync/reconcile`, `POST /sync/{name}` and `POST /sync/{name}/{version}`, all protected by `X-API-Key`.

- **Purpose:** initial backfill, recovery after an outage, and a fallback for environments where webhooks can't be used.
- **Plain `def` handlers:** they don't need the raw body, and FastAPI runs plain `def` handlers in its threadpool automatically.
- **`/reconcile` is declared first:** otherwise `/sync/{name}` would match first and treat "reconcile" as a model name.
- **`_guard`:** converts upstream failures into a 503 with a logged traceback, instead of an unhandled 500.
- **404 on `NOT_FOUND`** (the webhook returns 200 instead): a caller invoking the API directly needs to know the version doesn't exist.

### `app/api/deps.py`: FastAPI dependencies

- `get_sync_service` reads the service from `app.state`.
- `require_api_key` compares `X-API-Key` with `hmac.compare_digest`, for the same timing reason as the signature check.

Both exist as separate dependencies so tests can override them.

### `app/api/health.py`: health check

`GET /health` pings MLflow and Mongo:
- **200** `ok` when both respond.
- **503** `degraded` when either is unavailable.

The 503 lets orchestrators (Docker, Kubernetes) detect the problem automatically.

### `app/main.py`: application wiring

- **`lifespan`:** at startup, builds `MlflowReader`, `MongoRepo` and `SyncService` once, creates the index, and stores
  the service in `app.state`. At shutdown, it closes the Mongo connection. If Mongo is unreachable, startup **fails
  fast**: a container that exits immediately is easier to diagnose than one that runs half-broken.
- **`create_app(lifespan_enabled=False)`:** lets tests build the application without connecting to real services.

---

## 4. Scripts

| Script | Purpose |
|---|---|
| `register_mock_model.py` | Simulates model training for demos and testing. Details below. |
| `register_webhook.py` | Creates the `mongo-sync` webhook with the 5 handled events and sends a test delivery. It replaces any existing webhook with the same name, so it can be re-run safely. See the note below on `--url`. |
| `run_mlflow.sh` | Starts a local MLflow server with webhooks enabled. Details below. |
| `watch_mongo.js` | Live view of the collection, details below. |

What `register_mock_model.py` does:
- Trains a small iris classifier and logs exactly the 4 contract metrics, plus params.
- Sets **version** tags explicitly, because MLflow does not copy run tags to model versions.
- Passes `skops_trusted_types`, required by MLflow 3.18 for tree-based scikit-learn models.
- `--no-register` logs a run without registering it, so it can be registered from the UI.

`register_webhook.py --url` is the sync API's address as seen *from the MLflow server* (section 2). The default,
`http://localhost:8000/webhooks/mlflow`, suits an MLflow server running directly on the same machine.

The environment variables `run_mlflow.sh` sets:
- A **fixed encryption key**. Otherwise each worker or restart uses a different key, and webhooks fail with 500.
- `MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS`.
- `MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https`, because MLflow ignores custom CA bundles for webhook delivery.

How `watch_mongo.js` works:
- It **polls** every 2 seconds, because change streams require a replica set and the demo Mongo is standalone.
- It tracks each document by `name:version` and `synced_at`, so every change is printed exactly once.

---

## 5. Infrastructure

- **Dockerfile:** one image serves both MLflow and the API, built from the same `uv.lock`. That guarantees both sides
  run the same MLflow version, which matters because MLflow defines the webhook format. `uv sync --frozen` makes the
  build fail instead of silently resolving different versions.
- **`docker-compose.yml`** (the full demo stack):
  - Healthchecks with `depends_on: condition: service_healthy`, so the API starts only once Mongo and MLflow respond.
  - `--allowed-hosts` includes `mlflow:5000`, because MLflow 3 rejects unrecognised `Host` headers.
  - `${VAR:?}` makes compose refuse to start when a required secret is missing.
  - `./scripts` is mounted into the Mongo container, so `watch_mongo.js` can run there.
- **`docker-compose.existing-mlflow.yml`:** Mongo and the sync API only, for use with an external MLflow server.
- **`.env` is gitignored, `.env.example` is committed:** secrets stay out of version control, while the required
  keys stay documented.

---

## 6. Tests

| File | Covers | Approach |
|---|---|---|
| `test_mapper.py` | param coercion, tags, aliases, `champion`, metrics, timestamps | pure functions with real MLflow entity objects |
| `test_signature.py` | valid, tampered, expired and malformed requests | includes a cross-check against MLflow's own signer |
| `test_sync.py` | idempotency, stale-write guard, not-found, error propagation | fake MLflow and Mongo implementations |
| `test_api.py` | status codes, authentication, routing, alias fan-out | the real FastAPI app with a fake service |

The suite needs no Docker or running services: `uv run pytest`.

---

## 7. Design decisions

| Decision | Rationale | Cost |
|---|---|---|
| **Inline processing, no queue** | Simple, with no extra infrastructure. MLflow's retries act as the queue. | A slow sync makes the webhook response slow. |
| **Events are triggers; always re-fetch** | Payloads can be incomplete, and a re-fetch always gets the current state. | Two extra MLflow calls per event. |
| **One document per model version** | Matches how versions are referenced ("v5 of model X"), and gives a natural unique key. | Model-level data is repeated in each document. |
| **Upsert + unique index** | Duplicates are impossible, and replays are harmless. | Negligible. |
| **Strictly-newer stale-write guard + per-version lock** | Out-of-order or concurrent deliveries can't overwrite newer data. | The lock only covers one process (section 8). |
| **Fixed metric fields** | A stable contract for consumers. | A new metric needs a code change and a reconcile. |
| **Soft delete (planned)** | Consumers keep history for deleted versions. | Not implemented yet. |
| **HTTP for webhooks in development** | MLflow's webhook client doesn't trust private CAs, so local HTTPS isn't possible. | Production needs a publicly trusted certificate. |

---

## 8. Known limitations

1. **The per-version lock only works within one process.** Concurrent syncs of the same version are serialized
   in memory (section 3). Running several API workers or replicas would bring back the race where an older fetch
   overwrites newer data. Scaling out would need a distributed lock (for example in Mongo or Redis), or routing each
   version's events to a single worker.
2. **Alias events re-sync the whole model.**
   - For models with many versions, this can approach MLflow's delivery timeout and cause retries.
   - A cheaper approach: re-sync only the documents that currently hold the alias, plus the new holder.
3. **Default secrets.** The service starts with `change-me` when no configuration is provided. It should refuse to start instead.
4. **No deletion detection.** Versions deleted in MLflow remain in Mongo. This is planned as a reconcile step that sets `sync.deleted_at`.
5. **`/health` doesn't verify the webhook registration.** The service can report healthy while MLflow sends it nothing.
6. **`synced_at` changes on every sync**, even when nothing else changed. That's harmless, but it means re-synced documents are never identical.
