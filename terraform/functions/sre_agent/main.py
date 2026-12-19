"""Entry-point Cloud Function: sre_agent(cloud_event).

Оркестрирует полный цикл обработки инцидента:
  Layer 1: Idempotency dedup
  Layer 2: Suppression (Live Migration / bootstrap grace)
  Layer 3: Correlation (same-kind / cross-kind)
  Layer 4: gather + redact + token truncation + LLM (или fallback)
  Layer 5: notify + persist

Requirements: 1.7, 4.1–4.4, 7.2, 7.3, 9.2–9.7, 10.1–10.3
"""

from __future__ import annotations

import os
import sys

# Cloud Functions Gen2 runs main.py as a top-level script.
# Ensure the source directory is on sys.path so that both
# `from sre_agent.X import Y` (tests) and `from X import Y` (runtime) work.
_current_dir = os.path.dirname(os.path.abspath(__file__))
if _current_dir not in sys.path:
    sys.path.insert(0, _current_dir)
    __package__ = "sre_agent"



import base64
import json
import logging
import threading
from typing import Any

import functions_framework

try:
    from .alerts import parse_alert
    from .context import gather_context, truncate_context
    from .llm import analyze_with_llm
    from .logsetup import setup_logging
    from .notify import (
        notify_telegram,
        notify_telegram_brief,
        notify_telegram_correlation_update,
    )
    from .redact import redact_signals
    from .rules import rule_based_diagnose
    from .settings import settings
    from .store import (
        find_diagnosis,
        find_or_create_incident_window,
        is_duplicate,
        mark_seen,
        mark_sent,
        persist_diagnosis,
        persist_diagnosis_skipped,
        today_cost_usd,
        today_llm_diagnoses,
        unmark_seen,
    )
    from .suppression import GcpVmFacts, decide
except ImportError:
    # Cloud Functions Gen2 runs main.py as top-level script (no package context)
    from alerts import parse_alert  # type: ignore[no-redef]
    from context import gather_context, truncate_context  # type: ignore[no-redef]
    from llm import analyze_with_llm  # type: ignore[no-redef]
    from logsetup import setup_logging  # type: ignore[no-redef]
    from notify import (  # type: ignore[no-redef]
        notify_telegram,
        notify_telegram_brief,
        notify_telegram_correlation_update,
    )
    from redact import redact_signals  # type: ignore[no-redef]
    from rules import rule_based_diagnose  # type: ignore[no-redef]
    from settings import settings  # type: ignore[no-redef]
    from store import (  # type: ignore[no-redef]
        find_diagnosis,
        find_or_create_incident_window,
        is_duplicate,
        mark_seen,
        mark_sent,
        persist_diagnosis,
        persist_diagnosis_skipped,
        today_cost_usd,
        today_llm_diagnoses,
        unmark_seen,
    )
    from suppression import GcpVmFacts, decide  # type: ignore[no-redef]

setup_logging()
logger = logging.getLogger(__name__)

# Facts about VMs for suppression; tests replace it with a fake.
vm_facts = GcpVmFacts()


def _extract_payload(cloud_event: Any) -> Any:
    """Extract alert payload from CloudEvent.

    Cloud Functions Gen2 with Pub/Sub trigger delivers data in two formats:
    1. Direct dict (e.g. in tests or direct invocation) — use as-is.
    2. Pub/Sub message envelope with base64-encoded data in
       cloud_event.data["message"]["data"] — decode and parse JSON.

    Args:
        cloud_event: CloudEvent from Pub/Sub trigger.

    Returns:
        Parsed alert payload dict, or the raw data if decoding fails.
    """
    data = cloud_event.data

    # If data is a dict with a "message" key containing base64 "data",
    # this is the Pub/Sub CloudEvent envelope format.
    if isinstance(data, dict) and "message" in data:
        message = data["message"]
        if isinstance(message, dict) and "data" in message:
            try:
                decoded = base64.b64decode(message["data"])
                return json.loads(decoded)
            except (ValueError, json.JSONDecodeError):
                return None

    # Direct dict payload (tests, direct invocation)
    return data


def _incident_state(incident) -> str:
    """Return the lower-cased Cloud Monitoring incident state ("open"/"closed"/"")."""
    raw = incident.raw_payload if isinstance(incident.raw_payload, dict) else {}
    data = raw.get("incident")
    if not isinstance(data, dict):
        return ""
    state = data.get("state")
    return state.lower() if isinstance(state, str) else ""


# Without this decorator the runtime calls the legacy form
# sre_agent(data, context) and every Pub/Sub delivery fails with
# TypeError (HTTP 500, endless retries).
@functions_framework.cloud_event
def sre_agent(cloud_event: Any) -> str:
    """Entry-point for Cloud Function Gen2 triggered by Pub/Sub.

    Orchestrates the full incident processing cycle:
      1. Kill-switch check
      2. Parse alert payload (extract Pub/Sub message → base64 decode → JSON)
      3. Log invocation
      4. Idempotency dedup
      5. Suppression (Live Migration / bootstrap grace)
      6. Correlation (same-kind / cross-kind windows)
      7. Gather context + redact + truncate
      8. LLM analysis (or rule-based fallback)
      9. Notify Telegram + persist diagnosis

    Args:
        cloud_event: CloudEvent from Pub/Sub trigger containing alert payload.

    Returns:
        Status string: "disabled", "bad_payload", "closed", "duplicate",
        "suppressed:live_migration", "suppressed:bootstrap_grace",
        "correlated", or "ok".
    """
    # ─── Layer 0: Kill-switch (Req 7.2) ───────────────────────────────
    if not settings.enabled:
        return "disabled"

    # ─── Parse alert payload ──────────────────────────────────────────
    payload = _extract_payload(cloud_event)
    incident = parse_alert(payload)
    if incident is None:
        logger.warning("Alert payload not recognized", extra={"event": "bad_payload"})
        return "bad_payload"

    # ─── Structured log: event=invocation (Req 7.3) ───────────────────
    logger.info(
        "Incident received",
        extra={
            "event": "invocation",
            "incident_id": incident.id,
            "kind": incident.kind,
            "severity": incident.severity,
        },
    )

    # ─── Resolved notifications carry nothing to diagnose ────────────
    # Cloud Monitoring publishes a second message with state="closed" and
    # the same incident_id. Incidents open longer than DEDUP_TTL_SECONDS
    # (e.g. VM down all night) slipped past dedup and were diagnosed and
    # sent to Telegram as a fresh 🚨 incident after recovery.
    if _incident_state(incident) == "closed":
        logger.info(
            "Incident closed, skipping",
            extra={"event": "closed_skipped", "incident_id": incident.id},
        )
        return "closed"

    # ─── Layer 1: Idempotency dedup (Req 4.1) ────────────────────────
    if is_duplicate(incident.id):
        return "duplicate"

    # Atomic short-lease claim inside Firestore transaction closes the TOCTOU
    # window between concurrent Pub/Sub deliveries while ensuring an OOM/300s
    # crash does not silently swallow the incident for the full dedup TTL.
    if mark_seen(incident.id, ttl_seconds=settings.dedup_lease_seconds) is False:
        return "duplicate"

    # ─── Layer 2: Suppression (Req 9.2, 9.3) ─────────────────────────
    # Live Migration ±300s, then bootstrap grace (see suppression.py)
    suppressed = decide(incident, vm_facts)
    if suppressed is not None:
        if settings.notify_suppressed:
            if suppressed.vm_age is not None:
                notify_telegram_brief(incident, suppressed.reason, vm_age=int(suppressed.vm_age))
            else:
                notify_telegram_brief(incident, suppressed.reason)
        persist_diagnosis_skipped(incident, suppressed.reason)
        mark_sent(incident.id, ttl_seconds=settings.dedup_ttl_seconds)
        _log_suppressed(incident, suppressed.reason)
        return f"suppressed:{suppressed.reason}"

    # ─── Layer 3: Correlation (Req 9.1) ───────────────────────────────
    # A correlated signal is not diagnosed again, but if it outranks the
    # window (e.g. pg_fatal joining a cpu window) Telegram gets a short
    # severity-escalation note.
    correlation_id, correlated = find_or_create_incident_window(
        incident,
        on_escalation=lambda window_id: notify_telegram_correlation_update(
            window_id, incident
        ),
    )
    if correlated:
        mark_sent(incident.id, ttl_seconds=settings.dedup_ttl_seconds)
        # jsonPayload.event feeds the sre_agent/correlated_total metric.
        logger.info(
            "Incident correlated into open window",
            extra={
                "event": "correlated",
                "incident_id": incident.id,
                "window_id": correlation_id,
            },
        )
        return "correlated"

    # ─── Layer 4: gather + redact + truncate + LLM/fallback ───────────
    # A redelivery after a failed send reuses the stored diagnosis: no
    # second gather, no second paid LLM call.
    diagnosis = find_diagnosis(incident.id)
    if diagnosis is None:
        # Use a timeout guard for the processing phase
        diagnosis = _process_with_timeout(incident, correlation_id)
        # Persist before sending, so today's LLM count and cost include
        # this diagnosis even if Telegram fails.
        persist_diagnosis(diagnosis, correlation_id, incident_id=incident.id)

    # ─── Layer 5: notify ──────────────────────────────────────────────
    if notify_telegram(incident, diagnosis, correlation_id) is None:
        # Not delivered: release the dedup mark and fail the invocation so
        # Pub/Sub redelivers (RETRY_POLICY_RETRY, 24 h topic retention).
        unmark_seen(incident.id)
        logger.error(
            "Diagnosis not delivered, requesting Pub/Sub retry",
            extra={"event": "notify_retry", "incident_id": incident.id},
        )
        raise RuntimeError(f"telegram delivery failed for {incident.id}")

    mark_sent(incident.id, ttl_seconds=settings.dedup_ttl_seconds)
    return "ok"


def _log_suppressed(incident, reason: str) -> None:
    """jsonPayload.event feeds the sre_agent/suppressed_total metric."""
    logger.info(
        "Incident suppressed",
        extra={"event": "suppressed", "reason": reason, "incident_id": incident.id},
    )


def _process_with_timeout(incident, correlation_id: str | None):
    """Run gather/redact/truncate/LLM within PROCESSING_TIMEOUT_SECONDS.

    On timeout, falls back to rule_based_diagnose with partial context.

    Args:
        incident: Parsed incident.
        correlation_id: Correlation window ID.

    Returns:
        Diagnosis object (from LLM or rule-based fallback).
    """
    timeout_sec = settings.processing_timeout_seconds
    result_holder: list = []
    error_holder: list = []
    cancelled = threading.Event()

    def _do_processing():
        try:
            diag = _gather_and_analyze(incident, correlation_id, cancelled=cancelled)
            result_holder.append(diag)
        except Exception as exc:
            error_holder.append(exc)

    worker = threading.Thread(target=_do_processing, daemon=True)
    worker.start()
    worker.join(timeout=timeout_sec)

    if worker.is_alive():
        # Signal worker not to issue a paid LLM call if gather_context finishes late.
        cancelled.set()
        # Timeout — use rule-based fallback
        logger.warning(
            "Processing timeout exceeded",
            extra={
                "event": "processing_timeout",
                "incident_id": incident.id,
                "timeout_seconds": timeout_sec,
            },
        )
        diagnosis = rule_based_diagnose(incident, [])
        diagnosis.hypothesis = f"[timeout] {diagnosis.hypothesis}"
        return diagnosis

    if error_holder:
        # Unexpected error during processing — fallback
        logger.error(
            "Processing error",
            extra={
                "event": "processing_error",
                "incident_id": incident.id,
                "error": str(error_holder[0]),
            },
        )
        diagnosis = rule_based_diagnose(incident, [])
        diagnosis.hypothesis = f"[processing error] {diagnosis.hypothesis}"
        return diagnosis

    return result_holder[0]


def _gather_and_analyze(
    incident,
    correlation_id: str | None,
    cancelled: threading.Event | None = None,
):
    """Gather context, redact, truncate, and run LLM or fallback.

    Args:
        incident: Parsed incident.
        correlation_id: Correlation window ID.
        cancelled: Optional event set when the caller timed out, preventing
            orphaned worker threads from making unrecorded paid LLM calls.

    Returns:
        Diagnosis object.
    """
    # Gather context
    signals, metadata = gather_context(incident, settings)

    # Redact secrets
    signals = redact_signals(signals)

    # Truncate to token budget
    signals = truncate_context(signals)

    if cancelled is not None and cancelled.is_set():
        diagnosis = rule_based_diagnose(incident, signals)
        diagnosis.hypothesis = f"[timeout] {diagnosis.hypothesis}"
        return diagnosis

    # Budget check (Req 4.2, 4.4)
    if today_cost_usd() >= settings.llm_budget_usd_per_day:
        logger.info(
            "Budget exhausted, using rule-based fallback",
            extra={
                "event": "budget_exhausted",
                "incident_id": incident.id,
            },
        )
        diagnosis = rule_based_diagnose(incident, signals)
        diagnosis.hypothesis = f"[budget exhausted] {diagnosis.hypothesis}"
        return diagnosis

    # Daily LLM limit: only the first N incidents of the UTC day get an LLM
    # diagnosis; critical incidents get reserved extra slots so an early
    # warning cannot force a real outage onto the rule-based fallback.
    effective_limit = settings.llm_max_diagnoses_per_day + (
        settings.llm_critical_extra_diagnoses_per_day
        if incident.severity == "critical"
        else 0
    )
    if today_llm_diagnoses() >= effective_limit:
        logger.info(
            "Daily LLM diagnosis limit reached, using rule-based fallback",
            extra={
                "event": "llm_daily_limit",
                "incident_id": incident.id,
                "severity": incident.severity,
                "effective_limit": effective_limit,
            },
        )
        diagnosis = rule_based_diagnose(incident, signals)
        diagnosis.hypothesis = f"[daily LLM limit] {diagnosis.hypothesis}"
        return diagnosis

    if cancelled is not None and cancelled.is_set():
        diagnosis = rule_based_diagnose(incident, signals)
        diagnosis.hypothesis = f"[timeout] {diagnosis.hypothesis}"
        return diagnosis

    # LLM call with fallback (Req 6.4)
    try:
        diagnosis = analyze_with_llm(incident, signals)
    except Exception as exc:
        reason = str(exc) or type(exc).__name__
        logger.warning(
            "LLM call failed, using rule-based fallback",
            extra={
                "event": "llm_failed",
                "incident_id": incident.id,
                "error": reason,
            },
        )
        diagnosis = rule_based_diagnose(incident, signals)
        diagnosis.hypothesis = f"[llm down: {reason}] {diagnosis.hypothesis}"
        # Preserve billed token/cost accounting when the LLM returned HTTP 200
        # but JSON/schema validation failed, so daily caps still apply.
        billed_usage = getattr(exc, "llm_usage", None)
        billed_cost = getattr(exc, "llm_cost_usd", None)
        if isinstance(billed_usage, dict) and isinstance(billed_cost, (int, float)):
            diagnosis.tokens_in = int(billed_usage.get("input", 0))
            diagnosis.tokens_out = int(billed_usage.get("output", 0))
            diagnosis.cost_usd = float(billed_cost)

    return diagnosis
