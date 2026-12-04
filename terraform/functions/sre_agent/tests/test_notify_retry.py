"""A diagnosis that never reached Telegram must not be lost.

Why: main.py marked the incident as seen before notify_telegram and
returned "ok" even when every send failed, so the Pub/Sub retry policy
(RETRY_POLICY_RETRY, 24 h retention) never fired and the alert vanished.
The common permanent failure is HTTP 400 from a MarkdownV2 parse error,
which no retry fixes, so the full message falls back to plain text first.
A retry must also not be swallowed by the correlation window its own
first attempt opened.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx

from sre_agent.models import Diagnosis, Incident

TG_URL = "https://api.telegram.org/botT/sendMessage"


def _incident(incident_id="inc-retry-001"):
    return Incident(
        id=incident_id,
        kind="cpu",
        severity="warning",
        started_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        resource={"vm": "n8n-1szm"},
        raw_payload={},
        source="cloud-monitoring",
    )


def _diagnosis():
    return Diagnosis(
        hypothesis="pg_dump took 3.5s (see `docker logs`) [x]",
        evidence_refs=[],
        confidence="low",
        suggested_fix="Restart postgres_1 container.",
        suggested_command="sudo docker restart n8n-postgres-1",
        model="rule-based-v1",
        tokens_in=0,
        tokens_out=0,
        cost_usd=0.0,
        created_at=datetime(2026, 12, 1, 10, 1, tzinfo=timezone.utc),
    )


def _tg_settings():
    s = MagicMock()
    s.tg_bot_token = "T"
    s.tg_chat_id = "C"
    return s


# --- notify.py: plain-text fallback ---


@patch("sre_agent.notify.time.sleep")
def test_markdown_rejected_then_plain_text_delivered(_sleep):
    from sre_agent.notify import notify_telegram

    def reply(request):
        body = request.content.decode()
        if "MarkdownV2" in body:
            return httpx.Response(400, json={"ok": False, "description": "can't parse entities"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    with patch("sre_agent.notify.settings", _tg_settings()), respx.mock() as router:
        route = router.post(TG_URL).mock(side_effect=reply)
        result = notify_telegram(_incident(), _diagnosis(), "win-1")

    assert result == {"ok": True, "result": {"message_id": 1}}
    import json

    last = json.loads(route.calls.last.request.content)
    assert "parse_mode" not in last
    # Plain text carries the diagnosis unescaped.
    assert "pg_dump took 3.5s (see `docker logs`) [x]" in last["text"]
    assert "sudo docker restart n8n-postgres-1" in last["text"]


@patch("sre_agent.notify.time.sleep")
def test_returns_none_when_telegram_down(_sleep):
    from sre_agent.notify import notify_telegram

    with patch("sre_agent.notify.settings", _tg_settings()), respx.mock() as router:
        router.post(TG_URL).mock(return_value=httpx.Response(502))
        assert notify_telegram(_incident(), _diagnosis(), "win-1") is None


# --- main.py: failed delivery triggers a Pub/Sub retry ---


def _run_main_with_notify(notify_result, stored=None):
    incident = _incident()
    with patch("sre_agent.main.settings") as s, \
         patch("sre_agent.main.parse_alert", return_value=incident), \
         patch("sre_agent.main.is_duplicate", return_value=False), \
         patch("sre_agent.main.mark_seen"), \
         patch("sre_agent.main.unmark_seen") as unmark, \
         patch("sre_agent.main.is_live_migration_in_window", return_value=False), \
         patch("sre_agent.main.instance_age_seconds_cached", return_value=5000), \
         patch("sre_agent.main.find_or_create_incident_window", return_value=("win-1", False)), \
         patch("sre_agent.main.find_diagnosis", return_value=stored), \
         patch("sre_agent.main._process_with_timeout", return_value=_diagnosis()) as process, \
         patch("sre_agent.main.notify_telegram", return_value=notify_result) as notify, \
         patch("sre_agent.main.persist_diagnosis") as persist:
        s.enabled = True
        from sre_agent.main import sre_agent

        cloud_event = MagicMock()
        cloud_event.data = {"message": {"data": ""}}
        try:
            outcome = sre_agent(cloud_event)
        except Exception as exc:  # noqa: BLE001
            outcome = exc
    _run_main_with_notify.last = {"process": process, "notify": notify}
    return outcome, unmark, persist, incident


def test_failed_delivery_raises_and_releases_dedup():
    outcome, unmark, persist, incident = _run_main_with_notify(None)

    assert isinstance(outcome, Exception)  # non-"ok" → Pub/Sub redelivers
    unmark.assert_called_once_with(incident.id)
    # Persisted before sending: today's LLM count and cost see this
    # diagnosis, and the retry can reuse it instead of paying again.
    persist.assert_called_once_with(_diagnosis(), "win-1", incident_id=incident.id)


def test_retry_reuses_stored_diagnosis_without_new_llm_call():
    stored = _diagnosis().model_copy(update={"model": "gemini-1.5-flash-002"})

    outcome, _, persist, _ = _run_main_with_notify({"ok": True}, stored=stored)

    assert outcome == "ok"
    calls = _run_main_with_notify.last
    calls["process"].assert_not_called()
    assert calls["notify"].call_args.args[1] == stored
    persist.assert_not_called()


def test_successful_delivery_still_ok():
    outcome, unmark, persist, _ = _run_main_with_notify({"ok": True})

    assert outcome == "ok"
    unmark.assert_not_called()
    persist.assert_called_once()


# --- store.py: retry is not swallowed by its own window; unmark deletes ---


@patch("sre_agent.store._utcnow")
@patch("sre_agent.store._get_db")
def test_retry_owns_the_window_it_opened(mock_get_db, mock_utcnow):
    from sre_agent.store import find_or_create_incident_window

    incident = _incident()
    mock_utcnow.return_value = incident.started_at
    db = MagicMock()
    mock_get_db.return_value = db

    window = MagicMock()
    window.id = "win-1"
    window.to_dict.return_value = {
        "primary_kind": "cpu",
        "resource_key": "n8n-1szm",
        "opened_at": incident.started_at,
        "last_signal_at": incident.started_at,
        "co_signals": [],
        "incident_ids": [incident.id],
        "severity": "warning",
    }
    query = MagicMock()
    query.stream.return_value = iter([window])
    db.collection.return_value.where.return_value.where.return_value.where.return_value = query

    assert find_or_create_incident_window(incident) == ("win-1", False)
    db.transaction.assert_not_called()


@patch("sre_agent.store._get_db")
def test_unmark_seen_deletes_dedup_doc(mock_get_db):
    from sre_agent.store import unmark_seen

    db = MagicMock()
    mock_get_db.return_value = db

    unmark_seen("inc-retry-001")

    db.collection.assert_called_with("incidents")
    db.collection.return_value.document.assert_called_with("inc-retry-001")
    db.collection.return_value.document.return_value.delete.assert_called_once()


# --- Telegram length limit ---


@patch("sre_agent.notify.time.sleep")
def test_long_diagnosis_truncated_to_telegram_limit(_sleep):
    """Text over 4096 chars gets HTTP 400 every time; retrying never helps."""
    import json

    from sre_agent.notify import notify_telegram

    long_diag = _diagnosis().model_copy(update={"hypothesis": "x" * 10_000})

    def reply(request):
        if len(json.loads(request.content)["text"]) > 4096:
            return httpx.Response(400, json={"ok": False, "description": "message is too long"})
        return httpx.Response(200, json={"ok": True})

    with patch("sre_agent.notify.settings", _tg_settings()), respx.mock() as router:
        router.post(TG_URL).mock(side_effect=reply)
        assert notify_telegram(_incident(), long_diag, "win-1") == {"ok": True}


# --- store.py: diagnosis keyed by incident for reuse ---


@patch("sre_agent.store._get_db")
def test_persist_diagnosis_records_incident_id(mock_get_db):
    from sre_agent.store import persist_diagnosis

    db = MagicMock()
    mock_get_db.return_value = db
    persist_diagnosis(_diagnosis(), "win-1", incident_id="inc-retry-001")

    assert db.collection.return_value.add.call_args.args[0]["incident_id"] == "inc-retry-001"


@patch("sre_agent.store._get_db")
def test_find_diagnosis_round_trip(mock_get_db):
    from sre_agent.store import find_diagnosis

    db = MagicMock()
    mock_get_db.return_value = db
    doc = MagicMock()
    doc.to_dict.return_value = {
        **_diagnosis().model_dump(),
        "incident_id": "inc-retry-001",
        "correlation_id": "win-1",
        "ttl_expires_at": datetime(2027, 1, 1, tzinfo=timezone.utc),
    }
    db.collection.return_value.where.return_value.limit.return_value.stream.return_value = iter([doc])

    assert find_diagnosis("inc-retry-001") == _diagnosis()


@patch("sre_agent.store._get_db", side_effect=RuntimeError("firestore down"))
def test_find_diagnosis_none_on_error(_db):
    from sre_agent.store import find_diagnosis

    assert find_diagnosis("inc-retry-001") is None
