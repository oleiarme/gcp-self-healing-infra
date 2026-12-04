"""get_logs must find container logs as COS actually writes them.

Why: on Container-Optimized OS the built-in agent writes container logs
to logName cos_containers with the Docker name in
jsonPayload."cos.googleapis.com/container_name" (compose names them
n8n-<service>-1) and the line in jsonPayload.message. get_logs only
matched labels."container_name" / jsonPayload.container.name, which no
entry carries: in production (checked 2026-12-04 with gcloud logging
read) n8n, postgres and cloudflared logs always came back empty, so the
rules and the LLM diagnosed without a single log line.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

SINCE = datetime(2026, 12, 4, 14, 0, tzinfo=timezone.utc)


def _cos_entry(container, message):
    """Shape of a real cos_containers entry (payload is the jsonPayload dict)."""
    entry = MagicMock()
    entry.timestamp = datetime(2026, 12, 4, 14, 18, 25, tzinfo=timezone.utc)
    entry.payload = {
        "cos.googleapis.com/container_id": "9d89aae47bcc",
        "cos.googleapis.com/container_name": container,
        "cos.googleapis.com/stream": "stderr",
        "message": message + "\n",
        "time": "2026-12-04T14:18:25.464526959Z",
    }
    return entry


@pytest.mark.parametrize("service", ["n8n", "postgres", "cloudflared"])
@patch("sre_agent.context._logging")
def test_filter_matches_cos_docker_container_name(mock_logging, service):
    from sre_agent.context import get_logs

    mock_logging.list_entries.return_value = iter([])
    get_logs("p", service, SINCE, 5, 100)

    filter_str = mock_logging.list_entries.call_args.kwargs["filter_"]
    assert (
        f'jsonPayload."cos.googleapis.com/container_name"="n8n-{service}-1"'
        in filter_str
    )


@patch("sre_agent.context._logging")
def test_text_is_the_log_message_not_the_payload_dict(mock_logging):
    from sre_agent.context import get_logs

    mock_logging.list_entries.return_value = iter(
        [_cos_entry("n8n-postgres-1", "FATAL:  the database system is shutting down")]
    )

    lines, partial = get_logs("p", "postgres", SINCE, 5, 100)

    assert partial is False
    assert lines[0].text == "FATAL:  the database system is shutting down"
