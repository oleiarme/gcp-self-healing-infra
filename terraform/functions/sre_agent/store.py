"""Хранилище Firestore: дедуп, корреляция, бюджет.

Функции:
  - is_duplicate(incident_id) — проверка TTL 1 час
  - mark_seen(incident_id, ttl_seconds) — запись документа
  - today_cost_usd() — агрегация cost за текущий день UTC
  - persist_diagnosis(diagnosis, correlation_id) — запись в коллекцию diagnoses
  - persist_diagnosis_skipped(incident, reason) — запись подавленного инцидента
  - find_or_create_incident_window(incident) — корреляция same-kind/cross-kind

Requirements: 4.1, 4.2, 9.1, 9.5, 10.1, 10.4
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from collections.abc import Callable
from typing import TYPE_CHECKING

from google.cloud import firestore
from google.cloud.firestore import FieldFilter

try:
    from .settings import settings
except ImportError:
    from settings import settings  # type: ignore[no-redef]

if TYPE_CHECKING:
    try:
        from .models import Diagnosis, Incident
    except ImportError:
        from models import Diagnosis, Incident  # type: ignore[no-redef]

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Time helper (mockable for tests)
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    """Return current UTC time. Extracted for testability."""
    return datetime.now(tz=timezone.utc)


# ---------------------------------------------------------------------------
# Firestore client singleton (lazy init)
# ---------------------------------------------------------------------------

_db: firestore.Client | None = None


def _get_db() -> firestore.Client:
    """Return a cached Firestore client instance."""
    global _db
    if _db is None:
        _db = firestore.Client(project=settings.project_id)
    return _db


# ---------------------------------------------------------------------------
# Deduplication (Req 4.1)
# ---------------------------------------------------------------------------


def is_duplicate(incident_id: str) -> bool:
    """Check if incident was already processed within TTL window.

    Returns True if Firestore document `incidents/{id}` exists and TTL
    has not expired. On Firestore error, returns False (graceful degradation
    per Req 10.1 — allow processing to continue).
    """
    try:
        db = _get_db()
        doc_ref = db.collection("incidents").document(incident_id)
        doc = doc_ref.get()

        if not doc.exists:
            return False

        data = doc.to_dict()
        ttl_expires_at = data.get("ttl_expires_at")
        if ttl_expires_at is None:
            return True

        now = _utcnow()
        if now > ttl_expires_at:
            return False

        return True

    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=dedup error=%s",
            str(exc),
            exc_info=True,
        )
        return False


def mark_seen(
    incident_id: str, ttl_seconds: int = 3600, status: str = "in_progress"
) -> bool:
    """Atomically claim dedup document in Firestore `incidents/{id}`.

    Runs inside a Firestore transaction so concurrent deliveries of the same
    incident_id cannot both pass deduplication. Returns True if this caller
    claimed the incident (doc missing or TTL expired), False if another caller
    already holds an active claim. On Firestore error, logs warning and
    returns True (graceful degradation per Req 10.1).
    """
    try:
        db = _get_db()
        now = _utcnow()
        doc_ref = db.collection("incidents").document(incident_id)
        transaction = db.transaction()

        @firestore.transactional
        def _claim_in_transaction(txn) -> bool:
            snap = doc_ref.get(transaction=txn)
            if getattr(snap, "exists", False):
                data = snap.to_dict()
                if isinstance(data, dict):
                    ttl_expires_at = data.get("ttl_expires_at")
                    if ttl_expires_at is None or now <= ttl_expires_at:
                        return False
            txn.set(
                doc_ref,
                {
                    "seen_at": now,
                    "status": status,
                    "ttl_expires_at": now + timedelta(seconds=ttl_seconds),
                },
            )
            return True

        return bool(_claim_in_transaction(transaction))
    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=mark_seen error=%s",
            str(exc),
            exc_info=True,
        )
        return True


def mark_sent(incident_id: str, ttl_seconds: int = 3600) -> None:
    """Finalize an active dedup lease after the incident is handled.

    Extends `ttl_expires_at` to the full dedup TTL and marks `status="sent"`
    so Pub/Sub retries after a successful send (or intentional suppression /
    correlation) are deduplicated while crashed in-progress invocations only
    block for the short lease window. On Firestore error, logs warning and
    continues (must not fail delivery).
    """
    try:
        now = _utcnow()
        _get_db().collection("incidents").document(incident_id).set(
            {
                "status": "sent",
                "sent_at": now,
                "ttl_expires_at": now + timedelta(seconds=ttl_seconds),
            },
            merge=True,
        )
    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=mark_sent error=%s",
            str(exc),
            exc_info=True,
        )


def unmark_seen(incident_id: str) -> None:
    """Delete the dedup document so a Pub/Sub redelivery is processed again.

    Called when the diagnosis could not be delivered. On Firestore error,
    logs warning and continues: the TTL then expires the mark.
    """
    try:
        _get_db().collection("incidents").document(incident_id).delete()
    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=unmark_seen error=%s",
            str(exc),
            exc_info=True,
        )


# ---------------------------------------------------------------------------
# Budget tracking (Req 4.2)
# ---------------------------------------------------------------------------


def today_cost_usd() -> float:
    """Aggregate cost_usd from diagnoses collection for current UTC day.

    On Firestore error, returns budget value (conservative path per Req 10.4)
    to trigger rule-based fallback and prevent uncontrolled LLM spending.
    """
    try:
        db = _get_db()
        now = _utcnow()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)

        query = (
            db.collection("diagnoses")
            .where(filter=FieldFilter("created_at", ">=", day_start))
            .where(filter=FieldFilter("created_at", "<", day_end))
        )

        total = 0.0
        for doc in query.stream():
            data = doc.to_dict()
            total += data.get("cost_usd", 0.0)

        return total

    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=budget_check error=%s",
            str(exc),
            exc_info=True,
        )
        # Conservative: return budget to force rule-based fallback
        return settings.llm_budget_usd_per_day


def today_llm_diagnoses() -> int:
    """Count today's (UTC) diagnoses made by an LLM, not by the rule engine.

    On Firestore error, returns the daily limit (conservative, like
    today_cost_usd) so the agent falls back to the free rule-based path.
    """
    try:
        db = _get_db()
        now = _utcnow()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)

        query = (
            db.collection("diagnoses")
            .where(filter=FieldFilter("created_at", ">=", day_start))
            .where(filter=FieldFilter("created_at", "<", day_end))
        )
        def _counts_as_llm(data: dict) -> bool:
            if not str(data.get("model", "")).startswith("rule-based"):
                return True
            # Failed-parse LLM calls fall back to rule-based-v1 but still record
            # their billed tokens/cost so daily caps cannot be bypassed.
            return (
                (data.get("cost_usd", 0.0) or 0.0) > 0
                or (data.get("tokens_in", 0) or 0) > 0
                or (data.get("tokens_out", 0) or 0) > 0
            )

        return sum(1 for doc in query.stream() if _counts_as_llm(doc.to_dict()))

    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=llm_count_check error=%s",
            str(exc),
            exc_info=True,
        )
        return settings.llm_max_diagnoses_per_day


# ---------------------------------------------------------------------------
# Persistence (Req 4.1, 10.1)
# ---------------------------------------------------------------------------


def persist_diagnosis(
    diagnosis: "Diagnosis", correlation_id: str, incident_id: str | None = None
) -> None:
    """Write diagnosis to `diagnoses` collection with 30-day TTL.

    On Firestore error, logs warning and continues (Req 10.1).
    """
    try:
        db = _get_db()
        ttl_expires_at = diagnosis.created_at + timedelta(days=30)

        doc_data = {
            "hypothesis": diagnosis.hypothesis,
            "evidence_refs": diagnosis.evidence_refs,
            "confidence": diagnosis.confidence,
            "suggested_fix": diagnosis.suggested_fix,
            "suggested_command": diagnosis.suggested_command,
            "model": diagnosis.model,
            "tokens_in": diagnosis.tokens_in,
            "tokens_out": diagnosis.tokens_out,
            "cost_usd": diagnosis.cost_usd,
            "created_at": diagnosis.created_at,
            "correlation_id": correlation_id,
            "ttl_expires_at": ttl_expires_at,
        }
        if incident_id:
            doc_data["incident_id"] = incident_id

        db.collection("diagnoses").add(doc_data)

    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=persist_diagnosis error=%s",
            str(exc),
            exc_info=True,
        )


def find_diagnosis(incident_id: str) -> "Diagnosis | None":
    """Return the diagnosis already made for this incident, if any.

    A Pub/Sub redelivery (Telegram delivery failed) reuses it instead of
    running gather + LLM again. On Firestore error returns None: the
    caller then diagnoses afresh, still capped by the daily LLM limit.
    """
    try:
        try:
            from .models import Diagnosis
        except ImportError:
            from models import Diagnosis  # type: ignore[no-redef]

        query = (
            _get_db()
            .collection("diagnoses")
            .where(filter=FieldFilter("incident_id", "==", incident_id))
            .limit(1)
        )
        for doc in query.stream():
            data = doc.to_dict()
            return Diagnosis(
                **{k: v for k, v in data.items() if k in Diagnosis.model_fields}
            )
        return None
    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=find_diagnosis error=%s",
            str(exc),
            exc_info=True,
        )
        return None


# ---------------------------------------------------------------------------
# Priority matrix (Req 9.5)
# ---------------------------------------------------------------------------

# Total ordering: pg_fatal > mem > cpu > external_unreachable > n8n_error
_KIND_PRIORITY: dict[str, int] = {
    "pg_fatal": 5,
    "mem": 4,
    "cpu": 3,
    "external_unreachable": 2,
    "n8n_error": 1,
}


_SEVERITY_RANK: dict[str, int] = {
    "warning": 1,
    "critical": 2,
}


def _kind_priority(kind: str) -> int:
    """Return numeric priority for incident kind. Unknown kinds get 0."""
    return _KIND_PRIORITY.get(kind, 0)


# ---------------------------------------------------------------------------
# Resource key resolution
# ---------------------------------------------------------------------------


def _resource_key(incident: "Incident") -> str:
    """Extract resource key from incident: resource.vm or resource.public_host."""
    return incident.resource.get("vm") or incident.resource.get("public_host", "unknown")


# ---------------------------------------------------------------------------
# Correlation (Req 9.1, 9.5)
# ---------------------------------------------------------------------------


def find_or_create_incident_window(
    incident: "Incident",
    on_escalation: Callable[[str], None] | None = None,
) -> tuple[str, bool]:
    """Find or create an incident correlation window.

    Queries Firestore collection `incident_windows` for an open window
    matching the incident's resource key. If found and within correlation
    window (same-kind 90s or cross-kind 180s), atomically updates the
    window document via Firestore Transaction. Otherwise creates a new window.

    Correlation rules (Req 9.1):
    - Same-kind: last_signal_at + 90s > incident.started_at
    - Cross-kind: last_signal_at + 180s > incident.started_at
    - Window max open time: 30 minutes from opened_at

    Priority matrix (Req 9.5):
    - pg_fatal > mem > cpu > external_unreachable > n8n_error
    - When higher-priority signal arrives, severity is upgraded to incident's severity

    Args:
        incident: The normalized Incident to correlate.
        on_escalation: Optional callback invoked with the window_id when the
            incoming signal outranks every signal already in the window
            (severity escalation). Exceptions from it are logged, not raised.

    Returns:
        Tuple (window_id, correlated) where correlated=False means new window
        created (first signal), correlated=True means joined existing window.

    On Firestore error, returns a fallback UUID window_id with correlated=False
    (graceful degradation per Req 10.1).
    """
    try:
        db = _get_db()
        now = _utcnow()
        resource = _resource_key(incident)

        # Query open windows for this resource
        # Window is "open" if opened_at is within last 30 minutes
        window_cutoff = now - timedelta(seconds=settings.window_max_open_seconds)

        query = (
            db.collection("incident_windows")
            .where(filter=FieldFilter("resource_key", "==", resource))
            .where(filter=FieldFilter("opened_at", ">=", window_cutoff))
            .where(filter=FieldFilter("opened_at", "<=", now))
        )

        # Materialize windows so we can check ownership across ALL open windows
        # before matching by time gap (prevents a redelivered owner of a newer
        # window from being swallowed into an older window).
        open_windows: list[tuple[str, dict]] = [
            (doc.id, doc.to_dict()) for doc in query.stream()
        ]

        for doc_id, window_data in open_windows:
            # Redelivery of the incident that opened this window (its first
            # attempt failed to notify): it owns the window, not a co-signal.
            incident_ids = window_data.get("incident_ids") or []
            if incident_ids and incident_ids[0] == incident.id:
                return (doc_id, False)

        # Find a matching window within correlation time bounds
        matched_window = None
        for doc_id, window_data in open_windows:
            window_opened_at = window_data["opened_at"]
            window_last_signal = window_data["last_signal_at"]
            window_primary_kind = window_data["primary_kind"]

            # Check if window is still within max open time (30 min)
            if (now - window_opened_at).total_seconds() > settings.window_max_open_seconds:
                continue

            # Determine correlation window based on kind match
            if incident.kind == window_primary_kind:
                # Same-kind: |incident.started_at - last_signal_at| <= 90s
                max_gap = settings.correlation_window_sec
            else:
                # Cross-kind: |incident.started_at - last_signal_at| <= 180s
                max_gap = settings.cross_kind_correlation_window_sec

            # Bound both directions so stale / out-of-order alerts (or _EPOCH
            # fallbacks) cannot match arbitrarily old windows.
            gap_seconds = (incident.started_at - window_last_signal).total_seconds()
            if abs(gap_seconds) <= max_gap:
                matched_window = (doc_id, window_data)
                break

        if matched_window is None:
            # No matching window — create a new one
            new_window_data = {
                "primary_kind": incident.kind,
                "resource_key": resource,
                "opened_at": now,
                "last_signal_at": incident.started_at,
                "co_signals": [],
                "incident_ids": [incident.id],
                "severity": incident.severity,
                # Firestore TTL (firestore.tf) deletes the window afterwards;
                # same 30 days as the diagnoses it is linked to.
                "ttl_expires_at": now + timedelta(days=30),
            }
            _, doc_ref = db.collection("incident_windows").add(new_window_data)
            log.info(
                "event=correlation_new_window window_id=%s kind=%s resource=%s",
                doc_ref.id,
                incident.kind,
                resource,
            )
            return (doc_ref.id, False)

        # Correlate into existing window via Firestore Transaction
        window_id, window_data = matched_window
        doc_ref = db.collection("incident_windows").document(window_id)
        incoming_priority = _kind_priority(incident.kind)

        # Atomic read-modify-write via Firestore Transaction (Req 9.1):
        # reading doc_ref inside the transaction registers it for optimistic
        # concurrency control so concurrent co-signals cannot race on
        # max_priority / escalation or overwrite severity backwards.
        transaction = db.transaction()

        @firestore.transactional
        def _update_in_transaction(txn):
            snap = doc_ref.get(transaction=txn)
            snap_data = snap.to_dict() if getattr(snap, "exists", False) else None
            current = snap_data if isinstance(snap_data, dict) else window_data

            existing_priority = _kind_priority(current["primary_kind"])
            window_max_priority = max(
                existing_priority, int(current.get("max_priority", 0) or 0)
            )
            did_escalate = incoming_priority > window_max_priority

            current_last = current.get("last_signal_at")
            new_last = (
                max(current_last, incident.started_at)
                if isinstance(current_last, datetime)
                else incident.started_at
            )

            update_data: dict = {
                "last_signal_at": new_last,
                "co_signals": firestore.ArrayUnion([incident.kind]),
                "incident_ids": firestore.ArrayUnion([incident.id]),
            }

            # Severity is monotonic: never downgrade critical -> warning.
            current_sev_rank = _SEVERITY_RANK.get(str(current.get("severity", "")), 0)
            incoming_sev_rank = _SEVERITY_RANK.get(incident.severity, 0)
            if did_escalate:
                update_data["max_priority"] = incoming_priority
                if incoming_sev_rank >= current_sev_rank:
                    update_data["severity"] = incident.severity
            elif incoming_sev_rank > current_sev_rank:
                update_data["severity"] = incident.severity

            txn.update(doc_ref, update_data)
            # Notify on a kind-priority escalation AND on a pure severity rise
            # (e.g. a critical cpu joining a warning cpu window): otherwise the
            # critical signal is correlated away with no diagnosis and no page.
            return did_escalate or incoming_sev_rank > current_sev_rank

        escalated = bool(_update_in_transaction(transaction))

        log.info(
            "event=correlated window_id=%s kind=%s resource=%s escalated=%s",
            window_id,
            incident.kind,
            resource,
            escalated,
        )

        if escalated and on_escalation is not None:
            try:
                on_escalation(window_id)
            except Exception as exc:  # notification must not break correlation
                log.warning(
                    "event=escalation_notify_failed window_id=%s error=%s",
                    window_id,
                    str(exc),
                )

        return (window_id, True)

    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=correlation error=%s",
            str(exc),
            exc_info=True,
        )
        # Graceful degradation: return a fallback window ID
        fallback_id = f"fallback-{uuid.uuid4().hex[:12]}"
        return (fallback_id, False)


def persist_diagnosis_skipped(incident: "Incident", reason: str) -> None:
    """Write suppressed incident record to `diagnoses_skipped` collection.

    On Firestore error, logs warning and continues (Req 10.1).
    """
    try:
        db = _get_db()
        now = _utcnow()

        doc_data = {
            "incident_id": incident.id,
            "kind": incident.kind,
            "severity": incident.severity,
            "reason": reason,
            "started_at": incident.started_at,
            "resource": incident.resource,
            "skipped_at": now,
            "ttl_expires_at": now + timedelta(days=30),
        }

        db.collection("diagnoses_skipped").add(doc_data)

    except Exception as exc:
        log.warning(
            "event=firestore_unavailable operation=persist_skipped error=%s",
            str(exc),
            exc_info=True,
        )
