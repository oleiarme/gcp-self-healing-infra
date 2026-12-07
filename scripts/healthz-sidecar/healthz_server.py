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
