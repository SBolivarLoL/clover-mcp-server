"""Run the actual HTTP app in process. Keys, merchants and network responses are fixtures."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastmcp.server.auth.providers.jwt import RSAKeyPair

from clover_mcp import server
from clover_mcp.client import CloverClient
from clover_mcp.config import load_config
from clover_mcp.runtime import Runtime
from tests.conftest import TEST_MERCHANT_ID

ORIGIN = "https://pos.example"
ISSUER = "https://identity.example/"
HEADERS = {"Accept": "application/json, text/event-stream"}
REQUEST = {
    "jsonrpc": "2.0",
    "method": "tools/call",
    "id": 1,
    "params": {"name": "get_merchant_info", "arguments": {}},
}


def configure(monkeypatch, tmp_path):
    monkeypatch.setenv("CLOVER_MULTI_MERCHANT", "true")
    monkeypatch.setenv("CLOVER_MERCHANT_STORE", str(tmp_path / "tenants.json"))
    monkeypatch.setenv("CLOVER_PUBLIC_URL", ORIGIN)
    monkeypatch.setenv("CLOVER_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("CLOVER_AUTH_JWKS_URI", ISSUER + "keys")
    monkeypatch.setenv("CLOVER_SANDBOX", "true")
    monkeypatch.setenv("CLOVER_AUTH_SCOPES", "pos")
    monkeypatch.setenv(
        "CLOVER_TENANTS_JSON",
        json.dumps(
            {
                "alice": {"merchant_id": "MA", "access_token": "key-a"},
                "bob": {"merchant_id": "MB", "access_token": "key-b"},
            }
        ),
    )


async def test_http_factory_enforces_auth_and_routes_each_signed_request(
    monkeypatch, tmp_path, mock_http
):
    configure(monkeypatch, tmp_path)
    hosted = await server.create_server()
    assert {t.name for t in await hosted.list_tools()} == {
        t.name for t in await server.mcp.list_tools()
    }
    pair = RSAKeyPair.generate()

    async def public_key(_token):
        return pair.public_key

    monkeypatch.setattr(hosted.auth.token_verifier, "_get_verification_key", public_key)
    app = hosted.http_app(path="/mcp", stateless_http=True, json_response=True)

    def headers(subject, audience=ORIGIN + "/mcp"):
        token = pair.create_token(subject=subject, issuer=ISSUER, audience=audience, scopes=["pos"])
        return {**HEADERS, "Authorization": f"Bearer {token}", "X-Forwarded-User": "bob"}

    def reply(request):
        merchant = request.url.path.rsplit("/", 1)[-1]
        assert (
            request.headers["authorization"]
            == {"MA": "Bearer key-a", "MB": "Bearer key-b"}[merchant]
        )
        return httpx.Response(200, json={"id": merchant, "defaultCurrency": "USD"})

    for name in ("MA", "MB"):
        mock_http.get(f"/v3/merchants/{name}").mock(side_effect=reply)

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
        ) as client,
    ):
        assert (await client.get("/healthz")).json() == {"ok": True}
        wrong_origin = await client.post(
            "/mcp", json=REQUEST, headers={**HEADERS, "Origin": "https://other.example"}
        )
        assert wrong_origin.status_code == 403
        wrong_host = await client.post(
            "/mcp", json=REQUEST, headers={**HEADERS, "Host": "other.example"}
        )
        assert wrong_host.status_code == 421
        same_origin = await client.post("/mcp", json=REQUEST, headers={**HEADERS, "Origin": ORIGIN})
        assert same_origin.status_code == 401
        metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
        assert metadata.json()["resource"] == ORIGIN + "/mcp"
        for rejected in (HEADERS, headers("alice", "another-service")):
            response = await client.post("/mcp", json=REQUEST, headers=rejected)
            assert response.status_code == 401
        diagnostic = await client.post(
            "/mcp",
            json={**REQUEST, "params": {"name": "whoami", "arguments": {}}},
            headers=headers("alice"),
        )
        status = diagnostic.json()["result"]["structuredContent"]
        assert status["tenant_provisioned"] and status["resolved_tenant_key"] == "alice"
        assert status["authenticated"] and not status["write_scope_granted"]
        assert status["require_elicitation"] and "key-a" not in diagnostic.text
        assert "Bearer " not in diagnostic.text
        denied = await client.post("/mcp", json=REQUEST, headers=headers("unmapped"))
        assert denied.json()["result"]["isError"]
        assert not mock_http.calls

        async def merchant_for(subject):
            res = await client.post("/mcp", json=REQUEST, headers=headers(subject))
            assert res.status_code == 200
            return res.json()["result"]["structuredContent"]["id"]

        merchants = await asyncio.gather(
            *(merchant_for(s) for s in ("alice", "bob", "alice", "bob"))
        )
        assert merchants == ["MA", "MB", "MA", "MB"]
        assert len(mock_http.calls) == 2


async def test_stdio_server_does_not_serve_tools_over_accidental_http(monkeypatch, tmp_path):
    monkeypatch.setenv("CLOVER_MULTI_MERCHANT", "true")
    monkeypatch.setenv("CLOVER_MERCHANT_STORE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(server, "_BOOT_CONFIG", load_config())
    app = server.mcp.http_app(path="/mcp", stateless_http=True, json_response=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
        ) as client,
    ):
        for credentials in ({}, {"Authorization": "Bearer synthetic"}):
            response = await client.post("/mcp", json=REQUEST, headers={**HEADERS, **credentials})
            assert response.status_code == 401


def test_only_explicit_managed_mode_defers_auth(monkeypatch):
    monkeypatch.setenv("CLOVER_MULTI_MERCHANT", "true")
    monkeypatch.setenv("CLOVER_MANAGED_AUTH", "true")
    assert load_config().require_elicitation
    monkeypatch.setenv("CLOVER_TRANSPORT", "http")
    with pytest.raises(RuntimeError, match="CLOVER_MANAGED_AUTH"):
        server._boot_config()


async def test_self_hosted_does_not_mix_headers_with_validated_claims(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("CLOVER_TENANT_HEADER", "x-forwarded-user")
    monkeypatch.setenv("CLOVER_TRUST_IDENTITY_HEADER", "true")
    with pytest.raises(RuntimeError, match="validated JWT claims"):
        await server.create_server()


async def test_independent_lifetimes_release_clients_and_cache_metadata(
    test_config,
    mock_http,
    monkeypatch,
):
    base = f"/v3/merchants/{TEST_MERCHANT_ID}"
    root = mock_http.get(base).respond(200, json={"id": TEST_MERCHANT_ID, "currency": "USD"})
    for path in ("orders", "payments", "customers", "items", "employees"):
        mock_http.get(f"{base}/{path}").respond(200, json={"elements": []})
    monkeypatch.setattr(server, "_BOOT_CONFIG", test_config)
    async with server._lifespan(server.mcp) as first, server._lifespan(server.mcp) as second:
        one, two = first["clover"].client(), second["clover"].client()
        assert one is not two
        assert await one.merchant_currency() == await two.merchant_currency() == "USD"
        assert root.call_count == 2
    assert one._http.is_closed and two._http.is_closed


async def test_startup_timeout_does_not_leak_pending_probes(monkeypatch, test_config, capsys):
    import clover_mcp.runtime as runtime

    instance = Runtime(test_config)
    cancelled = asyncio.Event()

    async def blocked(self):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(runtime, "_PROBE_TIMEOUT", 0.02)
    monkeypatch.setattr(CloverClient, "get_merchant_info", blocked)
    try:
        await runtime.check_permissions(instance)
        assert cancelled.is_set() and "timed out" in capsys.readouterr().err
    finally:
        await instance.close()


@pytest.mark.parametrize("stateless", [False, True])
async def test_http_write_scope_checked_on_every_call_including_cached_clients(
    monkeypatch,
    tmp_path,
    mock_http,
    stateless,
):
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("CLOVER_AUTH_WRITE_SCOPE", "catalog:edit")
    # Simulate a trusted client that already collects explicit approval.
    monkeypatch.setenv("CLOVER_REQUIRE_ELICITATION", "false")
    hosted = await server.create_server()
    pair = RSAKeyPair.generate()

    async def key(_token):
        return pair.public_key

    monkeypatch.setattr(hosted.auth.token_verifier, "_get_verification_key", key)
    app = hosted.http_app(path="/mcp", stateless_http=stateless, json_response=True)
    target = mock_http.post("/v3/merchants/MA/categories").respond(
        200, json={"id": "C1", "name": "Tea"}
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client,
    ):
        metadata = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert set(metadata["scopes_supported"]) == {"pos", "catalog:edit"}

        def credentials(scopes):
            token = pair.create_token(
                subject="alice", issuer=ISSUER, audience=ORIGIN + "/mcp", scopes=["pos", *scopes]
            )
            return {**HEADERS, "Authorization": "Bearer " + token}

        if not stateless:
            # A session created by a writer must respect the next request's
            # reduced token scopes. Negotiate through the real MCP lifecycle.
            authorized = credentials(["catalog:edit"])
            start = await client.post(
                "/mcp",
                headers=authorized,
                json={
                    "jsonrpc": "2.0",
                    "method": "initialize",
                    "id": 0,
                    "params": {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {},
                        "clientInfo": {"name": "offline-fixture", "version": "1.0"},
                    },
                },
            )
            assert start.status_code == 200
            client.headers.update(
                {
                    "MCP-Session-Id": start.headers["MCP-Session-Id"],
                    "MCP-Protocol-Version": start.json()["result"]["protocolVersion"],
                }
            )
            init = await client.post(
                "/mcp",
                headers=authorized,
                json={
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                },
            )
            assert init.status_code == 202

        sequence = 0

        async def call(scopes, **args):
            nonlocal sequence
            sequence += 1
            payload = {
                **REQUEST,
                "id": sequence,
                "params": {
                    "name": "create_category",
                    "arguments": {
                        "name": "Tea",
                        "confirm": True,
                        **args,
                    },
                },
            }
            res = await client.post("/mcp", json=payload, headers=credentials(scopes))
            return res.json()["result"]

        assert (await call([], dry_run=True))["structuredContent"]["dry_run"]
        for scopes in ([], ["catalog:edit-more"]):
            denied = await call(scopes)
            assert denied["isError"] and "catalog:edit" in denied["content"][0]["text"]
        assert not mock_http.calls
        allowed = await call(["catalog:edit"])
        assert allowed["structuredContent"]["category"]["id"] == "C1"
        assert (await call([]))["isError"]
        assert target.call_count == len(mock_http.calls) == 1
        assert target.calls.last.request.headers["authorization"] == "Bearer key-a"


async def test_endpoint_matches_discovery_and_audience(monkeypatch, tmp_path):
    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("CLOVER_HTTP_PATH", "/tools/pos")
    hosted = await server.create_server()
    with pytest.raises(RuntimeError, match="CLOVER_HTTP_PATH"):
        hosted.http_app(path="/wrong")
    app = hosted.http_app(stateless_http=True)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client,
    ):
        metadata = await client.get("/.well-known/oauth-protected-resource/tools/pos")
        assert (
            metadata.json()["resource"]
            == hosted.auth.token_verifier.audience
            == ORIGIN + "/tools/pos"
        )
        assert (await client.post("/tools/pos", json=REQUEST, headers=HEADERS)).status_code == 401


async def test_mapping_revocation_applies_to_cached_reads_and_pending_confirmation(
    monkeypatch, test_config, tmp_path, mock_http
):
    from dataclasses import replace

    from fastmcp.server.elicitation import AcceptedElicitation

    from clover_mcp import remote
    from clover_mcp.tools.inventory import create_category

    store = tmp_path / "merchants.json"
    alice = {"merchant_id": "M1", "access_token": "one"}
    bob = {"merchant_id": "M2", "access_token": "two"}

    def publish(data):
        new = tmp_path / "staged.json"
        new.write_text(json.dumps(data))
        new.replace(store)

    publish({"alice": alice, "bob": bob})
    config = replace(
        test_config,
        multi_merchant=True,
        merchant_store=store,
        tenant_header="x-user",
        trust_identity_header=True,
        require_elicitation=True,
    )
    caller = {"x-user": "alice"}
    monkeypatch.setattr(remote, "_request_headers", lambda: caller)
    runtime = Runtime(config)
    original = runtime.client()
    caller["x-user"] = "bob"
    neighbor = runtime.client()
    caller["x-user"] = "alice"
    assert runtime.client() is original

    class RevokeWhileApproving:
        async def elicit(self, *args, **kwargs):
            publish({"bob": bob})
            return AcceptedElicitation(data=None)

    try:
        with pytest.raises(PermissionError, match="No Clover merchant"):
            await create_category(original, RevokeWhileApproving(), "Tea")
        with pytest.raises(PermissionError, match="No Clover merchant"):
            runtime.client()
        caller["x-user"] = "bob"
        assert runtime.client() is neighbor
        caller["x-user"] = "alice"
        publish({"alice": {"merchant_id": "M3", "access_token": "three"}, "bob": bob})
        reassigned = runtime.client()
        assert reassigned is not original and reassigned._config.merchant_id == "M3"
        with pytest.raises(PermissionError, match="mapping changed"):
            await original.get("/orders")
        store.write_text("{")
        with pytest.raises(RuntimeError, match="not valid JSON"):
            runtime.client()
        store.unlink()
        with pytest.raises(PermissionError, match="No Clover merchant"):
            runtime.client()
        assert not mock_http.calls
    finally:
        await runtime.close()
    assert original._http.is_closed and neighbor._http.is_closed and reassigned._http.is_closed


async def test_gateway_requires_one_unambiguous_identity(monkeypatch, tmp_path, mock_http):
    from functools import partial

    from fastmcp import FastMCP

    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("CLOVER_MANAGED_AUTH", "true")
    monkeypatch.setenv("CLOVER_TENANT_HEADER", "X-Forwarded-User")
    monkeypatch.setenv("CLOVER_TRUST_IDENTITY_HEADER", "true")
    # Exercise the header list as received over HTTP, preserving duplicate fields.
    gateway = FastMCP("Test gateway", lifespan=partial(server._lifespan, config=load_config()))
    for name in ("get_merchant_info", "whoami"):
        gateway.add_tool(await server.mcp.get_tool(name))
    app = gateway.http_app(path="/mcp", stateless_http=True, json_response=True)
    mock_http.get("/v3/merchants/MA").respond(200, json={"id": "MA"})
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client,
    ):
        for values in ([], ["alice,bob"], ["bob", "alice"], ["alice", "alice"], [" alice"]):
            headers = [*HEADERS.items(), *(("X-Forwarded-User", value) for value in values)]
            res = await client.post("/mcp", json=REQUEST, headers=headers)
            assert res.json()["result"]["isError"]
        assert not mock_http.calls
        headers = {
            **HEADERS,
            "X-Forwarded-User": "alice",
            "Horizon-WorkOS-User": '{"token":"private"}',
            "Cookie": "private-cookie",
            "Authorization": "Bearer private-auth",
        }
        diagnostic = await client.post(
            "/mcp", json={**REQUEST, "params": {"name": "whoami", "arguments": {}}}, headers=headers
        )
        data = diagnostic.json()["result"]["structuredContent"]
        assert data["tenant_provisioned"] and data["resolved_tenant_key"] == "alice"
        assert "private" not in diagnostic.text and "tenant_count" not in data
        res = await client.post("/mcp", json=REQUEST, headers=headers)
        assert res.json()["result"]["structuredContent"]["id"] == "MA"
        assert len(mock_http.calls) == 1


async def test_cached_client_belongs_only_to_its_live_identity(monkeypatch, tmp_path, mock_http):
    from clover_mcp import remote

    configure(monkeypatch, tmp_path)
    monkeypatch.setenv("CLOVER_TENANT_HEADER", "x-user")
    monkeypatch.setenv("CLOVER_TRUST_IDENTITY_HEADER", "true")
    caller = {"x-user": "alice"}
    monkeypatch.setattr(remote, "_request_headers", lambda: caller)
    runtime = Runtime(load_config())
    mock_http.get("/v3/merchants/MA").respond(200, json={"id": "MA"})
    try:
        original = runtime.client()
        assert (await original.get_merchant_info())["id"] == "MA"
        for other in ("bob", ""):
            caller["x-user"] = other
            with pytest.raises(PermissionError):
                await original.get_merchant_info()
            with pytest.raises(PermissionError):
                await original.get("/orders")
            with pytest.raises(PermissionError):
                await original.post("/categories", json={"name": "Tea"})
        assert len(mock_http.calls) == 1 and not original._write_times
    finally:
        await runtime.close()


async def test_refresh_only_tenant_revoked_during_prompt_never_bootstraps(
    monkeypatch, tmp_path, mock_http
):
    from fastmcp.server.elicitation import AcceptedElicitation

    from clover_mcp import remote
    from clover_mcp.tools.inventory import create_category

    configure(monkeypatch, tmp_path)
    monkeypatch.delenv("CLOVER_TENANTS_JSON")
    monkeypatch.setenv("CLOVER_TENANT_HEADER", "x-user")
    monkeypatch.setenv("CLOVER_TRUST_IDENTITY_HEADER", "true")
    monkeypatch.setattr(remote, "_request_headers", lambda: {"x-user": "alice"})
    config = load_config()
    config.merchant_store.write_text(
        json.dumps(
            {
                "alice": {
                    "merchant_id": "MA",
                    "auth_mode": "oauth_refresh",
                    "refresh_token": "seed",
                    "oauth_client_id": "app",
                }
            }
        )
    )
    runtime = Runtime(config)

    class Revoke:
        async def elicit(self, *a, **kw):
            config.merchant_store.unlink()
            return AcceptedElicitation(data=None)

    try:
        client = runtime.client()
        with pytest.raises(PermissionError):
            await create_category(client, Revoke(), "Tea")
        with pytest.raises(PermissionError):
            await client.get("/orders")
        assert not mock_http.calls and not client._write_times
        assert not client._config.token_store.exists()
    finally:
        await runtime.close()
