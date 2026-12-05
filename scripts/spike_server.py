"""Phase 2 spike: dumps raw webhook deliveries (headers + body). Throwaway."""
import json
from fastapi import FastAPI, Request, Response

app = FastAPI()

@app.post("/webhooks/mlflow")
async def dump(request: Request):
    body = await request.body()
    hdrs = {k: v for k, v in request.headers.items() if k.lower().startswith("x-mlflow")}
    print("=== DELIVERY ===", json.dumps(hdrs, indent=1), body.decode(), sep="\n", flush=True)
    with open("certs/spike_deliveries.jsonl", "a") as f:
        f.write(json.dumps({"headers": hdrs, "body": body.decode()}) + "\n")
    return Response(status_code=200)
