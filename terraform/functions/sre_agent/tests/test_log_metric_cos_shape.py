"""Log-based alert metrics must match container logs as COS actually writes them.

Why: on Container-Optimized OS the built-in logging agent writes container logs
with the Docker name in jsonPayload."cos.googleapis.com/container_name"
("n8n-postgres-1", "n8n-n8n-1") and the log line in jsonPayload.message.
Previously google_logging_metric.postgres_fatal and n8n_error in sre_agent.tf
only matched jsonPayload.container.name and jsonPayload.log / textPayload, so
both metrics stayed at zero forever and alerts sre_postgres_fatal and
sre_n8n_error_spike never fired on COS.
"""

import os
import re

import pytest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
SRE_AGENT_TF = os.path.join(ROOT, "terraform", "sre_agent.tf")


def _metric_filter(resource_name: str) -> str:
    with open(SRE_AGENT_TF, encoding="utf-8") as f:
        tf = f.read()
    pattern = (
        rf'resource\s+"google_logging_metric"\s+"{re.escape(resource_name)}"\s*\{{'
        rf'.*?filter\s*=\s*<<-EOT\n(.*?)\n\s*EOT'
    )
    match = re.search(pattern, tf, re.DOTALL)
    assert match is not None, f"google_logging_metric.{resource_name} filter not found"
    return match.group(1)


@pytest.mark.parametrize(
    ("metric_name", "docker_name"),
    [
        ("postgres_fatal", "n8n-postgres-1"),
        ("n8n_error", "n8n-n8n-1"),
    ],
)
def test_metric_filter_matches_cos_container_shape(metric_name: str, docker_name: str):
    flt = _metric_filter(metric_name)
    assert f'jsonPayload."cos.googleapis.com/container_name"="{docker_name}"' in flt
    assert re.search(r'jsonPayload\.message\s*=~\s*"', flt), (
        f"{metric_name} filter must match jsonPayload.message for COS logs"
    )
