# Code walkthrough: what every piece does and why it's there

This guide goes from the big picture down to each file, then covers the design decisions and the known weak spots.

---

## 1. The big picture

The whole system answers one question: **"MLflow changed, so what should Mongo look like now?"**

```
MLflow ──webhook──▶ api/webhooks.py ──▶ core/sync.py ──▶ adapters/mlflow_client.py   (re-fetch)
                    (check signature)        │
                                             ├──▶ core/mapper.py                 (MLflow objects → document)
                                             └──▶ adapters/mongo_repo.py         (stale guard + upsert)
```

The code is split into three layers. Each layer only talks to the one below it:

| Layer | Folder | Knows about |
|---|---|---|
| **API** | `app/api/` | HTTP: headers, status codes, JSON |
| **Core** | `app/core/` | Business rules: what a sync is, the mapping, the signature |
| **Adapters** | `app/adapters/` | Outside systems: MLflow and Mongo |

**Why layers:** each piece can be tested on its own. The core logic is tested against fake MLflow and Mongo objects, so those tests run in milliseconds and need no Docker. And if Mongo is ever replaced by Postgres, only `mongo_repo.py` changes.

---

## 1b. "There's no MLflow code here, so how does MLflow know where to send webhooks?"

Right: the repo contains **no MLflow code**. MLflow is the official `mlflow` package, unmodified. The two are
linked by a **registration**: we tell MLflow our URL once, and MLflow stores it in its own database.

**1. Registration, done once by `scripts/register_webhook.py`:**

```python
client.create_webhook(
    name="mongo-sync",
    url=args.url,                     # ← where to send events
    events=EVENTS,                    # ← which events (the 5 we handle)
    secret=s.mlflow_webhook_secret,   # ← shared secret used for the signature
)
```

MLflow saves a row in **its own** database (`/data/mlflow.db` in the mlflow container) with the name, URL,
events, and the secret. The secret is stored encrypted with `MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY`, which is why
that key must be pinned: if it changes, MLflow can't decrypt the secrets it stored, and webhooks fail with 500.

**2. Delivery, done automatically by MLflow:** when someone registers a model or sets an alias, MLflow finds the
webhooks subscribed to that event, signs the body with the stored secret, and POSTs it to the stored URL. The URL
is the only thing MLflow knows about our app.

**3. Receiving, done by our code:** `app/api/webhooks.py` listens on `/webhooks/mlflow` and checks the signature with
the *same* secret from our `.env`. Only MLflow and we know that secret, so a valid signature proves the
request came from MLflow.

```
register_webhook.py ──create_webhook(url, events, secret)──▶ MLflow DB (stored once)
                                                                  │
         model registered / alias set ────────────────────────────┘
                                                                  ▼
                              MLflow POSTs the signed event → http://sync-api:8000/webhooks/mlflow
```

**Why `sync-api:8000` works in the demo stack:** the URL is resolved **from inside the MLflow container**, not from
your PC. Docker Compose puts all three containers on one private network, where each service name is a hostname,
so `sync-api` resolves to the API container. `localhost` would *not* work there, because inside the MLflow container
it means the MLflow container itself. The same rule applies to any setup: **`--url` is the sync API's address as
seen from the MLflow server.**

This is also why compose sets two extra MLflow flags:

- **`MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true`:** `sync-api` resolves to a private IP (172.x). MLflow blocks those by default,
  to protect against SSRF (tricking a server into calling internal addresses).
- **`MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https`:** MLflow only allows `https` by default, and the demo uses plain `http`.

You can see the registered webhook with `MlflowClient().list_webhooks()`.

To plug this service into an MLflow server that **already exists**, follow
[`docs/CONNECT_EXISTING_MLFLOW.md`](docs/CONNECT_EXISTING_MLFLOW.md).

---

## 2. File by file

### `app/config.py`: settings

A `Settings` class (pydantic-settings) reads the config from environment variables or `.env`. `get_settings()` is wrapped in `@lru_cache`, so the settings are built only once.

- **Why pydantic-settings:** all config lives in one typed place. Docker sets real environment variables, local dev uses `.env`, and the code doesn't care which.
- **Why a function and not a global:** the API tests can swap the settings out (`dependency_overrides[get_settings]`) without touching your real `.env`.
- ⚠️ **Weak spot:** the secrets default to `change-me`. If `.env` goes missing, the service still starts, with a well-known secret. That's fine for a demo. In production it should refuse to start.

### `app/schemas/model_document.py`: the contract with the data team

Pydantic models for the Mongo document: `ModelDocument`, which contains `Metrics` and `SyncInfo`.

- **Why it exists:** this is *the* agreement with the data team. Because it's one typed class, a wrong field type fails loudly in Python, before a bad document ever reaches Mongo.
- **Why `Metrics` has fixed fields** (`accuracy`, `precision`, `recall`, `f1_score`) instead of "copy whatever metrics the run has": the data team gets a stable shape. A missing metric becomes `null`, not a missing key. A run can log hundreds of metrics, and copying them all would make the document unpredictable.
- **Why `sync` is a separate sub-object:** it holds *our* bookkeeping:
  - `synced_at`: when we last wrote the document
  - `mlflow_last_updated`: MLflow's own timestamp, used by the stale guard
  - `schema_version`
  - `deleted_at`: reserved for soft delete

  Keeping these apart from the contract fields means the data team can simply ignore them.
- **`SCHEMA_VERSION = 2`:** bumped when `champion` was added, so consumers can tell old document shapes from new ones.

### `app/schemas/webhook_payload.py`: what MLflow sends us

`WebhookPayload` and `WebhookData`, plus two event sets:

- `VERSION_EVENTS` (version created, tag set, tag deleted) → re-sync **that one version**.
- `MODEL_EVENTS` (alias created, alias deleted) → re-sync **every version of the model**.

**Why two sets:** this is the fix for the "stale champion" bug. Moving an alias only fires an event for the *new* holder, and `alias.deleted` doesn't even include a version. Re-syncing the whole model is the only way to also clear the old holder.

**Why `version: int | None`:** MLflow sends `"1"` as a string and pydantic converts it to an int. It's optional because `alias.deleted` has no version.

### `app/core/mapper.py`: MLflow objects → Mongo document

A **pure function**, `map_model_version(mv, run, synced_at)`. It does no network or database calls, and the same input always gives the same output.

- **Why pure:** the mapping is where the data team will ask for changes ("rename this", "add that"). A pure function is the easiest thing to test, and it has the most tests in the project.
- **Why `synced_at` is passed in** instead of calling `now()` inside: tests can use a fixed time and compare outputs exactly.
- **`coerce_param`:** MLflow stores **every** param as a string (`"100"`, `"True"`, `"None"`), but the data team wants `100`, `true`, `null`. The function tries each type in order:
  1. Strip whitespace.
  2. `true`/`false` → bool.
  3. `None`/`null` → null.
  4. int.
  5. `nan`/`inf` are kept as strings on purpose, because a NaN in Mongo is a trap for whoever queries it.
  6. float.
  7. Otherwise, keep the original string.
- **Tags drop `mlflow.*`:** those are MLflow's internal bookkeeping and mean nothing to the data team.
- **`aliases` are sorted:** the same aliases always produce the same document, so a re-sync with nothing changed writes an identical document.
- **`champion = "champion" in aliases`:** your request. It's derived from the aliases, so the two can never disagree.
- **`mlflow_last_updated`** uses `last_updated_timestamp` and falls back to `creation_timestamp`.
- **`run=None`** (the run was deleted) → null metrics and an empty config instead of a crash.

### `app/core/signature.py`: is this webhook really from MLflow?

`verify_signature()` recomputes MLflow's HMAC-SHA256 signature and compares it with the header. The signed content is:

```
f"{delivery_id}.{timestamp}." + raw_body   →  "v1," + base64(hmac_sha256(secret, content))
```

- **Why it exists:** `/webhooks/mlflow` is reachable over the network. Without this check anyone could POST fake events. The damage would be limited, because we re-fetch from MLflow anyway, but they could still flood MLflow with fetches.
- **Why there's a 5-minute timestamp window:** it blocks **replay attacks**, where someone records a real signed request and sends it again later.
- **Why `hmac.compare_digest` and not `==`:** `==` stops at the first character that differs, so an attacker could time the responses to guess the signature one character at a time. `compare_digest` always takes the same time.
- **Why it signs the raw bytes:** if you parse the JSON and serialize it again, whitespace or key order can change, and a valid signature would fail. That's also why the webhook handler is `async`: it needs `await request.body()`.
- **Why it never raises:** any malformed input (missing header, no `v1,` prefix, a timestamp that isn't a number) just returns `False`, which becomes a 401. There's no path where a weird header crashes the endpoint.
- One test checks our function against **MLflow's own** signing code (`_generate_hmac_signature`). If MLflow ever changes the format, that test fails.

### `app/core/sync.py`: the brain

`SyncService` has three operations.

**`sync_model_version(name, version)`**, the core flow:

1. **Re-fetch** the version from MLflow and ignore the payload's data. In the spike, the webhook said `run_id: null` when MLflow really had one. The event is just a doorbell. MLflow is the truth.
2. Fetch the **run**, which is where the metrics and params live.
3. **Map** it to a document.
4. **Stale-write guard:** skip only if Mongo already has a **strictly newer** `mlflow_last_updated`. The "strictly" matters: tag and alias changes don't bump MLflow's timestamp, so with `>=` those updates would be silently skipped. You saw this live, when tags set after creation (same timestamp) still landed.
5. **Upsert.**

What it returns:

- A version that doesn't exist → `NOT_FOUND`, not an error. Retrying won't make it exist.
- Any other MLflow or Mongo error **propagates**, and the API turns it into a 503 so MLflow retries.

**`sync_registered_model(name)`** syncs every version. For each one it calls `sync_model_version`, rather than using the search results directly, because MLflow's search leaves `aliases` empty. A subagent found this by reading MLflow's source.

**`reconcile()`** syncs every model. It's the safety net that fixes anything a missed webhook left wrong, and it's also how the first backfill was done.

Other parts of the file:

- **`Protocol` classes** (`MlflowSource`, `DocumentStore`) describe what the service *needs*, not which concrete class provides it. That's what lets the tests plug in fakes.
- **`clock` is injectable** for the same reason `synced_at` is: predictable tests.
- **One structured log line per sync**, for example:
  ```
  sync trigger=webhook:model_version_alias.created model=demo-classifier version=5 result=written
  ```
  That line is how we proved that the webhooks (and not something else) made the updates.

### `app/adapters/mlflow_client.py`: read-only MLflow access

`MlflowReader` wraps `MlflowClient` and only exposes reads:

- `get_model_version`
- `get_run`
- `list_versions`
- `list_registered_model_names`
- `ping`

Why it looks like this:

- **Why wrap it:** MLflow's client has hundreds of methods, including ones that delete models. This service should never write to MLflow, and the wrapper makes that structurally impossible: if a method isn't there, nobody can call it.
- **`get_run` returns `None` for a missing run:** a version can outlive its run, and that shouldn't crash the sync. It just leads to null metrics.
- **The pagination loops:** MLflow returns results in pages. Without the loop, model #101 would silently never be synced.
- **`name.replace("'", "''")`:** escapes quotes in the search filter, so a model called `it's-a-model` doesn't break the query.

### `app/adapters/mongo_repo.py`: Mongo access

- **`ensure_indexes()`:** creates a **unique index on `(name, version)`**. This makes duplicates impossible at the database level, even if two webhooks race. It runs on every startup and does nothing if the index already exists.
- **`upsert`** uses `update_one(..., {"$set": doc}, upsert=True)`: it creates the document if it's missing and updates it otherwise, in one atomic operation. That's what makes replays safe.
- **`model_dump()`, not `model_dump(mode="json")`:** this keeps datetimes as real **BSON dates**. In JSON mode they'd become strings, and the data team couldn't sort or filter by date properly.
- **`tz_aware=True`:** dates come back from Mongo with UTC attached, so the stale guard compares like with like. There's also a test for documents that have naive datetimes, just in case.
- **`serverSelectionTimeoutMS=3000`:** if Mongo is down, the service fails within 3 seconds instead of hanging for 30.
- **`get` excludes `_id`:** Mongo's internal id isn't part of the contract.

### `app/api/webhooks.py`: the MLflow receiver

The checks run in a deliberate order, from cheapest and most important to the actual work:

| Step | If it fails | Why that code |
|---|---|---|
| 1. Signature | **401** | Never retry a forged or tampered request |
| 2. Parse JSON payload | **400** | Garbage won't get better on retry |
| 3. Is it an event we handle? | **204** | "Got it, not interested". Subscribing to more events later won't break anything. |
| 4. Version event without a version | **400** | Malformed |
| 5. Sync | **503** | Mongo or MLflow down: please retry |
| OK (including NOT_FOUND) | **200** | Done. Retrying a missing version won't make it exist. |

**Why these exact codes:** MLflow **retries only on 429 and 5xx**. The codes encode "retry or not".

**Why `run_in_threadpool`:** pymongo and the MLflow client are *blocking* libraries. Calling them directly inside an `async` function would freeze the whole server while it waits on the network, so the work goes to a worker thread.

### `app/api/sync.py`: manual endpoints

`POST /sync/reconcile`, `POST /sync/{name}` and `POST /sync/{name}/{version}`, all protected by `X-API-Key`.

- **Why they exist:** a backfill on day one, recovery after an outage, and a fallback if webhooks ever became impossible. That was the plan's "if the spike fails" option.
- **Why plain `def` here but `async def` in webhooks:** these endpoints don't need the raw body, and with plain `def` FastAPI runs them in the threadpool automatically. That's simpler.
- **Why `/reconcile` is declared first:** otherwise `/sync/{name}` would match first and treat "reconcile" as a model name.
- **`_guard`:** turns any upstream failure into a 503 with a logged traceback, instead of a bare 500.
- **404 on NOT_FOUND** (unlike the webhook's 200): a human calling the API by hand wants to know the version doesn't exist.

### `app/api/deps.py`: small FastAPI dependencies

- `get_sync_service` takes the service from `app.state`.
- `require_api_key` compares `X-API-Key` using `hmac.compare_digest`, for the same timing-attack reason as the signature.

Their main job is to be swappable in tests.

### `app/api/health.py`: health check

`GET /health` pings both MLflow and Mongo:

- 200 `ok` when both answer.
- **503** `degraded` when either is down.

A 503 lets Docker or Kubernetes notice the problem automatically. A health check that always says "ok" would be useless.

### `app/main.py`: wiring

- **`lifespan`:** at startup, builds the real `MlflowReader`, `MongoRepo` and `SyncService` **once**, creates the index, and stores the service in `app.state`. At shutdown it closes the Mongo connection. If Mongo is down, the service **fails fast** at startup: a container that crashes immediately is easier to debug than one that runs half-broken.
- **`create_app(lifespan_enabled=False)`:** lets the tests build the app *without* connecting to anything real, then plug in fakes.

---

## 3. Scripts

| Script | Why it exists |
|---|---|
| `register_mock_model.py` | Plays the "AI team". See the notes just below this table. |
| `register_webhook.py` | Creates the webhook with the 5 events and fires a test delivery. It deletes the old webhook first, so running it twice is safe. `--url` is the sync API as seen *from the MLflow server* (see section 1b). The default is `http://localhost:8000/webhooks/mlflow`, for an MLflow running directly on this machine. |
| `run_mlflow.sh` | Starts MLflow locally with the 3 environment variables the spike showed are needed. See the notes below. |
| `watch_mongo.js` | The live viewer. It **polls** every 2s because change streams need a replica set, and our Mongo is standalone. It tracks each document by `name:version` and its `synced_at`, so it never prints the same version twice (the bug in the first version). |

What `register_mock_model.py` does:

- Trains a small iris classifier and logs **exactly** the 4 contract metrics, plus params.
- Sets the version tags explicitly, because run tags aren't copied to versions (we learned that the hard way).
- Passes `skops_trusted_types`, because MLflow 3.18 refuses tree models otherwise.
- `--no-register` logs a run without registering it, so you can register it from the UI.

The 3 environment variables in `run_mlflow.sh`:

- A **pinned encryption key**. Without it, every worker or restart uses a different key and webhooks fail with 500.
- `ALLOW_PRIVATE_IPS`.
- `ALLOWED_SCHEMES=http`, because MLflow ignores custom CA bundles for webhooks.

---

## 4. Infrastructure

- **Dockerfile:** **one image for both MLflow and the API**, built from the same `uv.lock`. That guarantees both sides run the identical MLflow version, which matters because the webhook format belongs to MLflow. `uv sync --frozen` means the build fails instead of quietly installing different versions.
- **docker-compose.yml:**
  - Healthchecks plus `depends_on: condition: service_healthy`, so the API only starts once Mongo and MLflow actually answer.
  - `--allowed-hosts` includes `mlflow:5000`, because MLflow 3 rejects Host headers it doesn't recognise.
  - `${VAR:?}` makes compose **refuse to start** if a secret is missing from `.env`.
  - `./scripts` is mounted into the mongo container, so `watch_mongo.js` can run there.
- **`.env` is gitignored and `.env.example` is committed:** real secrets never reach GitHub, but anyone can see which keys are needed.

---

## 5. Tests (71)

| File | What it covers | Style |
|---|---|---|
| `test_mapper.py` | coercion, tags, aliases, champion, metrics, timestamps | pure functions with real MLflow entity objects |
| `test_signature.py` | valid, tampered, expired, missing headers | includes a cross-check against MLflow's own signer |
| `test_sync.py` | idempotency, stale guard, not-found, error propagation | fake MLflow and a fake Mongo |
| `test_api.py` | status codes, auth, routing, alias fan-out | the real FastAPI app with a fake service |

**None of them need Docker.** That turned out to matter, given how often Docker crashed on us.

---

## 6. Design decisions

| Decision | Why | What it costs |
|---|---|---|
| **Process inline, no queue** | Simple, nothing extra to run. MLflow's retries act as the queue. | A slow sync makes the webhook slow. |
| **The event is only a trigger; always re-fetch** | Payloads can be incomplete (`run_id: null`), and re-fetching always gets the latest truth. | 2 extra MLflow calls per event. |
| **One document per version** | Matches how the data team thinks ("v5 of model X"), and gives a natural unique key. | Model-level info is repeated in each document. |
| **Upsert + unique index** | Duplicates are impossible and replays are harmless. | Nearly none. |
| **Strictly-newer stale guard** | Out-of-order deliveries can't overwrite newer data. | See the race in section 7. |
| **Fixed metric fields** | A stable contract for the data team. | A new metric needs a code change and a schema bump. |
| **Soft delete (planned)** | The data team never loses history. | Not built yet. |
| **HTTP in dev** | The only thing that works with MLflow 3.18's webhook client and a local CA. | Production needs a publicly trusted certificate. |

---

## 7. Known weak spots

1. **A rare race on tag changes.** If two events for the same version arrive at once, request A can fetch *before* a tag change but write *after* request B. Both carry the same MLflow timestamp, so the guard lets A's older data through. The next event or a reconcile fixes it. A real fix would compare the full content or use a per-version lock.
2. **Alias events re-sync the whole model.** With 500 versions, that's 500 fetches inside one webhook, which could hit MLflow's delivery timeout and trigger retries. A cheaper fix: find the documents that currently claim the alias, and re-sync only those plus the new holder.
3. **Default secrets.** As noted under `app/config.py`, the service starts with `change-me` if `.env` is missing.
4. **No deletion detection yet.** A version deleted in MLflow stays in Mongo. This is planned as a reconcile step that sets `sync.deleted_at`.
5. **`/health` doesn't check that the webhook is registered.** The service can be "healthy" while nothing is ever sent to it.
6. **`synced_at` changes on every sync**, even when nothing else changed. That's harmless, but the document is never byte-for-byte identical across re-syncs.
