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


@pytest.mark.parametrize("multi,sandbox", [(True, True), (False, False)])
async def test_demo_and_seed_refuse_non_sandbox_or_multi_merchant(
    multi, sandbox, test_config, monkeypatch, mock_http
):
    from dataclasses import replace

    from scripts import demo, seed_sandbox

    config = replace(test_config, multi_merchant=multi, sandbox=sandbox)
    for script in (demo, seed_sandbox):
        monkeypatch.setattr(script, "load_config", lambda: config)
    for run in (demo.main, seed_sandbox.verify, seed_sandbox.seed, seed_sandbox.cleanup):
        with pytest.raises(SystemExit, match="single sandbox"):
            await run()
    assert not mock_http.calls


async def test_seed_and_cleanup_recover_only_recorded_objects(
    test_config, tmp_path, monkeypatch, mock_http
):
    from dataclasses import replace

    from clover_mcp.errors import CloverAPIError
    from scripts import seed_sandbox as script

    config = replace(test_config, write_limit_count=12)
    monkeypatch.setattr(script, "load_config", lambda: config)
    state = tmp_path / "state.json"
    monkeypatch.setattr(script, "STATE_FILE", state)
    base = f"/v3/merchants/{config.merchant_id}"
    # Simulate an interrupted run with a known neighbor that must be preserved.
    objects = {"/categories/neighbor"}

    def post(request):
        resource = request.url.path.removeprefix(base)
        if resource == "/modifier_groups":
            return httpx.Response(503)
        objects.add(resource + "/new")
        return httpx.Response(200, json={"id": "new"})

    mock_http.route(method="POST").mock(side_effect=post)
    with pytest.raises(CloverAPIError):
        await script.seed()
    assert script._load_state(config.merchant_id) == [["tax_rates", "new"], ["categories", "new"]]
    assert state.stat().st_mode & 0o777 == 0o600
    saved = state.read_bytes()
    with pytest.raises(SystemExit, match="Existing seed"):
        await script.seed()
    assert saved == state.read_bytes() and len(mock_http.calls) == 3
    monkeypatch.setattr(script, "load_config", lambda: replace(config, merchant_id="other"))
    with pytest.raises(SystemExit, match="another merchant"):
        await script.cleanup()
    assert len(mock_http.calls) == 3

    monkeypatch.setattr(script, "load_config", lambda: config)
    reject_tax = True

    def delete(request):
        resource = request.url.path.removeprefix(base)
        if resource == "/tax_rates/new" and reject_tax:
            return httpx.Response(403)
        objects.remove(resource)
        return httpx.Response(204)

    mock_http.route(method="DELETE").mock(side_effect=delete)
    with pytest.raises(CloverAPIError):
        await script.cleanup()
    assert script._load_state(config.merchant_id) == [["tax_rates", "new"]]
    assert objects == {"/tax_rates/new", "/categories/neighbor"}
    reject_tax = False
    await script.cleanup()
    await script.cleanup()
    assert objects == {"/categories/neighbor"} and not state.exists()


async def test_validate_the_entire_cleanup_plan_before_any_delete(
    test_config, tmp_path, monkeypatch, mock_http
):
    from scripts import seed_sandbox as script

    monkeypatch.setattr(script, "load_config", lambda: test_config)
    monkeypatch.setattr(script, "STATE_FILE", tmp_path / "state.json")
    script._save_state(
        test_config.merchant_id, [["items", "bad/id"], ["orders", "good"]], create=True
    )
    with pytest.raises(ValueError, match="single Clover ID"):
        await script.cleanup()
    assert not mock_http.calls


async def test_seed_respects_operator_write_budget_before_creation(
    test_config, tmp_path, monkeypatch, mock_http
):
    from scripts import seed_sandbox as script

    monkeypatch.setattr(script, "load_config", lambda: test_config)
    monkeypatch.setattr(script, "STATE_FILE", tmp_path / "state.json")
    with pytest.raises(SystemExit, match="window limit"):
        await script.seed()
    assert not script.STATE_FILE.exists() and not mock_http.calls


async def test_complete_seed_and_cleanup_use_same_sandbox_and_reverse_order(
    test_config, tmp_path, monkeypatch, mock_http
):
    from dataclasses import replace

    from scripts import seed_sandbox as script

    config = replace(test_config, write_limit_count=12)
    monkeypatch.setattr(script, "load_config", lambda: config)
    monkeypatch.setattr(script, "STATE_FILE", tmp_path / "state.json")
    created = iter(range(12))
    mock_http.route(method="POST").mock(
        side_effect=lambda _: httpx.Response(200, json={"id": f"ID{next(created)}"})
    )
    deleted = mock_http.route(method="DELETE").respond(204)
    await script.seed()
    rows = script._load_state(config.merchant_id)
    assert len(rows) == 7 and len(mock_http.calls) == 12
    await script.cleanup()
    assert [call.request.url.path for call in deleted.calls] == [
        f"/v3/merchants/{config.merchant_id}/{kind}/{rid}" for kind, rid in reversed(rows)
    ]
