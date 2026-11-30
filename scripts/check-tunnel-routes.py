#!/usr/bin/env python3
"""Check cloudflare/tunnel-n8n-routes.yaml against the repo and, optionally, live.

Static (default, used in CI):
  - routes are numbered 1..N, and no catch-all route (path: null) sits above
    a path route of the same hostname (Cloudflare: first match wins);
  - every probe path is handled by its own route, not by a route above it;
  - every service http://<name>:<port> is a docker-compose service that
    listens on <port> inside the container, in scripts/docker-compose.cos.yml
    and in the fallback compose copy inside scripts/startup_cos.sh.

--live (by hand, while the VM runs): GET https://<hostname><probe.path> and
check the status code and a body substring per route.

Exit code 0 = all checks passed, 1 = at least one failed.
Needs PyYAML.
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import yaml

ROOT = Path(__file__).resolve().parent.parent
ROUTES_FILE = ROOT / "cloudflare" / "tunnel-n8n-routes.yaml"
COMPOSE_FILE = ROOT / "scripts" / "docker-compose.cos.yml"
STARTUP_FILE = ROOT / "scripts" / "startup_cos.sh"


def load_routes(path: Path) -> list[dict]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["routes"]


def compose_from_startup(path: Path) -> dict:
    """The compose copy written by startup_cos.sh (heredoc COMPOSEFILE)."""
    text = path.read_text(encoding="utf-8")
    m = re.search(r"<<'COMPOSEFILE'[^\n]*\n(.*?)\n\s*COMPOSEFILE\s*$", text, re.S | re.M)
    if not m:
        raise SystemExit(f"no COMPOSEFILE heredoc in {path}")
    return yaml.safe_load(m.group(1))


def container_ports(service: dict) -> set[int]:
    """Container-side ports from `ports:` ("host:container", "ip:host:container") and `expose:`."""
    ports: set[int] = set()
    for p in service.get("ports", []) or []:
        ports.add(int(str(p).split(":")[-1].split("/")[0]))
    for p in service.get("expose", []) or []:
        ports.add(int(str(p).split("/")[0]))
    return ports


def matches(route: dict, path: str) -> bool:
    """Does `route` catch request `path`? path: null is a catch-all."""
    return route.get("path") is None or re.search(route["path"], path) is not None


def static_errors(routes: list[dict], composes: dict[str, dict]) -> list[str]:
    errors: list[str] = []

    orders = [r["order"] for r in routes]
    if orders != list(range(1, len(routes) + 1)):
        errors.append(f"orders must be 1..{len(routes)} in file order, got {orders}")

    for i, route in enumerate(routes):
        name = f"route {route['order']} ({route['hostname']} {route.get('path') or '*'})"

        # Probe must be answered by this route, not by one above it.
        probe = route["probe"]["path"]
        if not matches(route, probe):
            errors.append(f"{name}: probe {probe} does not match its own path")
        for above in routes[:i]:
            if above["hostname"] == route["hostname"] and matches(above, probe):
                errors.append(
                    f"{name}: probe {probe} is caught by route {above['order']} above it "
                    f"(catch-all or broader path placed too high)"
                )

        # Service must exist in every compose copy, on that container port.
        url = urlparse(route["service"])
        if url.scheme not in ("http", "https") or not url.hostname or not url.port:
            errors.append(f"{name}: service {route['service']} is not http(s)://<service>:<port>")
            continue
        for label, compose in composes.items():
            svc = (compose.get("services") or {}).get(url.hostname)
            if svc is None:
                errors.append(f"{name}: service '{url.hostname}' not in {label}")
            elif url.port not in container_ports(svc):
                errors.append(
                    f"{name}: '{url.hostname}' in {label} has container ports "
                    f"{sorted(container_ports(svc))}, route uses {url.port}"
                )
    return errors


def live_errors(routes: list[dict], timeout: float = 20.0) -> list[str]:
    errors: list[str] = []
    for route in routes:
        probe = route["probe"]
        url = f"https://{route['hostname']}{probe['path']}"
        # Cloudflare answers 403 "error code: 1010" to the default
        # "Python-urllib" User-Agent (browser-signature check).
        req = urllib.request.Request(url, headers={"User-Agent": "tunnel-route-check/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status, body = resp.status, resp.read(4096).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read(4096).decode("utf-8", "replace")
        except (urllib.error.URLError, TimeoutError) as exc:
            errors.append(f"{url}: {exc}")
            continue
        compact = body.replace(" ", "")
        want = probe["body_contains"].replace(" ", "")
        ok = status == probe["status"] and want in compact
        print(f"{'OK ' if ok else 'BAD'} {url} -> {status} {body[:100]!r}")
        if not ok:
            errors.append(f"{url}: expected {probe['status']} with {probe['body_contains']}, got {status}")
    return errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--live", action="store_true", help="also probe the public URLs")
    ap.add_argument("--routes", type=Path, default=ROUTES_FILE)
    args = ap.parse_args()

    routes = load_routes(args.routes)
    composes = {
        str(COMPOSE_FILE.relative_to(ROOT)): yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8")),
        f"{STARTUP_FILE.relative_to(ROOT)} (COMPOSEFILE)": compose_from_startup(STARTUP_FILE),
    }
    errors = static_errors(routes, composes)
    if args.live:
        errors += live_errors(routes)

    for e in errors:
        print(f"ERROR: {e}")
    print(f"{len(routes)} routes, {len(errors)} errors")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
