"""Alerts on log-based counters must fire on a single data point.

Why: log-based metrics are sparse. One OOM kill or one Postgres FATAL
writes one point and then nothing. sre_vm_memory_high, sre_postgres_fatal
and sre_n8n_error_spike used duration = "60s", which asks for the
condition to hold for a whole minute; a lone event can drop out before
that, so the CRITICAL OOM alert could stay silent. Every other
log-based alert in this repo already uses "0s".
"""

import os
import re

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
TF = os.path.join(ROOT, "terraform")


def _threshold_blocks():
    for name in ("sre_agent.tf", "monitoring.tf"):
        with open(os.path.join(TF, name), encoding="utf-8") as f:
            text = f.read()
        for block in re.split(r"\bcondition_threshold\s*\{", text)[1:]:
            yield name, block[: block.find("aggregations")]


def test_log_based_threshold_alerts_use_zero_duration():
    wrong = []
    for name, block in _threshold_blocks():
        if "logging.googleapis.com/user/" not in block:
            continue
        duration = re.search(r'duration\s*=\s*"(\d+)s"', block).group(1)
        # Long windows (e.g. 24h log-ingestion absence) are deliberate.
        if duration != "0" and int(duration) < 3600:
            wrong.append((name, re.search(r"user/([\w/${}.]+)", block).group(1), duration))
    assert not wrong, f"log-based alerts need duration 0s: {wrong}"
