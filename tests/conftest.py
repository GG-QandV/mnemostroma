"""Shared pytest fixtures."""
import os
import sys

import pytest

os.environ.setdefault("MNEMO_ALLOWED_HOSTS", "testserver")  # Starlette TestClient

@pytest.fixture(autouse=True)
def _reset_oauth_rate_limits():
    """OAuth rate limits are process-wide; give every test a fresh window."""
    oauth = sys.modules.get("mnemostroma.integration.mcp_oauth_adapter")
    if oauth is not None:
        oauth._register_limit.events.clear()
        oauth._secret_failures.events.clear()
    yield
