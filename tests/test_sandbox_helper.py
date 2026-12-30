"""All callback and provisioning tests are offline. Never open a browser."""

import urllib.parse

import httpx
import pytest

from clover_mcp.auth import TokenStore
from clover_mcp.config import token_store_path
from scripts import get_sandbox_token as helper


def test_callback_requires_matching_state_and_excludes_ambiguous_values():
    url = helper._authorize_url("client", "state1")
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"] == ["state1"]
    assert helper._callback("/?code=accepted&merchant_id=M1&state=state1", "state1") == (
        "accepted",
        "M1",
    )
    for path in (
        "/?code=x",
        "/?code=x&state=other",
        "/?code=x&state=state1&state=x",
        "/other?code=x&state=state1",
        "/?code=x&state=state1&code=y",
    ):
        assert helper._callback(path, "state1") is None
    with pytest.raises(RuntimeError, match="declined") as error:
        helper._callback("/?state=state1&error=private", "state1")
    assert "private" not in str(error.value)


def test_default_stores_are_separate():
    assert token_store_path(sandbox=True) != token_store_path(sandbox=False)


def test_provision_once_without_printing_secrets(tmp_path, monkeypatch, mock_http, capsys):
    path = tmp_path / "sandbox.json"
    monkeypatch.setattr(helper, "load_dotenv", lambda: None)
    monkeypatch.setenv("CLOVER_TOKEN_STORE", str(path))
    monkeypatch.setenv("CLOVER_OAUTH_CLIENT_ID", "client")
    monkeypatch.setenv("CLOVER_OAUTH_CLIENT_SECRET", "private-secret")
    monkeypatch.setattr(helper, "_authorize", lambda _: ("private-code", "M1"))
    pair = {"access_token": "private-access", "refresh_token": "private-refresh"}
    exchange = mock_http.post("/oauth/v2/token").mock(return_value=httpx.Response(200, json=pair))
    helper.main()
    with pytest.raises(SystemExit, match="already exists"):
        helper.main()
    with pytest.raises(FileExistsError):
        TokenStore(path).save({"access_token": "unwanted"}, overwrite=False)
    assert exchange.call_count == 1
    assert TokenStore(path).load() == pair
    output = str(capsys.readouterr())
    assert all(value not in output for value in (*pair.values(), "private-code", "private-secret"))
