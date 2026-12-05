"""store.py queries build Firestore filters without the positional-args warning.

Why: google-cloud-firestore emits a UserWarning for .where("f", "==", v) on
every query; the agent runs these queries on each incident, so Cloud Run
logs filled with the warning. A real (offline) client is used, because a
MagicMock never warns.
"""

import warnings
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from google.cloud.firestore_v1.collection import CollectionReference
from google.cloud.firestore_v1.query import Query

from sre_agent.models import Incident


def _offline_db():
    return firestore.Client(project="test", credentials=AnonymousCredentials())


def test_store_queries_do_not_warn():
    from sre_agent import store

    incident = Incident(
        id="inc-1",
        kind="cpu",
        severity="warning",
        started_at=datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc),
        resource={"vm": "n8n-1"},
        raw_payload={},
        source="cloud-monitoring",
    )
    doc_ref = MagicMock(id="w-1")
    with (
        patch.object(store, "_get_db", _offline_db),
        patch.object(Query, "stream", return_value=iter([])),
        patch.object(CollectionReference, "add", return_value=(None, doc_ref)),
        warnings.catch_warnings(record=True) as caught,
    ):
        warnings.simplefilter("always")
        store.today_cost_usd()
        store.today_llm_diagnoses()
        store.find_diagnosis("inc-1")
        store.find_or_create_incident_window(incident)

    positional = [w for w in caught if "positional arguments" in str(w.message)]
    assert positional == []
