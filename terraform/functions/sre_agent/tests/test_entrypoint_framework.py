"""Entry point through the real functions-framework, not a direct call.

Other tests call sre_agent(mock_event) directly, so they cannot see how the
Cloud Functions runtime invokes the function. Without the
@functions_framework.cloud_event decorator the runtime falls back to the
legacy signature sre_agent(data, context): every Pub/Sub delivery failed
with TypeError and HTTP 500, and Pub/Sub retried it forever (2026-11-26..29).

The runtime may pass signature type "event" (what production used); the
decorator must win over it. The payload is not valid JSON, so the function
stops at "bad_payload" and makes no GCP calls.
"""

import base64
import os

import pytest
from functions_framework import create_app

MAIN_PY = os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py")

CE_HEADERS = {
    "ce-id": "test-1",
    "ce-source": "//pubsub.googleapis.com/projects/p/topics/sre-incidents",
    "ce-specversion": "1.0",
    "ce-type": "google.cloud.pubsub.topic.v1.messagePublished",
}


@pytest.mark.parametrize("signature_type", ["event", "cloudevent"])
def test_pubsub_cloudevent_is_accepted(signature_type):
    app = create_app("sre_agent", MAIN_PY, signature_type)
    body = {"message": {"data": base64.b64encode(b"not json").decode()}}

    resp = app.test_client().post("/", json=body, headers=CE_HEADERS)

    assert resp.status_code == 200, resp.get_data(as_text=True)


def test_real_closed_alert_through_framework():
    """A real "closed" notification must be answered 200 (closed_skipped),
    not 500 — a 500 makes Pub/Sub redeliver it for 24 h."""
    import json

    from tests.fixtures_cloud_monitoring import real_alert

    app = create_app("sre_agent", MAIN_PY, "event")
    data = base64.b64encode(json.dumps(real_alert("closed")).encode()).decode()

    resp = app.test_client().post("/", json={"message": {"data": data}}, headers=CE_HEADERS)

    assert resp.status_code == 200, resp.get_data(as_text=True)
