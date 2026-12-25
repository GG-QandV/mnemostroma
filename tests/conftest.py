"""Shared pytest fixtures."""
import sys

import pytest

@pytest.fixture(autouse=True)
def _reset_oauth_rate_limits():
    """OAuth rate limits are process-wide; give every test a fresh window."""
    oauth = sys.modules.get("mnemostroma.integration.mcp_oauth_adapter")
    if oauth is not None:
        oauth._register_limit.events.clear()
        oauth._secret_failures.events.clear()
    yield
