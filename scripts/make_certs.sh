#!/usr/bin/env bash
# Creates a local CA + server cert for localhost / 127.0.0.1 / sync-api in certs/.
# MLflow trusts it via REQUESTS_CA_BUNDLE=certs/rootCA.pem (no system trust changes).
set -euo pipefail
cd "$(dirname "$0")/../certs" 2>/dev/null || { mkdir -p "$(dirname "$0")/../certs"; cd "$(dirname "$0")/../certs"; }
[ -f rootCA.pem ] || openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout rootCA-key.pem -out rootCA.pem -subj "/CN=mlflow-mongo-sync local CA" 2>/dev/null
openssl req -newkey rsa:2048 -nodes -keyout server-key.pem -out server.csr -subj "/CN=localhost" 2>/dev/null
printf "subjectAltName=DNS:localhost,DNS:sync-api,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n" > san.ext
openssl x509 -req -in server.csr -CA rootCA.pem -CAkey rootCA-key.pem -CAcreateserial \
  -days 825 -out server.pem -extfile san.ext 2>/dev/null
rm -f server.csr san.ext
echo "certs ready: $(pwd)"
