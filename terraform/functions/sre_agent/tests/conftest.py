"""Shared test configuration for sre_agent tests.

Sets required environment variables before any module imports.
"""

import os
from unittest.mock import patch

import pytest

# Set required env vars for Settings instantiation during tests
os.environ.setdefault("GCP_PROJECT_ID", "test-project-id")


@pytest.fixture(autouse=True)
def _no_stored_diagnosis():
    """main.py looks up a stored diagnosis first; tests that run the main
    pipeline would otherwise reach real Firestore. Tests that need a
    stored diagnosis patch sre_agent.main.find_diagnosis themselves."""
    with patch("sre_agent.main.find_diagnosis", return_value=None):
        yield
