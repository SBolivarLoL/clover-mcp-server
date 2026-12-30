"""Contract: the startup permission self-check fails fast on auth/permission
problems but does not crash on transient errors."""

from __future__ import annotations

import httpx
import pytest
import respx

from clover_mcp.runtime import Runtime, check_permissions
from tests.conftest import TEST_MERCHANT_ID

_M = f"/v3/merchants/{TEST_MERCHANT_ID}"
_PROBES = [_M, f"{_M}/payments", f"{_M}/orders", f"{_M}/items", f"{_M}/customers"]


@pytest.fixture
async def wired(test_config, mock_http):
    runtime = Runtime(test_config)
    try:
        yield runtime
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_all_scopes_ok_does_not_exit(wired: Runtime, mock_http: respx.Router) -> None:
    for p in _PROBES:
        mock_http.get(p).mock(return_value=httpx.Response(200, json={"elements": []}))
    await check_permissions(wired)  # must not raise SystemExit


@pytest.mark.asyncio
async def test_missing_scope_warns_but_does_not_crash(
    wired: Runtime, mock_http: respx.Router, capsys: pytest.CaptureFixture[str]
) -> None:
    for p in _PROBES:
        mock_http.get(p).mock(return_value=httpx.Response(200, json={"elements": []}))
    # items returns 403 → missing INVENTORY_R. Startup must NOT crash (hosted
    # pre-flight needs the server to start); it warns and the tool 403s at call time.
    mock_http.get(f"{_M}/items").mock(
        return_value=httpx.Response(403, json={"message": "Missing INVENTORY_R"})
    )
    await check_permissions(wired)  # must not raise
    assert "Missing required Clover permissions" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_bad_token_warns_but_does_not_crash(
    wired: Runtime, mock_http: respx.Router, capsys: pytest.CaptureFixture[str]
) -> None:
    mock_http.get(_M).mock(return_value=httpx.Response(401, json={"message": "bad token"}))
    await check_permissions(wired)  # must not raise — surfaces per tool call
    assert "Invalid or expired Clover access token" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_transient_error_does_not_crash(wired: Runtime, mock_http: respx.Router) -> None:
    for p in _PROBES:
        mock_http.get(p).mock(return_value=httpx.Response(200, json={"elements": []}))
    # one probe hits a network error — should warn and continue, not exit
    mock_http.get(f"{_M}/orders").mock(side_effect=httpx.ConnectError("boom"))
    await check_permissions(wired)  # must not raise
