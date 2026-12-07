# Connecting an existing MLflow server

This guide connects the sync service to an MLflow tracking server that is already running, in place of the demo
MLflow bundled in `docker-compose.yml`.

Two connections must work, in **opposite directions**:

```
             ① webhook POST  (MLflow → us)
   ┌────────┐ ─────────────────────────────▶ ┌──────────┐      ┌───────┐
   │ MLflow │                                │ sync-api │ ───▶ │ Mongo │
   └────────┘ ◀───────────────────────────── └──────────┘      └───────┘
             ② REST API reads  (us → MLflow)
```

1. **MLflow → sync-api:** MLflow must be able to reach the sync API's URL, so it can deliver events.
2. **sync-api → MLflow:** the sync API must be able to reach MLflow, so it can re-fetch versions and runs.

Most problems come from mixing these two up. Each direction uses a *different* address.

---

## Step 0: check the MLflow server meets the requirements

The MLflow server must meet these requirements:

| Requirement | How to check | Why |
|---|---|---|
| **MLflow ≥ 3.3** | `mlflow --version` on the server, or the version shown in the UI | Webhooks were added in 3.3 |
| **Database backend store** (sqlite, postgres, mysql…) | the `--backend-store-uri` the server was started with | The file backend (`./mlruns`) doesn't support webhooks |
| **Admin account** (only if MLflow auth is enabled) | — | Creating webhooks requires an admin |

**Recommended:** pin this repo to the same MLflow version as the server, to avoid surprises in the webhook format.
Change `mlflow==3.18.0` in `pyproject.toml` to their version, then run `uv lock`.

---

## Step 1: configure the MLflow server

These are **server-side** settings: they go in the MLflow server's environment, and they take effect after the server restarts.

```bash
# Always required: a fixed key that encrypts webhook secrets in MLflow's database.
# Without it, each worker/restart uses a random key, and webhooks fail with HTTP 500.
export MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY="<generate once, keep it forever>"
#   python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"

# Only if the sync API's address is a private IP or an internal hostname (10.x, 172.16-31.x, 192.168.x, localhost, Docker service names):
export MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true

# Only if the sync API is served over plain HTTP. Fine for dev; use HTTPS in production:
export MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https

mlflow server ...   # their usual command
```

> ⚠️ **About the encryption key:** if the server already has webhooks that were created *without* a fixed key,
> setting one makes them unreadable (500 when listing them). Delete and recreate those webhooks after setting the key.

> ⚠️ **About HTTPS:** MLflow's webhook client ignores `REQUESTS_CA_BUNDLE`, so it only trusts **public** CAs.
> A self-signed or company-internal certificate on the sync API **will not work**. In production, put the sync API behind a
> reverse proxy (Caddy, nginx, a cloud load balancer) with a publicly trusted certificate.

---

## Step 2: configure and start the sync API

In `.env` (copy it from `.env.example` if you don't have one yet):

```bash
# Direction ②: where sync-api finds MLflow, from INSIDE the sync-api container.
EXISTING_MLFLOW_URI=http://mlflow.mycompany.internal:5000
#   MLflow on this same machine?   http://host.docker.internal:5000

# Pick a long random secret. Step 3 sends it to MLflow, and both sides use it to sign/verify.
MLFLOW_WEBHOOK_SECRET=<long random string>
SYNC_API_KEY=<another long random string>

# Only if MLflow auth is enabled (use an admin account so Step 3 can create the webhook):
# MLFLOW_TRACKING_USERNAME=...
# MLFLOW_TRACKING_PASSWORD=...
```

Generate random secrets with `python -c "import secrets;print(secrets.token_urlsafe(32))"`.

Start only Mongo and the sync API with the second compose file. If the demo stack is running, stop it first, because the ports are the same:

```bash
docker compose down                                                # stop the demo stack, if it's running
docker compose -f docker-compose.existing-mlflow.yml up -d --build
```

Check direction ②:

```bash
curl localhost:8000/health
# {"status":"ok", ...}   → sync-api reaches both MLflow and Mongo
# 503 "degraded"         → it can't reach MLflow: check EXISTING_MLFLOW_URI (see Troubleshooting)
```

---

## Step 3: register the webhook (direction ①)

This tells MLflow where to send events. The `--url` is the sync API's address **as seen from the MLflow server**:

```bash
docker compose -f docker-compose.existing-mlflow.yml exec sync-api \
  python -m scripts.register_webhook --url http://<sync-api-host>:8000/webhooks/mlflow
```

| Where MLflow runs | `--url` to use |
|---|---|
| On this same machine (not in Docker) | `http://localhost:8000/webhooks/mlflow` |
| On another machine in the network | `http://<this machine's IP or hostname>:8000/webhooks/mlflow` |
| Production | `https://mlflow-sync.mycompany.com/webhooks/mlflow` |

The script prints the result of a test delivery:

```
created webhook 3f2a... -> http://...
test delivery: success=True status=200 error=None
```

`success=True` means direction ① works too. Running the script again is safe: it replaces the old `mongo-sync` webhook.

> ⏱️ MLflow caches its webhook list for 60 seconds (`MLFLOW_WEBHOOK_CACHE_TTL`). Real events (unlike the test delivery) can take up to a minute after
> registration to start arriving. Wait a minute before testing in Step 5.

Before relying on it, test it from the MLflow server, to make sure the address is reachable from *there*:

```bash
# run this ON the MLflow server
curl http://<sync-api-host>:8000/health
```

---

## Step 4: backfill what already exists

Webhooks only cover changes from now on. To copy every model version that already exists into Mongo, run:

```bash
curl -X POST -H "X-API-Key: <SYNC_API_KEY>" localhost:8000/sync/reconcile
```

---

## Step 5: verify end to end

```bash
# terminal 1: live view of Mongo
docker compose -f docker-compose.existing-mlflow.yml exec mongo mongosh --quiet models /scripts/watch_mongo.js

# terminal 2: sync-api logs
docker compose -f docker-compose.existing-mlflow.yml logs -f sync-api
```

Then, in the MLflow UI, set an alias or a tag on any model version. Within about a second you should see:
- a log line like `sync trigger=webhook:model_version_alias.created ... result=written`
- an `UPDATED` entry in the watcher

---

## What the documents will contain

The mapper expects certain names. A real model that doesn't follow them still syncs, but those fields come out `null` or empty:

| Document field | Comes from | If missing |
|---|---|---|
| `metrics.accuracy`, `precision`, `recall`, `f1_score` | **run** metrics with exactly these names | `null` |
| `tags` | **model version** tags (not run tags!) | `{}` |
| `config` | **run** params | `{}` |
| `champion` | the version has the `champion` alias | `false` |

If the models log metrics under other names (`val_accuracy`, `f1`…), change `METRIC_KEYS` in `app/core/mapper.py`
(and the matching fields in `app/schemas/model_document.py`), then run reconcile again.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `/health` → 503, MLflow down | sync-api can't reach `EXISTING_MLFLOW_URI` | Use the address as seen from *inside the container*. `localhost` there means the container itself, so use `host.docker.internal` for an MLflow on the same machine. |
| 403 / "Invalid Host header" from MLflow | The server was started with `--allowed-hosts` | Add the host from `EXISTING_MLFLOW_URI` to the server's `--allowed-hosts` |
| 401/403 while registering the webhook | MLflow auth is on | Set `MLFLOW_TRACKING_USERNAME`/`PASSWORD` for an **admin** account in `.env`, then recreate the container |
| `register_webhook` → 500 when listing webhooks | No fixed `MLFLOW_WEBHOOK_SECRET_ENCRYPTION_KEY`, or the key changed | Set and pin the key (Step 1), then delete the old webhooks |
| Test delivery: error mentions private IP / "not allowed" | The URL resolves to a private address | `MLFLOW_WEBHOOK_ALLOW_PRIVATE_IPS=true` on the server |
| Test delivery: error mentions the scheme | The URL is `http://` | `MLFLOW_WEBHOOK_ALLOWED_SCHEMES=http,https` on the server (dev), or use HTTPS |
| Test delivery: `CERTIFICATE_VERIFY_FAILED` | Self-signed / internal certificate | Use a publicly trusted certificate (see Step 1) |
| Test delivery: connection refused / timeout | MLflow can't reach the `--url` | Firewall, wrong host, or port not published. Run `curl` from the MLflow server. |
| Test delivery: status 401 | The secret differs between the webhook and `.env` | Re-run `register_webhook` (it re-sends the current secret) |
| Events arrive, but fields are `null` | Names don't match the contract | See "What the documents will contain" |
