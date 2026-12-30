"""Shared pytest fixtures: mock config and CloverClient backed by respx."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import respx

from clover_mcp.client import CloverClient
from clover_mcp.config import Config


# Collection imports the FastMCP entry point before function-scoped fixtures run.
# Keep developer credentials out of boot configuration as well as test bodies.
def pytest_configure(config: pytest.Config) -> None:
    guard = pytest.MonkeyPatch()
    config.add_cleanup(guard.undo)
    guard.setenv("PYTHON_DOTENV_DISABLED", "1")
    guard.setattr("clover_mcp.config.load_dotenv", lambda *a, **k: False)
    for name in list(os.environ):
        if name.startswith("CLOVER_"):
            guard.delenv(name)


TEST_MERCHANT_ID = "TESTMERCHANT1"
TEST_TOKEN = "test_access_token"
TEST_BASE = "https://apisandbox.dev.clover.com"


@pytest.fixture
def test_config(tmp_path: Path) -> Config:
    return Config(
        merchant_id=TEST_MERCHANT_ID,
        access_token=TEST_TOKEN,
        region="na",
        sandbox=True,
        auth_mode="token",
        refresh_token="",
        oauth_client_id="",
        oauth_client_secret="",
        token_store=tmp_path / "tokens.json",
        require_elicitation=False,  # direct tool tests use trusted explicit confirmation
    )


@pytest.fixture
def mock_http():
    """Activate respx mock router for httpx calls during the test."""
    with respx.mock(base_url=TEST_BASE, assert_all_called=False) as router:
        yield router


@pytest.fixture
def client(test_config: Config, mock_http: respx.Router) -> CloverClient:
    """A CloverClient wired to the test config and respx mock router."""
    return CloverClient(test_config)
