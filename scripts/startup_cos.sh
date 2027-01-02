#!/bin/bash
# startup_cos.sh — COS (Container-Optimized OS) startup script
# Equivalent of scripts/startup.sh for Ubuntu, but tailored for COS:
#   - No apt-get install (Docker and gcloud are built-in)
#   - No systemd services (Docker already running)
#   - Uses docker-compose with labels and json-file logging
#   - Metadata google-logging-enabled=true, google-monitoring-enabled=true (set in Terraform)
#
# Requirements: 8.4, 8.5
set -e
set -o pipefail
exec > >(tee -a /var/log/startup.log) 2>&1

echo "=== COS Startup Script ==="
echo "Timestamp: $(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Standby pool: the MIG stops and starts this same VM (same instance id), so
# cloud-init treats the next boot as "already done" and skips user-data
# scripts (scripts_user runs once per instance). Removing its semaphore
# makes cloud-init run this script again on every boot. Done first, so a
# failed run is also retried on the next boot.
rm -f /var/lib/cloud/instance/sem/config_scripts_user

log_step() {
  echo "=== [$(date -u +%H:%M:%SZ)] $1 ==="
}

retry() {
  for i in {1..5}; do
    "$@" && return 0
    sleep 5
  done
  return 1
}

# ==========================================
# 1. Wait for Docker (should already be running on COS)
# ==========================================
echo "=== Waiting for Docker daemon ==="
for i in {1..30}; do
  if docker info >/dev/null 2>&1; then
    echo "✅ Docker is ready"
    break
  fi
  echo "⏳ Waiting for Docker ($i/30)..."
  sleep 2
done
docker info >/dev/null 2>&1 || {
  echo "❌ Docker not ready after 60s"
  exit 1
}

# ==========================================
# 1.5 Detect or Install Docker Compose V2
# ==========================================
echo "=== Detecting Docker Compose ==="
if docker compose version >/dev/null 2>&1; then
  echo "✅ Native 'docker compose' is available"
  COMPOSE_CMD="docker compose"
elif docker-compose version >/dev/null 2>&1; then
  echo "✅ Native 'docker-compose' is available"
  COMPOSE_CMD="docker-compose"
else
  echo "⏳ No native compose found, falling back to download..."
  COMPOSE_BIN="/var/lib/docker/cli-plugins/docker-compose"
  # shellcheck disable=SC2034
  COMPOSE_VERSION="v2.32.4"
  COMPOSE_URL="https://github.com/docker/compose/releases/download/$${COMPOSE_VERSION}/docker-compose-linux-x86_64"
  # SHA256 of the release asset above (docker-compose-linux-x86_64.sha256 on
  # the release page). Update together with COMPOSE_VERSION.
  COMPOSE_SHA256="ed1917fb54db184192ea9d0717bcd59e3662ea79db48bff36d3475516c480a6b"
  if [ ! -x "$COMPOSE_BIN" ]; then
    mkdir -p /var/lib/docker/cli-plugins
    retry curl -fsSL "$COMPOSE_URL" -o "$COMPOSE_BIN.tmp"
    # startup_failed() is not defined yet (no token this early), so fail
    # the same way as the Docker readiness check above.
    if ! echo "$COMPOSE_SHA256  $COMPOSE_BIN.tmp" | sha256sum -c - >/dev/null; then
      rm -f "$COMPOSE_BIN.tmp"
      echo "❌ docker-compose download failed SHA256 check"
      exit 1
    fi
    mv "$COMPOSE_BIN.tmp" "$COMPOSE_BIN"
    chmod +x "$COMPOSE_BIN"
    echo "✅ Docker Compose $($COMPOSE_BIN version --short) installed"
  else
    echo "✅ Docker Compose already available: $($COMPOSE_BIN version --short)"
  fi
  COMPOSE_CMD="$COMPOSE_BIN"
fi

# COS rootfs is read-only; Docker Compose V2 needs a writable config dir
export DOCKER_CONFIG="/var/lib/docker/.docker-config"
mkdir -p "$DOCKER_CONFIG"

# ==========================================
# 2. Wait for GCP auth (metadata service)
# ==========================================
echo "=== Checking GCP metadata (service account) ==="
if ! curl -sf -H "Metadata-Flavor: Google" \
  http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email >/dev/null; then
  echo "❌ No service account attached or metadata unavailable"
  exit 1
fi

# Fetch Access Token and Project ID from metadata server for API access (COS does not have gcloud CLI)
TOKEN_RESPONSE=$(curl -s -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token" || echo "")
CLEAN_RESPONSE=$(echo "$TOKEN_RESPONSE" | tr -d '\n\r ')
ACCESS_TOKEN=$(echo "$CLEAN_RESPONSE" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')

if [ -z "$ACCESS_TOKEN" ]; then
  echo "❌ Failed to fetch access token from metadata server"
  exit 1
fi

PROJECT_ID=$(curl -sf -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/project/project-id" || echo "")
if [ -z "$PROJECT_ID" ]; then
  echo "❌ Failed to fetch project ID from metadata server"
  exit 1
fi

# Stop the boot and page the owner. COS has no agent that ships
# /var/log/startup.log, so the startup_critical alert (logs/startup_log,
# "CRITICAL: startup failed") only sees what is written here through the
# Logging API.
startup_failed() { # reason
  local text token inst_id zone md="http://metadata.google.internal/computeMetadata/v1"
  text="CRITICAL: startup failed — $(printf '%s' "$1" | tr -d '"\\\r\n')"
  echo "❌ $text"
  # Fresh token: the boot can outlive the one fetched at the start.
  # Guard metadata calls with || true so set -e + pipefail never abort
  # before falling back to ACCESS_TOKEN or posting the CRITICAL page.
  token=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "$md/instance/service-accounts/default/token" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p' || true)
  [ -n "$token" ] || token="$${ACCESS_TOKEN:-}"
  inst_id=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "$md/instance/id" || true)
  zone=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "$md/instance/zone" | sed 's#.*/##' || true)
  # -f: an HTTP error (401, 5xx) must count as a failure; duplicates are harmless.
  curl -sf -o /dev/null --retry 3 --retry-all-errors --max-time 30 -X POST \
    -H "Authorization: Bearer $token" \
    -H "Content-Type: application/json" \
    -d "{\"entries\":[{\"logName\":\"projects/$PROJECT_ID/logs/startup_log\",\"resource\":{\"type\":\"gce_instance\",\"labels\":{\"instance_id\":\"$inst_id\",\"zone\":\"$zone\"}},\"severity\":\"CRITICAL\",\"textPayload\":\"$text\"}]}" \
    "https://logging.googleapis.com/v2/entries:write" || echo "⚠️ Could not write the CRITICAL line to Cloud Logging" >&2
  exit 1
}

fetch_secret() {
  # shellcheck disable=SC2034
  local secret_name="$1"
  local url="https://secretmanager.googleapis.com/v1/projects/$${PROJECT_ID}/secrets/$${secret_name}/versions/latest:access"
  local res
  res=$(curl -sf -H "Authorization: Bearer $${ACCESS_TOKEN}" "$url" || echo "")
  if [ -z "$res" ]; then
    return 1
  fi
  local clean
  clean=$(echo "$res" | tr -d '\n\r ')
  local b64
  b64=$(echo "$clean" | sed -n 's/.*"data":"\([^"]*\)".*/\1/p')
  if [ -z "$b64" ]; then
    return 1
  fi
  echo "$b64" | base64 --decode
}

echo "=== Checking Secret Manager access ==="
if ! retry fetch_secret "${DB_SECRET_NAME}" >/dev/null; then
  startup_failed "Cannot access Secret Manager (${DB_SECRET_NAME})"
fi

# ==========================================
# 3. Fetch secrets from Secret Manager
# ==========================================
echo "=== Get Secrets from Secret Manager ==="
DB_PASSWORD=$(retry fetch_secret "${DB_SECRET_NAME}") || {
  startup_failed "Failed to fetch DB_PASSWORD from Secret Manager"
}

N8N_KEY=$(retry fetch_secret "${N8N_KEY_SECRET_NAME}") || {
  startup_failed "Failed to fetch N8N_KEY from Secret Manager"
}

CF_TOKEN=$(retry fetch_secret "${CF_TUNNEL_SECRET_NAME}") || {
  startup_failed "Failed to fetch CF_TOKEN from Secret Manager"
}

echo "✅ All secrets fetched successfully."

# ==========================================
# 4. Mount persistent data disk
# ==========================================
echo "=== Mount Persistent Data Disk ==="
# COS convention: /mnt/disks/<name>
DATA_DIR="/mnt/disks/n8n-data"

for i in {1..30}; do
  if [ -b "/dev/disk/by-id/google-n8n-data" ]; then
    echo "✅ Disk attached"
    break
  fi
  echo "⏳ Waiting for disk attachment ($i/30)..."
  sleep 2
done

DATA_DISK="/dev/disk/by-id/google-n8n-data"
if [ ! -b "$DATA_DISK" ]; then
  startup_failed "Persistent disk $DATA_DISK not attached"
fi

# Format only if provably blank (never wipe a damaged ext4 disk)
# (No "blkid | grep -q" pipe: under pipefail a SIGPIPE would read as "not ext4".)
FS_TYPE=$(blkid -o value -s TYPE "$DATA_DISK" 2>/dev/null || true)
if [ "$FS_TYPE" != "ext4" ]; then
  BLKID_RC=0
  blkid -p "$DATA_DISK" >/dev/null 2>&1 || BLKID_RC=$?
  NONZERO_BYTES=1
  if [ "$BLKID_RC" -eq 2 ]; then
    # A new GCE disk reads as zeros. head/tr/wc, not cmp: COS may not ship
    # diffutils, and a missing cmp would block every first boot. A read
    # error counts as "not blank" instead of aborting under set -e.
    NONZERO_BYTES=$(head -c 4194304 "$DATA_DISK" | tr -d '\000' | wc -c) || NONZERO_BYTES=1
  fi
  if [ "$BLKID_RC" -eq 2 ] && [ "$NONZERO_BYTES" -eq 0 ]; then
    echo "Formatting new persistent disk..."
    mkfs.ext4 -m 0 -F -E lazy_itable_init=0,lazy_journal_init=0,discard "$DATA_DISK"
  else
    startup_failed "$DATA_DISK is not ext4 and not blank (blkid -p rc=$BLKID_RC); refusing to format. Run e2fsck manually or restore from GCS (Runbook.md §7.2)."
  fi
fi

mkdir -p "$DATA_DIR"
if mountpoint -q "$DATA_DIR"; then
  echo "✅ $DATA_DIR already mounted"
else
  # Standby pool: on start of a stopped VM, Docker may have restarted a
  # container before this script ran (restart: on-failure after an unclean
  # shutdown). A postgres container started now would use an empty
  # $DATA_DIR on the boot disk, and the mount below would hide it while
  # the container keeps writing there. Stop all containers first; step 10
  # starts them again in order, after the mount.
  RUNNING_CONTAINERS=$(docker ps -q)
  if [ -n "$RUNNING_CONTAINERS" ]; then
    echo "⚠️ Containers running before data disk mount — stopping them"
    # shellcheck disable=SC2086
    docker stop $RUNNING_CONTAINERS
  fi
  fsck -a "$DATA_DISK" || true
  mount -o discard,defaults "$DATA_DISK" "$DATA_DIR"
fi

# Postgres 17 data lives in postgres17/. postgres/ holds the Postgres 15 data:
# step 9.6 copies it to postgres17/ once and keeps it for a rollback.
PG_OLD_DIR="$DATA_DIR/postgres"
PG_NEW_DIR="$DATA_DIR/postgres17"

# ==========================================
# 4.5. Setup Swap File
# ==========================================
echo "=== Setup Swap File ==="
if [ ! -f "$DATA_DIR/swapfile" ]; then
  echo "Creating 2GB swap file..."
  rm -f "$DATA_DIR/swapfile.tmp"
  fallocate -l 2G "$DATA_DIR/swapfile.tmp"
  chmod 600 "$DATA_DIR/swapfile.tmp"
  mkswap "$DATA_DIR/swapfile.tmp"
  mv "$DATA_DIR/swapfile.tmp" "$DATA_DIR/swapfile"
fi

if ! grep -q "$DATA_DIR/swapfile" /proc/swaps; then
  echo "Enabling swap file..."
  swapon "$DATA_DIR/swapfile"
fi

# ==========================================
# 5. Configure Artifact Registry Docker credentials
# ==========================================
log_step "Configure Artifact Registry credentials"
docker-credential-gcr configure-docker --registries="${ar_location}-docker.pkg.dev" >/dev/null 2>&1 || {
  echo "⚠️ Failed to configure Docker credential helper for Artifact Registry"
}

COMPOSE_DIR="/var/lib/docker/compose/n8n"
mkdir -p "$COMPOSE_DIR"

# ==========================================
# 7. Copy docker-compose and healthz-sidecar files
# ==========================================
echo "=== Setup /var/lib/docker/cli-plugins/docker-compose ==="

# Copy compose file (rendered by Terraform templatefile or baked into image)
# On COS, we write the compose file directly since we can't rely on /opt
# Standby pool keeps the boot disk: drop the previous boot's file so compose
# changes (e.g. restart policy) reach a restarted VM, not only a new one.
rm -f "$COMPOSE_DIR/docker-compose.yml"
cp /var/lib/cloud/instance/scripts/docker-compose.cos.yml "$COMPOSE_DIR/docker-compose.yml" 2>/dev/null || true

# If compose file wasn't provided via cloud-init, write it inline
if [ ! -f "$COMPOSE_DIR/docker-compose.yml" ]; then
  cat <<'COMPOSEFILE' > "$COMPOSE_DIR/docker-compose.yml"
services:
  postgres:
    image: $${POSTGRES_IMAGE}
    # "no": on a standby-pool restart dockerd re-runs on-failure containers
    # killed at VM stop, before startup_cos.sh mounts the data disk. Seen
    # 2026-11-26 09:26: postgres started 3 s before cloud-init, found an empty
    # data directory on tmpfs and ran initdb there. startup_cos.sh starts
    # postgres itself, after the mount.
    restart: "no"
    labels:
      container_name: "postgres"
    ports:
      - "127.0.0.1:5432:5432"
    environment:
      POSTGRES_DB: $${DB_NAME}
      POSTGRES_USER: $${DB_USER}
      POSTGRES_PASSWORD: $${DB_PASSWORD}
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U $${DB_USER} -d $${DB_NAME}"]
      # Every check is a "docker exec": about 70 ms of CPU on a 0.25 vCPU VM.
      # Only "docker ps" shows the result, so check rarely. A dependency with
      # "condition: service_healthy" would wait one whole interval at boot.
      interval: 60s
      timeout: 3s
      retries: 3
    volumes:
      - $${DATA_DIR}/postgres17:/var/lib/postgresql/data
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"

  n8n:
    image: $${N8N_IMAGE}
    restart: on-failure
    labels:
      container_name: "n8n"
    ports:
      - "127.0.0.1:5678:5678"
    environment:
      DB_TYPE: postgresdb
      DB_POSTGRESDB_HOST: ${db_host}
      DB_POSTGRESDB_PORT: ${db_port}
      DB_POSTGRESDB_DATABASE: $${DB_NAME}
      DB_POSTGRESDB_USER: $${DB_USER}
      DB_POSTGRESDB_PASSWORD: $${DB_PASSWORD}
      N8N_ENCRYPTION_KEY: $${N8N_KEY}
      N8N_EXECUTIONS_MODE: regular
      N8N_CONCURRENCY_PRODUCTION_LIMIT: 1
      N8N_LOG_LEVEL: error
      EXECUTIONS_DATA_SAVE_ON_SUCCESS: none
      EXECUTIONS_DATA_SAVE_ON_ERROR: all
      EXECUTIONS_DATA_PRUNE: "true"
      EXECUTIONS_DATA_MAX_AGE: 24
      # n8n 2 keeps attachments in files by default. This container has no volume:
      # a recreated VM would lose them, and the backup would not contain them.
      # The second line is for a rollback: n8n 1 has no "database" mode without it.
      N8N_DEFAULT_BINARY_DATA_MODE: database
      N8N_AVAILABLE_BINARY_DATA_MODES: filesystem,database
      # n8n 2 always runs Code nodes in a separate runner process. The runner logs
      # in with a one-time token, valid 30 s by default. On this slow VM it starts
      # later than that, is refused and restarts in a loop (likely the 2026-05-08 outage).
      N8N_RUNNERS_GRANT_TOKEN_TTL: 600
      # Seconds a Code node waits for the runner while it is still starting. Not
      # shorter than the token lifetime, or a Code node gives up on a runner that
      # can still connect.
      N8N_RUNNERS_TASK_REQUEST_TIMEOUT: 600
      # n8n kills a runner that is slow to answer (defaults: 2 s to accept a task,
      # 30 s between heartbeats). A swapping VM can be that slow while healthy.
      N8N_RUNNERS_TASK_ACCEPT_TIMEOUT: 30
      N8N_RUNNERS_HEARTBEAT_INTERVAL: 90
      # Seconds a Code node may run. n8n 3 lowers the default from 300 to 60, too short
      # for a VM that swaps.
      N8N_RUNNERS_TASK_TIMEOUT: 300
      # The VM has 966 MB of RAM for all containers: one Code task at a time, and
      # a heap limit in MB for the runner and for n8n itself. The runner does not
      # inherit NODE_OPTIONS. n8n used up to 323 MB of heap with a trivial workflow
      # (test 2026-12-30): do not set its limit much lower.
      N8N_RUNNERS_MAX_CONCURRENCY: 1
      N8N_RUNNERS_MAX_OLD_SPACE_SIZE: 192
      NODE_OPTIONS: --max-old-space-size=448
      N8N_HOST: $${N8N_PUBLIC_HOST}
      N8N_PROTOCOL: https
      WEBHOOK_URL: https://$${N8N_PUBLIC_HOST}/
      N8N_DIAGNOSTICS_ENABLED: "false"
      N8N_PORT: 5678
      N8N_LISTEN_ADDRESS: 0.0.0.0
      DB_POSTGRESDB_CONNECTION_TIMEOUT: 60000
      N8N_PROXY_HOPS: 1
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:5678/healthz || exit 1"]
      # Same cost as above (about 60 ms). The MIG health check (:8080) and the
      # uptime checks detect a dead n8n; they do not read this status.
      interval: 120s
      timeout: 5s
      retries: 3
      start_period: 420s
    depends_on:
      postgres:
        condition: service_started
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"

  cloudflared:
    image: $${CLOUDFLARED_IMAGE}
    # on-failure: /healthz excludes cloudflared (a Cloudflare outage must not
    # trigger a VM recreate), so Docker itself must restart cloudflared after
    # a crash or OOM. startup_cos.sh stops pre-existing containers before
    # mounting the data disk on standby-pool boots.
    restart: on-failure
    labels:
      container_name: "cloudflared"
    environment:
      TUNNEL_TOKEN: $${CF_TOKEN}
    command: tunnel --no-autoupdate --protocol http2 --metrics 0.0.0.0:2000 run
    ports:
      - "127.0.0.1:2000:2000"
    depends_on:
      - n8n
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"

  healthz-sidecar:
    image: $${HEALTHZ_SIDECAR_IMAGE}
    restart: on-failure
    labels:
      container_name: "healthz-sidecar"
    ports:
      - "8080:8080"
    environment:
      N8N_URL: "http://n8n:5678/healthz"
      POSTGRES_HOST: "${db_host}"
      POSTGRES_PORT: "${db_port}"
      POSTGRES_USER: $${DB_USER}
      POSTGRES_DB: $${DB_NAME}
      POSTGRES_PASSWORD: $${DB_PASSWORD}
      CLOUDFLARED_METRICS_URL: "http://cloudflared:2000/ready"
      BOOTSTRAP_WINDOW_SECONDS: "1800"
    depends_on:
      postgres:
        condition: service_started
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
COMPOSEFILE
fi

# ==========================================
# 8. Copy healthz-sidecar files
# ==========================================
mkdir -p "$COMPOSE_DIR/healthz-sidecar"

# Write healthz-sidecar files inline to ensure self-contained startup
cat <<'EOF' > "$COMPOSE_DIR/healthz-sidecar/Dockerfile"
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

WORKDIR /opt

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY healthz_server.py .

RUN useradd -r -u 10001 -s /sbin/nologin appuser \
    && chown -R appuser:appuser /opt

USER 10001

EXPOSE 8080

CMD ["python3", "healthz_server.py"]
EOF

cat <<'EOF' > "$COMPOSE_DIR/healthz-sidecar/requirements.txt"
psycopg2-binary==2.9.13
EOF

cat <<'EOF' > "$COMPOSE_DIR/healthz-sidecar/healthz_server.py"
"""
healthz-sidecar: Lightweight HTTP health-check server for COS deployments.

Endpoints:
  /healthz      — Returns 200 during bootstrap grace window (first BOOTSTRAP_WINDOW_SECONDS),
                   after that checks local postgres and n8n only (MIG liveness; a tunnel
                   outage is still seen by the external uptime check through Cloudflare,
                   which alerts the owner, and recreating the VM does not fix Cloudflare).
  /healthz/deep — All-or-nothing deep check:
                   1. Postgres SELECT 1 completes in < 1s
                   2. n8n /healthz responds with HTTP 200 in < 2s
                   3. Container cloudflared is in state running (via metrics endpoint)
                   Returns HTTP 200 only when ALL three pass.
                   Returns HTTP 503 with JSON body identifying which check failed.

Requirements: 8.6, 8.7, 8.8, 8.9
"""

import http.server
import json
import os
import socket
import socketserver
import sys
import threading
import time
import urllib.request
import urllib.error

import psycopg2

# Configuration from environment
BOOTSTRAP_WINDOW_SECONDS = int(os.environ.get("BOOTSTRAP_WINDOW_SECONDS", "1800"))
CACHE_TTL_SECONDS = float(os.environ.get("HEALTHZ_CACHE_TTL_SECONDS", "3.0"))
POSTGRES_HOST = os.environ.get("POSTGRES_HOST", "postgres")
POSTGRES_PORT = int(os.environ.get("POSTGRES_PORT", "5432"))
POSTGRES_USER = os.environ.get("POSTGRES_USER", "n8n")
POSTGRES_DB = os.environ.get("POSTGRES_DB", "n8n")
POSTGRES_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "")
N8N_URL = os.environ.get("N8N_URL", "http://n8n:5678/healthz")
CLOUDFLARED_METRICS_URL = os.environ.get("CLOUDFLARED_METRICS_URL", "http://cloudflared:2000/ready")

PORT = int(os.environ.get("HEALTHZ_PORT", "8080"))

_CACHE_LOCK = threading.Lock()
_CHECK_CACHE: dict[bool, tuple[float, bool, list[dict]]] = {}



def _boot_time() -> float:
    """VM boot time, so a sidecar restart does not reopen the grace window.

    /proc/uptime is not namespaced in Docker: it shows host uptime.
    Falls back to process start if it cannot be read.
    """
    try:
        with open("/proc/uptime") as f:
            return time.time() - float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return time.time()


START_TIME = _boot_time()


def check_postgres() -> dict:
    """
    Check Postgres connectivity.

    Important:
    - MIG health checks should validate availability, not performance SLA.
    - Temporary latency spikes must NOT mark the VM unhealthy.
    """

    start = time.time()

    try:
        conn = psycopg2.connect(
            host=POSTGRES_HOST,
            port=POSTGRES_PORT,
            user=POSTGRES_USER,
            password=POSTGRES_PASSWORD,
            dbname=POSTGRES_DB,
            connect_timeout=3,
            options="-c statement_timeout=3000",
        )

        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.close()

        finally:
            conn.close()

        elapsed = time.time() - start

        return {
            "ok": True,
            "check": "postgres",
            "latency_ms": int(elapsed * 1000),
        }

    except Exception as e:
        print(f"healthz postgres check failed: {e}", file=sys.stderr, flush=True)
        return {
            "ok": False,
            "check": "postgres",
            "error": "postgres unavailable",
        }

def check_n8n() -> dict:
    """Check n8n /healthz responds with HTTP 200."""
    start = time.time()
    try:
        req = urllib.request.Request(N8N_URL, method="GET")
        with urllib.request.urlopen(req, timeout=4) as resp:
            status = resp.status
            resp.read()
            elapsed = time.time() - start
            if status == 200:
                return {"ok": True, "check": "n8n", "latency_ms": int(elapsed * 1000)}
            return {"ok": False, "check": "n8n", "error": f"HTTP {status}"}
    except Exception as e:
        print(f"healthz n8n check failed: {e}", file=sys.stderr, flush=True)
        return {"ok": False, "check": "n8n", "error": "n8n unavailable"}


def check_cloudflared() -> dict:
    """Check cloudflared container is in state running via its metrics/ready endpoint."""
    start = time.time()
    try:
        req = urllib.request.Request(CLOUDFLARED_METRICS_URL, method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            status = resp.status
            elapsed = time.time() - start
            if status == 200:
                return {"ok": True, "check": "cloudflared", "latency_ms": int(elapsed * 1000)}
            return {"ok": False, "check": "cloudflared", "error": f"HTTP {status}"}
    except Exception as e:
        print(f"healthz cloudflared check failed: {e}", file=sys.stderr, flush=True)
        return {"ok": False, "check": "cloudflared", "error": "cloudflared unavailable"}


def run_deep_checks(include_tunnel: bool = True) -> tuple[bool, list[dict]]:
    """Run deep checks with short single-flight caching. Returns (all_ok, results)."""
    with _CACHE_LOCK:
        now = time.monotonic()
        cached = _CHECK_CACHE.get(include_tunnel)
        if cached is not None and CACHE_TTL_SECONDS > 0 and (now - cached[0]) < CACHE_TTL_SECONDS:
            return cached[1], cached[2]

        results = [
            check_postgres(),
            check_n8n(),
        ]
        if include_tunnel:
            results.append(check_cloudflared())
        all_ok = all(r["ok"] for r in results)
        _CHECK_CACHE[include_tunnel] = (time.monotonic(), all_ok, results)
        return all_ok, results


class HealthHandler(http.server.BaseHTTPRequestHandler):
    """HTTP request handler for health endpoints."""

    timeout = 10

    def log_message(self, format, *args):
        """Suppress default access logging to reduce noise."""
        pass

    def do_GET(self):
        if self.path == "/healthz":
            self._handle_healthz()
        elif self.path == "/healthz/deep":
            self._handle_deep()
        else:
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": "not found"}).encode())

    def _handle_healthz(self):
        """Bootstrap grace: return 200 during first BOOTSTRAP_WINDOW_SECONDS.
        After that, check local postgres and n8n only (skip tunnel for MIG liveness)."""
        uptime = time.time() - START_TIME

        if uptime < BOOTSTRAP_WINDOW_SECONDS:
            # During bootstrap grace, always return 200
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = {
                "status": "bootstrap",
                "uptime_seconds": int(uptime),
                "grace_remaining_seconds": int(BOOTSTRAP_WINDOW_SECONDS - uptime),
            }
            self.wfile.write(json.dumps(body).encode())
            return

        # Skip cloudflared here: recreating the VM cannot fix a Cloudflare outage,
        # and the external uptime check through Cloudflare still alerts the owner.
        self._handle_deep(include_tunnel=False)

    def _handle_deep(self, include_tunnel: bool = True):
        """All-or-nothing health check (includes tunnel by default)."""
        all_ok, results = run_deep_checks(include_tunnel=include_tunnel)

        if all_ok:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            body = {"status": "healthy", "checks": results}
            self.wfile.write(json.dumps(body).encode())
        else:
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            failed = [r for r in results if not r["ok"]]
            body = {
                "status": "unhealthy",
                "checks": results,
                "failed": failed,
            }
            self.wfile.write(json.dumps(body).encode())


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Allow concurrent health check requests."""
    allow_reuse_address = True
    daemon_threads = True


def main():
    print(f"healthz-sidecar starting on port {PORT}")
    print(f"  BOOTSTRAP_WINDOW_SECONDS={BOOTSTRAP_WINDOW_SECONDS}")
    print(f"  POSTGRES_HOST={POSTGRES_HOST}:{POSTGRES_PORT}")
    print(f"  N8N_URL={N8N_URL}")
    print(f"  CLOUDFLARED_METRICS_URL={CLOUDFLARED_METRICS_URL}")

    with ThreadedTCPServer(("", PORT), HealthHandler) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
EOF

# ==========================================
# 9. Pull images sequentially (avoids swap/IOPS thrashing on e2-micro)
# ==========================================
cd "$COMPOSE_DIR"

# True if reference $1 names exact content: a digest, or an Artifact Registry
# mirror tag ending in the first 8 hex digits of the digest of its source $2.
is_pinned() {
  local digest="$${2##*@sha256:}"
  [[ "$1" =~ @sha256:[0-9a-f]{64}$ ]] && return 0
  [[ "$digest" =~ ^[0-9a-f]{64}$ && "$1" == *"-$${digest:0:8}" ]]
}

pull_image() {
  local name="$1"
  local primary="$2"
  local fallback="$3"
  local timeout_sec="$4"
  # The standby pool keeps the boot disk, so the image is usually there. A
  # pinned one cannot be stale: use it without asking the registry, which
  # may be down or hanging. The fallback is the same content as the primary.
  if is_pinned "$primary" "$fallback"; then
    local ref
    for ref in "$primary" "$fallback"; do
      if is_pinned "$ref" "$fallback" && docker image inspect "$ref" >/dev/null 2>&1; then
        log_step "Using local $name ($ref)"
        PULLED_IMAGE="$ref"
        return 0
      fi
    done
  fi
  log_step "Pulling $name ($primary)"
  # Up to 3 attempts: one transient AR error must not drop us to Docker Hub.
  # A timeout (exit 124) is not retried: 3 x 1800 s for n8n would outlast
  # the auto-healing initial delay (2400 s).
  local attempt rc
  for attempt in 1 2 3; do
    if timeout "$timeout_sec" docker pull "$primary"; then
      PULLED_IMAGE="$primary"
      return 0
    else
      rc=$?
    fi
    [ "$rc" -eq 124 ] && break
    [ "$attempt" -lt 3 ] && sleep 5
  done
  if [ -n "$fallback" ] && [ "$fallback" != "$primary" ]; then
    echo "⚠️ AR pull failed for $name → fallback to $fallback"
    for attempt in 1 2 3; do
      if timeout "$timeout_sec" docker pull "$fallback"; then
        PULLED_IMAGE="$fallback"
        return 0
      else
        rc=$?
      fi
      [ "$rc" -eq 124 ] && break
      [ "$attempt" -lt 3 ] && sleep 5
    done
  fi
  return 1
}

pull_image "postgres" "${postgres_ar_image}" "${postgres_image}" 600 || {
  startup_failed "Docker pull failed for postgres"
}
POSTGRES_TARGET="$PULLED_IMAGE"

pull_image "cloudflared" "${cloudflared_ar_image}" "${cloudflared_image}" 600 || {
  startup_failed "Docker pull failed for cloudflared"
}
CF_TARGET="$PULLED_IMAGE"

pull_image "n8n" "${n8n_ar_image}" "${n8n_image}" 1800 || {
  startup_failed "Docker pull failed for n8n"
}
N8N_TARGET="$PULLED_IMAGE"

SIDECAR_TARGET="${healthz_sidecar_ar_image}"
log_step "Pulling healthz-sidecar ($SIDECAR_TARGET)"
# The sidecar tag is pushed again on every deploy, so always ask the registry.
# If that fails, a local copy under a source-hash tag (deploy.yml) is the same
# source version; "latest" may be old, so it is rebuilt.
if ! timeout 600 docker pull "$SIDECAR_TARGET"; then
  if [[ "$SIDECAR_TARGET" =~ :[0-9a-f]{12}$ ]] && docker image inspect "$SIDECAR_TARGET" >/dev/null 2>&1; then
    echo "⚠️ AR pull failed for healthz-sidecar → using the local copy"
  else
    echo "⚠️ AR pull failed for healthz-sidecar → building locally..."
    docker build -t "$SIDECAR_TARGET" "$COMPOSE_DIR/healthz-sidecar"
  fi
fi

# ==========================================
# 9.5 Write environment file
# ==========================================
log_step "Write .env"
# Escape backslashes, double-quotes, and '$' so Docker Compose V2 dotenv
# parsing never interpolates or corrupts rotated secrets.
dotenv_quote() {
  local v="$1"
  v="$${v//\\/\\\\}"
  v="$${v//\"/\\\"}"
  v="$${v//\$/\\\$}"
  printf '"%s"' "$v"
}
(
  umask 077
  cat <<EOF > "$COMPOSE_DIR/.env"
CF_TOKEN=$(dotenv_quote "$CF_TOKEN")
N8N_KEY=$(dotenv_quote "$N8N_KEY")
DB_PASSWORD=$(dotenv_quote "$DB_PASSWORD")
DB_NAME=${db_name}
DB_USER=${db_user}
N8N_IMAGE=$N8N_TARGET
CLOUDFLARED_IMAGE=$CF_TARGET
POSTGRES_IMAGE=$POSTGRES_TARGET
HEALTHZ_SIDECAR_IMAGE=$SIDECAR_TARGET
DATA_DIR=$DATA_DIR
N8N_PUBLIC_HOST=${n8n_public_host}
EOF
)
chmod 600 "$COMPOSE_DIR/.env"

# ==========================================
# 9.6 Move the database from Postgres 15 to 17 (runs once)
# ==========================================
# Postgres 17 cannot open a Postgres 15 data directory. n8n is not running yet,
# so nothing is written between the copy and the first start on 17.
# Each attempt builds the copy in its own postgres17.try-<time> directory and
# renames it to postgres17 only after every table matched: a boot that stops
# halfway starts again from the original. This step deletes no directories.
PG15_IMAGE="docker.io/library/postgres:15-alpine@sha256:9b8a3e9df409af98166c2faa940273f65a7a09fe4d5639c12027106aaaf3f8c1"

pg_move_cleanup() { # containers only
  # stop -t: a clean stop, so the old data directory needs no crash recovery.
  docker stop -t 60 pgmove-old pgmove-new >/dev/null 2>&1 || true
  docker container rm pgmove-old pgmove-new >/dev/null 2>&1 || true
}

pg_move_wait() { # container
  local i
  # TCP, not the socket: the image's temporary init server has no TCP.
  for i in {1..90}; do
    docker exec "$1" pg_isready -q -h 127.0.0.1 -U "${db_user}" && return 0
    sleep 2
  done
  docker logs --tail 30 "$1" 2>&1 || true
  return 1
}

# One line per table: name, row count, order-independent content hash.
pg_move_snapshot() { # socket directory of the server
  docker exec -i pgmove-new psql -X -h "$1" -U "${db_user}" -d "${db_name}" -At -v ON_ERROR_STOP=1 <<'SQL'
SELECT format('SELECT %L, count(*), coalesce(sum((''x'' || left(md5(x::text), 15))::bit(60)::bigint), 0) FROM %I.%I x',
              schemaname || '.' || tablename, schemaname, tablename)
FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
ORDER BY schemaname, tablename \gexec
SELECT 'sequence', schemaname, sequencename, last_value FROM pg_sequences ORDER BY 2, 3;
SELECT 'indexes', count(*) FROM pg_indexes WHERE schemaname NOT IN ('pg_catalog', 'information_schema');
SQL
}

pg_move() { # prints the reason and returns 1 on any failure
  local try used free before after
  try="$PG_NEW_DIR.try-$(date -u +%Y%m%dT%H%M%S)"
  used=$(du -sk "$PG_OLD_DIR" | cut -f1)
  free=$(df -Pk "$DATA_DIR" | awk 'NR==2 {print $4}')
  if [ "$free" -lt $((used * 2 + 204800)) ]; then
    echo "not enough disk space: data $used KB, free $free KB"; return 1
  fi
  pull_image "postgres15" "$PG15_IMAGE" "" 600 || { echo "pull of Postgres 15 failed"; return 1; }
  pg_move_cleanup
  { mkdir "$try" && chown 70:70 "$try"; } || { echo "cannot create $try"; return 1; }

  # The two servers have no network. The new one reaches the old one through
  # its socket, shared as a volume.
  docker run -d --name pgmove-old --network none \
    -v "$PG_OLD_DIR:/var/lib/postgresql/data" -v pgmove-old-sock:/var/run/postgresql \
    "$PG15_IMAGE" >/dev/null || { echo "Postgres 15 did not start"; return 1; }
  # The password goes through the environment, never on a command line.
  POSTGRES_PASSWORD="$DB_PASSWORD" docker run -d --name pgmove-new --network none \
    -e POSTGRES_PASSWORD -e POSTGRES_USER="${db_user}" -e POSTGRES_DB="${db_name}" \
    -v "$try:/var/lib/postgresql/data" -v pgmove-old-sock:/old-sock \
    "$POSTGRES_TARGET" >/dev/null || { echo "Postgres 17 did not start"; return 1; }
  pg_move_wait pgmove-old || { echo "Postgres 15 not ready"; return 1; }
  pg_move_wait pgmove-new || { echo "Postgres 17 not ready"; return 1; }

  timeout 900 docker exec pgmove-new sh -ec \
    'pg_dump -h /old-sock -U "$1" -d "$2" -Fc -f /tmp/move.dump
     pg_restore -U "$1" -d "$2" --exit-on-error --single-transaction /tmp/move.dump
     psql -X -q -U "$1" -d "$2" -c ANALYZE' sh "${db_user}" "${db_name}" \
    || { echo "dump or restore failed"; return 1; }

  before=$(pg_move_snapshot /old-sock) || { echo "cannot read the old database"; return 1; }
  after=$(pg_move_snapshot /var/run/postgresql) || { echo "cannot read the new database"; return 1; }
  if [ -z "$before" ] || [ "$before" != "$after" ]; then
    diff <(echo "$before") <(echo "$after") | head -20 || true
    echo "the copy differs from the original"; return 1
  fi
  echo "✅ $(echo "$before" | wc -l) checks match (tables, sequences, indexes)"

  pg_move_cleanup
  sync
  mv -T "$try" "$PG_NEW_DIR" || { echo "cannot rename $try"; return 1; }
}

if [ ! -f "$PG_NEW_DIR/PG_VERSION" ] && [ -f "$PG_OLD_DIR/PG_VERSION" ]; then
  log_step "Moving the database from Postgres 15 to 17"
  # mv -T replaces an empty postgres17/ and refuses one with files in it.
  if ! pg_move; then
    pg_move_cleanup
    startup_failed "Postgres 15 to 17 move failed; $PG_OLD_DIR is kept (Runbook.md §7.7)"
  fi
  echo "✅ Database moved to Postgres 17; $PG_OLD_DIR kept for rollback"
fi

# uid 70: postgres in the alpine image
mkdir -p "$PG_NEW_DIR"
if [ "$(stat -c '%u:%g' "$PG_NEW_DIR")" != "70:70" ]; then
  chown -R 70:70 "$PG_NEW_DIR"
fi

# ==========================================
# 10. Start services in order
# ==========================================
log_step "Starting Postgres"
$COMPOSE_CMD up -d postgres || {
  $COMPOSE_CMD logs --no-log-prefix -n 50 postgres 2>/dev/null || docker logs --tail 50 n8n-postgres-1 2>/dev/null || true
  startup_failed "$COMPOSE_CMD up postgres failed"
}

echo "=== Waiting for Postgres ==="
READY=false
for i in {1..60}; do
  if $COMPOSE_CMD exec -T postgres pg_isready -U ${db_user} >/dev/null 2>&1; then
    if $COMPOSE_CMD exec -T postgres psql -U ${db_user} -d postgres -c "SELECT 1;" >/dev/null 2>&1; then
      echo "✅ Postgres fully ready"
      READY=true
      break
    fi
  fi
  echo "⏳ Waiting for Postgres ($i/60)..."
  sleep 2
done

if [ "$READY" != "true" ]; then
  $COMPOSE_CMD logs --no-log-prefix -n 50 postgres 2>/dev/null || docker logs --tail 50 n8n-postgres-1 2>/dev/null || true
  startup_failed "Postgres not ready after 120s"
fi

# Sync DB role password from container env so secret rotation takes effect on existing data dirs.
# psql reads the secret with \getenv (psql 15+), so it never appears on any
# process command line (ps on the host shows container processes too).
# "\\\\getenv": the shell's double quotes and printf each halve the backslashes.
# Output stays hidden: a psql error can echo the statement with the secret.
PW_RC=0
$COMPOSE_CMD exec -T postgres sh -c 'printf "\\\\getenv u POSTGRES_USER\n\\\\getenv p POSTGRES_PASSWORD\nALTER USER :\"u\" WITH PASSWORD :'\''p'\'';\n" | psql -U "$POSTGRES_USER" -d postgres -v ON_ERROR_STOP=1 >/dev/null 2>&1' || PW_RC=$?
if [ "$PW_RC" -ne 0 ]; then
  startup_failed "could not sync the Postgres role password (psql rc=$PW_RC)"
fi
echo "✅ Postgres password synced with Secret Manager"

log_step "Starting Application Containers"
$COMPOSE_CMD up -d n8n cloudflared healthz-sidecar || {
  $COMPOSE_CMD logs --no-log-prefix -n 100 2>/dev/null || docker logs --tail 100 n8n-n8n-1 2>/dev/null || true
  startup_failed "$COMPOSE_CMD up apps failed"
}

# ==========================================
# 11. Setup Automated Backup System (Daily)
# ==========================================
# Installed before the startup verification loop so a temporary Cloudflare
# outage during boot never leaves a surviving VM without backups or monitoring.
echo "=== Setting up automated backups ==="

cat <<'BACKUPSCRIPT' > "/var/lib/docker/compose/n8n/n8n-backup.sh"
#!/bin/bash
# Daily n8n backup to GCS: pg_dumpall + one JSON per workflow.
# Every run writes one entry to Cloud Logging (log "n8n_backup"); a failed
# run writes "CRITICAL: n8n backup failed", which the n8n_backup_critical
# alert (terraform/monitoring.tf) catches. This unit's journal does not
# reach Cloud Logging on COS, so the entry is written via the API.
set -o pipefail

BACKUP_BUCKET="${BACKUP_BUCKET_NAME}"
MD="http://metadata.google.internal/computeMetadata/v1"
STAMP=$(date +%Y%m%dT%H%M%S)
# On disk: /tmp is RAM on COS, and the dump contains attachments.
WORK=$(mktemp -d -p /var/lib/docker/compose/n8n)
trap 'rm -rf "$${WORK}"' EXIT
ERRORS=""
UPLOADED=""

fail() {
  echo "❌ Error: $1" >&2
  ERRORS="$${ERRORS}$1; "
}

md() {
  curl -sf --max-time 10 --retry 3 -H "Metadata-Flavor: Google" "$${MD}/$1"
}

# A fresh token per call: one fetched at the start can expire mid-run.
token() {
  md "instance/service-accounts/default/token" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p'
}

upload() { # file, object name
  local code name="$2" try
  # The VM role is objectCreator: it cannot overwrite. If an attempt stored
  # the object but its response was lost, a retry under the same name gets
  # 403. So each retry uses its own name: backup-<stamp>-retry2.sql.gz.
  for try in 1 2 3; do
    if [ "$${try}" -gt 1 ]; then
      name="$${2%%.*}-retry$${try}.$${2#*.}"
      sleep 5
    fi
    code=$(curl -s -o /dev/null -w "%%{http_code}" --max-time 300 \
      -X POST -T "$1" \
      -H "Authorization: Bearer $(token)" \
      -H "Content-Type: application/gzip" \
      "https://storage.googleapis.com/upload/storage/v1/b/$${BACKUP_BUCKET}/o?uploadType=media&name=$${name}") || true
    if [ "$${code}" = "200" ]; then
      echo "✅ Uploaded gs://$${BACKUP_BUCKET}/$${name}"
      UPLOADED="$${UPLOADED:+$${UPLOADED}, }$${name}"
      return 0
    fi
  done
  fail "GCS upload of $2 failed with HTTP code $${code}"
  return 1
}

log_result() { # severity, text
  local text
  text=$(printf '%s' "$2" | tr -d '"\\\r\n')
  curl -sf -o /dev/null --retry 3 --retry-all-errors --max-time 30 -X POST \
    -H "Authorization: Bearer $(token)" \
    -H "Content-Type: application/json" \
    -d "{\"entries\":[{\"logName\":\"projects/$(md project/project-id)/logs/n8n_backup\",\"resource\":{\"type\":\"gce_instance\",\"labels\":{\"instance_id\":\"$(md instance/id)\",\"zone\":\"$(md instance/zone | sed 's#.*/##')\"}},\"severity\":\"$1\",\"textPayload\":\"$${text}\"}]}" \
    "https://logging.googleapis.com/v2/entries:write" || echo "❌ Error: could not write the result to Cloud Logging" >&2
}

# The same files as "n8n export:workflow", read straight from Postgres: a second
# n8n process costs ~250 MB and ~12 s on this VM. The query names its columns,
# so it first compares the schema with the one it was written for. After any
# change (an n8n upgrade) it prints nothing and the n8n command below runs.
workflows_sql() {
  cat <<'EXPORTSQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT coalesce(string_agg(line, E'\n' ORDER BY line COLLATE "C") = concat_ws(E'\n',
  'project createdAt:timestamptz creatorId:uuid customTelemetryTags:json description:varchar icon:json id:varchar name:varchar type:varchar updatedAt:timestamptz',
  'shared_workflow createdAt:timestamptz projectId:varchar role:text updatedAt:timestamptz workflowId:varchar',
  'tag_entity createdAt:timestamptz id:varchar name:varchar updatedAt:timestamptz',
  'workflow_entity active:bool activeVersionId:varchar connections:json createdAt:timestamptz description:text id:varchar isArchived:bool meta:json name:varchar nodeGroups:json nodes:json parentFolderId:varchar pinData:json settings:json sourceWorkflowId:varchar staticData:json triggerCount:int4 updatedAt:timestamptz versionCounter:int4 versionId:bpchar',
  'workflow_history authors:varchar autosaved:bool connections:json createdAt:timestamptz description:text name:varchar nodeGroups:json nodes:json settings:json updatedAt:timestamptz versionId:varchar workflowId:varchar',
  'workflows_tags tagId:varchar workflowId:varchar'), false) AS known
FROM (SELECT table_name || ' ' || string_agg(column_name || ':' || udt_name, ' ' ORDER BY column_name COLLATE "C") AS line
      FROM information_schema.columns
      WHERE table_schema = current_schema()
        AND table_name IN ('project', 'shared_workflow', 'tag_entity', 'workflow_entity', 'workflow_history', 'workflows_tags')
        -- Databases upgraded from n8n 2.x keep workflow_history.isDisposable;
        -- fresh 3.7.8 installs omit it, and export:workflow never reads it.
        AND NOT (table_name = 'workflow_history' AND column_name = 'isDisposable' AND udt_schema = 'pg_catalog' AND udt_name = 'bool' AND domain_name IS NULL)
      GROUP BY table_name) t \gset
\if :known
-- First line: how many files must follow. Then: file name, tab, JSON.
SELECT count(*) FROM workflow_entity;
-- An id with a slash, backslash (the import reads it as a slash) or control
-- character must not become a path, and one
-- with a leading dot would give a hidden file, which the import skips.
-- translate(): JSON allows no raw tab or line break inside a string, so only
-- the spacing of stored json columns changes.
WITH ts AS (SELECT 'YYYY-MM-DD"T"HH24:MI:SS.MS"Z"'::text f)
SELECT CASE WHEN w.id ~ '^[.]|[/\\[:cntrl:]]'
    THEN regexp_replace(w.id, '^[.]|[/\\[:cntrl:]]', '_', 'g') || '~' || md5(w.id)
    ELSE w.id END || E'\t' || translate(json_build_object(
 'updatedAt',to_char(w."updatedAt" AT TIME ZONE 'UTC',ts.f),
 'createdAt',to_char(w."createdAt" AT TIME ZONE 'UTC',ts.f),
 'id',w.id,'name',w.name,'description',w.description,'active',w.active,'isArchived',w."isArchived",
 'nodes',COALESCE(h.nodes,w.nodes),'connections',COALESCE(h.connections,w.connections),
 'settings',w.settings,'staticData',w."staticData",'meta',w.meta,
 'nodeGroups',COALESCE(h."nodeGroups",w."nodeGroups"),'pinData',w."pinData",
 'versionId',COALESCE(h."versionId",w."versionId"),'activeVersionId',w."activeVersionId",
 'versionCounter',w."versionCounter",'triggerCount',w."triggerCount",'sourceWorkflowId',w."sourceWorkflowId",
 'tags',COALESCE((SELECT json_agg(json_build_object(
     'updatedAt',to_char(t."updatedAt" AT TIME ZONE 'UTC',ts.f),
     'createdAt',to_char(t."createdAt" AT TIME ZONE 'UTC',ts.f),'id',t.id,'name',t.name))
   FROM workflows_tags wt JOIN tag_entity t ON t.id=wt."tagId" WHERE wt."workflowId"=w.id),'[]'::json),
 'shared',COALESCE((SELECT json_agg(json_build_object(
     'updatedAt',to_char(s."updatedAt" AT TIME ZONE 'UTC',ts.f),
     'createdAt',to_char(s."createdAt" AT TIME ZONE 'UTC',ts.f),
     'role',s.role,'workflowId',s."workflowId",'projectId',s."projectId",
     'project',json_build_object(
       'updatedAt',to_char(p."updatedAt" AT TIME ZONE 'UTC',ts.f),
       'createdAt',to_char(p."createdAt" AT TIME ZONE 'UTC',ts.f),
       'id',p.id,'name',p.name,'type',p.type,'icon',p.icon,'description',p.description,
       'customTelemetryTags',p."customTelemetryTags",'creatorId',p."creatorId")))
   FROM shared_workflow s JOIN project p ON p.id=s."projectId" WHERE s."workflowId"=w.id),'[]'::json),
 'versionMetadata',CASE WHEN h."versionId" IS NULL THEN NULL ELSE json_build_object('name',h.name,'description',h.description) END
)::text, E'\t\n\r', '   ')
FROM workflow_entity w CROSS JOIN ts
LEFT JOIN workflow_history h ON h."workflowId"=w.id AND h."versionId"=w."versionId";
\else
\warn sql_export: schema mismatch, falling back to n8n CLI
\endif
EXPORTSQL
}

# Fails on a SQL error, a changed schema, no workflows or a wrong file count.
# The files stay under WORK, which the exit trap removes.
# Split in bash, not awk: COS ships mawk in sandbox mode, where `> file` fails.
sql_export() { # output archive
  local dir="$${WORK}/sql"
  local ps
  mkdir "$${dir}" || return 1
  workflows_sql |
    docker exec -i "$${PG_CONTAINER}" psql -X -q -At -v ON_ERROR_STOP=1 -v FETCH_COUNT=100 \
      -U "${db_user}" -d "${db_name}" |
    (
      fail_sql() { echo "sql_export: $1" >&2; exit 1; }
      set -C
      tab=$'\t'
      IFS= read -r want || fail_sql "no output from psql"
      case "$${want}" in
        ''|*[!0-9]*) fail_sql "non-numeric row count" ;;
      esac
      [ "$${want}" -gt 0 ] || fail_sql "zero workflows"
      n=0
      while IFS= read -r line; do
        case "$${line}" in
          *"$${tab}"*) ;;
          *) fail_sql "missing tab separator" ;;
        esac
        name="$${line%%"$${tab}"*}"
        body="$${line#*"$${tab}"}"
        case "$${name}" in
          ''|.*|*/*) fail_sql "unsafe workflow name" ;;
        esac
        [ -n "$${body}" ] || fail_sql "empty workflow body"
        file="$${dir}/$${name}.json"
        [ ! -e "$${file}" ] || fail_sql "duplicate workflow name"
        printf '%s\n' "$${body}" > "$${file}" || fail_sql "failed to write workflow file"
        n=$((n + 1))
      done
      [ -z "$${line}" ] || fail_sql "truncated final line"
      [ "$${n}" -eq "$${want}" ] || fail_sql "row count mismatch ($${n} != $${want})"
    )
  ps=("$${PIPESTATUS[@]}")
  if [ "$${ps[2]}" -ne 0 ]; then
    return 1
  elif [ "$${ps[0]}" -ne 0 ] || [ "$${ps[1]}" -ne 0 ]; then
    echo "sql_export: psql pipeline failed (workflows_sql=$${ps[0]}, psql=$${ps[1]})" >&2
    return 1
  fi
  if ! tar czf "$1" -C "$${dir}" .; then
    echo "sql_export: tar failed" >&2
    return 1
  fi
}

echo "Starting n8n backup to GCS bucket: $${BACKUP_BUCKET}"

# Compose names the containers n8n-<service>-1; the old "docker exec
# postgres" never matched, so no backup was written before 2026-11-27.
container() {
  docker ps -q --filter "label=com.docker.compose.project=n8n" \
    --filter "label=com.docker.compose.service=$1" | head -n1
}
PG_CONTAINER=$(container postgres)

# 1. Postgres dump: workflows, credentials (encrypted), execution history.
#    grep -c, not -q: -q exits at the first match, gunzip gets SIGPIPE and
#    pipefail turns that into a failure.
DUMP="$${WORK}/backup-$${STAMP}.sql.gz"
# restore_n8n_db.sh takes the same lock: its half-done databases must not get
# into the dump.
exec 9>/run/n8n-db.lock
LOCKED=1
if ! flock -w 300 9; then
  LOCKED=""
  fail "a database restore is running (or flock failed) - no dump"
elif [ -z "$${PG_CONTAINER}" ]; then
  fail "postgres container is not running"
elif ! docker exec "$${PG_CONTAINER}" pg_dumpall -U "${db_user}" --exclude-database="${db_name}_*" | gzip > "$${DUMP}"; then
  fail "pg_dumpall failed"
elif ! gunzip -c "$${DUMP}" | grep -c "workflow_entity" >/dev/null; then
  fail "dump is unreadable or has no workflow_entity table"
else
  upload "$${DUMP}" "backup-$${STAMP}.sql.gz"
fi

# 2. Workflows as one JSON file each, also when the dump failed: readable
#    and importable without a Postgres restore (Runbook 7.2).
#    Read with SQL. If that fails (or a restore holds the database), n8n exports:
#    a second process next to the running one, so it gets a smaller
#    heap. n8n 2.50.21 crashes here with 128 MB and works with 160 (2026-12-30).
WF="$${WORK}/workflows-$${STAMP}.tar.gz"
EXPORTED=""
# Looked up after the lock: a restore stops n8n while it holds the lock.
N8N_CONTAINER=$(container n8n)
if [ -z "$${N8N_CONTAINER}" ]; then
  fail "n8n container is not running - workflows not exported"
elif [ -n "$${LOCKED}" ] && sql_export "$${WF}"; then
  EXPORTED="SQL"
elif ! docker exec -u node -e NODE_OPTIONS=--max-old-space-size=256 "$${N8N_CONTAINER}" sh -c \
    'D=$(mktemp -d) && n8n export:workflow --all --separate --output="$D/" >/dev/null && tar czf - -C "$D" .; RC=$?; rm -rf "$D"; exit $RC' \
    > "$${WF}"; then
  fail "n8n export:workflow failed"
else
  EXPORTED="n8n CLI"
fi
if [ -n "$${EXPORTED}" ]; then
  echo "Workflows exported via $${EXPORTED}"
  upload "$${WF}" "workflows-$${STAMP}.tar.gz"
fi

if [ -n "$${ERRORS}" ]; then
  log_result ERROR "CRITICAL: n8n backup failed - $${ERRORS}"
  exit 1
fi
# Real object names: a retried upload has a -retryN name.
log_result INFO "n8n backup ok: $${UPLOADED} (workflows via $${EXPORTED})"
BACKUPSCRIPT

chmod +x "/var/lib/docker/compose/n8n/n8n-backup.sh"

# Write systemd service and timer files for Backups.
# After=cloud-final.service ensures a Persistent=true catch-up run on a
# standby-pool boot waits until startup_cos.sh mounts the disk and starts
# postgres/n8n.
cat <<'EOF' > "/etc/systemd/system/n8n-backup.service"
[Unit]
Description=n8n Postgres + workflows backup to GCS
Requires=docker.service
After=docker.service cloud-final.service

[Service]
Type=oneshot
TimeoutStartSec=15min
ExecStart=/bin/bash /var/lib/docker/compose/n8n/n8n-backup.sh
EOF

# 19:30 Lisbon: the VM runs then (nightly stop at 20:00). A day the VM was
# off at 19:30 is caught up after the next start (Persistent).
cat <<'EOF' > "/etc/systemd/system/n8n-backup.timer"
[Unit]
Description=Run n8n backup daily at 19:30 Lisbon

[Timer]
OnCalendar=*-*-* 19:30:00 Europe/Lisbon
Persistent=true

[Install]
WantedBy=timers.target
EOF

# ==========================================
# 12. Setup Automated RAM/Swap Monitor (60s)
# ==========================================
echo "=== Setting up automated memory monitoring ==="

cat <<'MONITORSCRIPT' > "/var/lib/docker/compose/n8n/n8n-monitor.sh"
#!/bin/bash
set -e
set -o pipefail

# 1. Fetch metadata needed for API
TOKEN_RESPONSE=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token" || echo "")
ACCESS_TOKEN=$(echo "$${TOKEN_RESPONSE}" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')

if [ -z "$${ACCESS_TOKEN}" ]; then
  echo "❌ Error: Failed to fetch access token." >&2
  exit 1
fi

PROJECT_ID=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/project/project-id" || echo "")
INSTANCE_ID=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/id" || echo "")
INSTANCE_NAME=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/name" || echo "")
ZONE_FULL=$(curl -sf --max-time 10 -H "Metadata-Flavor: Google" "http://metadata.google.internal/computeMetadata/v1/instance/zone" || echo "")
ZONE=$(echo "$${ZONE_FULL}" | awk -F/ '{print $NF}')

if [ -z "$${PROJECT_ID}" ] || [ -z "$${INSTANCE_ID}" ] || [ -z "$${ZONE}" ]; then
  echo "❌ Error: Failed to fetch VM metadata." >&2
  exit 1
fi

# 2. Calculate RAM and Swap utilization from /proc/meminfo
MEM_TOTAL=$(grep MemTotal /proc/meminfo | awk '{print $2}')
MEM_AVAIL=$(grep MemAvailable /proc/meminfo | awk '{print $2}')
RAM_UTIL=$(echo | awk "{print (1 - $${MEM_AVAIL}/$${MEM_TOTAL}) * 100}")

SWAP_TOTAL=$(grep SwapTotal /proc/meminfo | awk '{print $2}')
SWAP_FREE=$(grep SwapFree /proc/meminfo | awk '{print $2}')
if [ "$${SWAP_TOTAL}" -gt 0 ]; then
  SWAP_UTIL=$(echo | awk "{print (1 - $${SWAP_FREE}/$${SWAP_TOTAL}) * 100}")
else
  SWAP_UTIL=0
fi

TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# 3. Create time series payload
cat <<EOF > /tmp/monitor-payload.json
{
  "timeSeries": [
    {
      "metric": {
        "type": "custom.googleapis.com/vm/memory/ram_utilization",
        "labels": {
          "instance_name": "$${INSTANCE_NAME}"
        }
      },
      "resource": {
        "type": "gce_instance",
        "labels": {
          "project_id": "$${PROJECT_ID}",
          "instance_id": "$${INSTANCE_ID}",
          "zone": "$${ZONE}"
        }
      },
      "points": [
        {
          "interval": {
            "endTime": "$${TIME}"
          },
          "value": {
            "doubleValue": $${RAM_UTIL}
          }
        }
      ]
    },
    {
      "metric": {
        "type": "custom.googleapis.com/vm/memory/swap_utilization",
        "labels": {
          "instance_name": "$${INSTANCE_NAME}"
        }
      },
      "resource": {
        "type": "gce_instance",
        "labels": {
          "project_id": "$${PROJECT_ID}",
          "instance_id": "$${INSTANCE_ID}",
          "zone": "$${ZONE}"
        }
      },
      "points": [
        {
          "interval": {
            "endTime": "$${TIME}"
          },
          "value": {
            "doubleValue": $${SWAP_UTIL}
          }
        }
      ]
    }
  ]
}
EOF

# 4. Post to Stackdriver Monitoring API
MONITOR_URL="https://monitoring.googleapis.com/v3/projects/$${PROJECT_ID}/timeSeries"
HTTP_CODE=$(curl -s -o /dev/null -w "%%{http_code}" --max-time 30 \
  -X POST \
  -d @/tmp/monitor-payload.json \
  -H "Authorization: Bearer $${ACCESS_TOKEN}" \
  -H "Content-Type: application/json" \
  "$${MONITOR_URL}") || HTTP_CODE="000"

if [ "$${HTTP_CODE}" != "200" ]; then
  echo "❌ Error: Failed to report metrics, HTTP code $${HTTP_CODE}" >&2
  cat /tmp/monitor-payload.json
  rm -f /tmp/monitor-payload.json
  exit 1
fi

echo "✅ Metrics reported: RAM=$${RAM_UTIL}%, Swap=$${SWAP_UTIL}%"
rm -f /tmp/monitor-payload.json
MONITORSCRIPT

chmod +x "/var/lib/docker/compose/n8n/n8n-monitor.sh"

# Write systemd service and timer files for Monitoring
cat <<'EOF' > "/etc/systemd/system/n8n-monitor.service"
[Unit]
Description=n8n RAM and Swap Monitoring Service
Requires=network-online.target
After=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash /var/lib/docker/compose/n8n/n8n-monitor.sh
EOF

cat <<'EOF' > "/etc/systemd/system/n8n-monitor.timer"
[Unit]
Description=Run n8n Memory Monitoring Timer

[Timer]
OnBootSec=60
OnUnitActiveSec=60
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF

echo "=== Enabling and starting systemd timers ==="
systemctl daemon-reload
systemctl enable --now n8n-backup.timer
systemctl enable --now n8n-monitor.timer

# ==========================================
# 13. Verify startup
# ==========================================
log_step "Verifying startup"
HEALTHY=false
for i in {1..60}; do
  n8n_ok=false
  cf_ok=false

  if curl -sf http://127.0.0.1:5678/healthz >/dev/null 2>&1; then
    n8n_ok=true
  fi

  if curl -fsS http://127.0.0.1:2000/ready >/dev/null 2>&1; then
    cf_ok=true
  fi

  if [ "$n8n_ok" = true ] && [ "$cf_ok" = true ]; then
    echo "✅ n8n + cloudflared are up and healthy"
    HEALTHY=true
    break
  fi

  echo "⏳ Waiting ($i/60)..."
  sleep 10
done

if [ "$HEALTHY" = true ]; then
  echo "=== COS Startup complete ==="
  $COMPOSE_CMD ps
  # Standby pool keeps this boot disk (20 GB) for weeks: drop images no
  # container uses (old n8n versions after deploys), keep the running ones.
  docker image prune -af >/dev/null 2>&1 || echo "⚠️ docker image prune failed"
else
  $COMPOSE_CMD logs --no-log-prefix -n 100 2>/dev/null || true
  startup_failed "n8n stack not healthy after startup"
fi

echo "=== ALL DONE ==="
exit 0
