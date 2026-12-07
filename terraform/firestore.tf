# ==========================================
# Firestore for the SRE agent
# ==========================================
#
# The agent (functions/sre_agent/store.py) keeps dedup marks, correlation
# windows, diagnoses and the daily LLM count/cost in Firestore. The API
# was never enabled and no database existed, so every call failed with
# 403 and the agent degraded silently: budget_check returned "exhausted"
# (no LLM call ever ran), dedup and Pub/Sub retry did not work
# (Cloud Logging, 2026-11-28..12-04).
#
# Native mode: the code uses the google.cloud.firestore client
# (collections, where, transactions). Only the "(default)" database gets
# the Firestore free quota (1 GiB, 50k reads / 20k writes / 20k deletes
# per day), far above this agent's few writes per incident.

resource "google_project_service" "firestore" {
  project            = var.project_id
  service            = "firestore.googleapis.com"
  disable_on_destroy = false
}

resource "google_firestore_database" "default" {
  project     = var.project_id
  name        = "(default)"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"

  # Only agent state lives here (dedup, windows, 30-day diagnoses), but
  # keep it out of reach of an accidental destroy.
  delete_protection_state = "DELETE_PROTECTION_ENABLED"
  deletion_policy         = "ABANDON"

  depends_on = [google_project_service.firestore]
}

# find_or_create_incident_window: resource_key == X AND opened_at in range.
# Equality on one field plus a range on another needs a composite index.
resource "google_firestore_index" "incident_windows_resource_opened" {
  project    = var.project_id
  database   = google_firestore_database.default.name
  collection = "incident_windows"

  fields {
    field_path = "resource_key"
    order      = "ASCENDING"
  }
  fields {
    field_path = "opened_at"
    order      = "ASCENDING"
  }
}

# TTL: Firestore deletes expired documents itself, so the collections
# do not grow without bound. ttl_expires_at is never queried, so its
# single-field indexes are disabled (index_config {}), as Google advises
# for TTL timestamp fields.
resource "google_firestore_field" "incidents_ttl" {
  project    = var.project_id
  database   = google_firestore_database.default.name
  collection = "incidents"
  field      = "ttl_expires_at"

  ttl_config {}
  index_config {}
}

resource "google_firestore_field" "diagnoses_ttl" {
  project    = var.project_id
  database   = google_firestore_database.default.name
  collection = "diagnoses"
  field      = "ttl_expires_at"

  ttl_config {}
  index_config {}
}

resource "google_firestore_field" "incident_windows_ttl" {
  project    = var.project_id
  database   = google_firestore_database.default.name
  collection = "incident_windows"
  field      = "ttl_expires_at"

  ttl_config {}
  index_config {}
}

resource "google_firestore_field" "diagnoses_skipped_ttl" {
  project    = var.project_id
  database   = google_firestore_database.default.name
  collection = "diagnoses_skipped"
  field      = "ttl_expires_at"

  ttl_config {}
  index_config {}
}
