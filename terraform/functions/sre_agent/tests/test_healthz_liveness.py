"""Liveness vs deep health checks in healthz-sidecar.

Why: MIG autohealing probes /healthz (8 fails x 60 s). Previously /healthz
called /healthz/deep after the bootstrap window, which included
check_cloudflared(). A Cloudflare edge outage > 70 s (the limit then) caused the MIG to
destroy and recreate a healthy VM (~17 min cold start) repeatedly, even though
recreating the VM cannot fix an outage at Cloudflare. /healthz must check only
local postgres and n8n, while /healthz/deep keeps all three checks for
diagnostics. scripts/startup_cos.sh embeds an inline copy that must match.
"""

import importlib.util
import json
import os
import re
import sys
import threading
import types
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest.mock import patch

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")


def _read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as f:
        return f.read()


def _load_sidecar(uptime_text):
    """Import healthz_server.py with psycopg2 stubbed and /proc/uptime faked."""
    path = os.path.join(ROOT, "scripts", "healthz-sidecar", "healthz_server.py")
    spec = importlib.util.spec_from_file_location("healthz_server_under_test", path)
    module = importlib.util.module_from_spec(spec)
    real_open = open

    def fake_open(file, *args, **kwargs):
        if file == "/proc/uptime":
            if uptime_text is None:
                raise FileNotFoundError(file)
            from io import StringIO

            return StringIO(uptime_text)
        return real_open(file, *args, **kwargs)

    with patch.dict(sys.modules, {"psycopg2": types.ModuleType("psycopg2")}), \
         patch("builtins.open", fake_open), \
         patch("time.time", return_value=100_000.0):
        spec.loader.exec_module(module)
    return module


@contextmanager
def _running_sidecar(module):
    server = module.ThreadedTCPServer(("127.0.0.1", 0), module.HealthHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def _get_json(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def test_healthz_ignores_cloudflared_outage_after_bootstrap():
    module = _load_sidecar("7200.00 1000.00\n")
    with patch.object(module, "check_postgres", return_value={"ok": True, "check": "postgres", "latency_ms": 1}), \
         patch.object(module, "check_n8n", return_value={"ok": True, "check": "n8n", "latency_ms": 2}), \
         patch.object(module, "check_cloudflared", return_value={"ok": False, "check": "cloudflared", "error": "HTTP 503"}), \
         _running_sidecar(module) as base:
        status, body = _get_json(f"{base}/healthz")
        assert status == 200
        assert body["status"] == "healthy"
        assert [c["check"] for c in body["checks"]] == ["postgres", "n8n"]

        deep_status, deep_body = _get_json(f"{base}/healthz/deep")
        assert deep_status == 503
        assert deep_body["status"] == "unhealthy"
        assert [c["check"] for c in deep_body["failed"]] == ["cloudflared"]


def test_healthz_returns_503_when_postgres_fails():
    module = _load_sidecar("7200.00 1000.00\n")
    with patch.object(module, "check_postgres", return_value={"ok": False, "check": "postgres", "error": "conn refused"}), \
         patch.object(module, "check_n8n", return_value={"ok": True, "check": "n8n", "latency_ms": 2}), \
         patch.object(module, "check_cloudflared", return_value={"ok": True, "check": "cloudflared", "latency_ms": 3}), \
         _running_sidecar(module) as base:
        status, body = _get_json(f"{base}/healthz")
        assert status == 503
        assert body["status"] == "unhealthy"
        assert [c["check"] for c in body["failed"]] == ["postgres"]


def test_startup_cos_inline_healthz_keeps_cloudflared_out_of_liveness():
    startup = _read(ROOT, "scripts", "startup_cos.sh")
    match = re.search(
        r"cat <<'EOF' > \"\$COMPOSE_DIR/healthz-sidecar/healthz_server\.py\"\n(.*?)\nEOF\n",
        startup,
        re.DOTALL,
    )
    assert match, "inline healthz_server.py heredoc not found in scripts/startup_cos.sh"
    inline = match.group(1)

    assert re.search(r"def run_deep_checks\(include_tunnel:\s*bool\s*=\s*True\)", inline)
    assert re.search(r"if include_tunnel:\s+results\.append\(check_cloudflared\(\)\)", inline)
    assert re.search(r"def _handle_healthz\(self\):.*?self\._handle_deep\(include_tunnel=False\)", inline, re.DOTALL)
    assert re.search(r"def _handle_deep\(self,\s*include_tunnel:\s*bool\s*=\s*True\):", inline)


def test_startup_cos_inline_sidecar_is_identical_to_the_file():
    """The inline copy is built when the AR image pull fails. It had drifted:
    it lacked _boot_time(), so a sidecar restart reopened the 30-minute
    "always healthy" window and hid a dead n8n from the MIG."""
    startup = _read(ROOT, "scripts", "startup_cos.sh")
    match = re.search(
        r"cat <<'EOF' > \"\$COMPOSE_DIR/healthz-sidecar/healthz_server\.py\"\n(.*?)\nEOF\n",
        startup,
        re.DOTALL,
    )
    assert match
    inline = match.group(1).replace("$${", "${").replace("%%{", "%{")
    source = _read(ROOT, "scripts", "healthz-sidecar", "healthz_server.py")
    assert inline.strip() == source.strip()
