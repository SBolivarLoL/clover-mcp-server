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


async def test_http_write_scope_checked_on_every_call_including_cached_clients(
    monkeypatch,
    tmp_path,
    mock_http,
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
    app = hosted.http_app(path="/mcp", stateless_http=True, json_response=True)
    target = mock_http.post("/v3/merchants/MA/categories").respond(
        200, json={"id": "C1", "name": "Tea"}
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client,
    ):
        metadata = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert set(metadata["scopes_supported"]) == {"pos", "catalog:edit"}

        async def call(scopes, **args):
            token = pair.create_token(
                subject="alice", issuer=ISSUER, audience=ORIGIN + "/mcp", scopes=["pos", *scopes]
            )
            payload = {
                **REQUEST,
                "params": {
                    "name": "create_category",
                    "arguments": {
                        "name": "Tea",
                        "confirm": True,
                        **args,
                    },
                },
            }
            res = await client.post(
                "/mcp", json=payload, headers={**HEADERS, "Authorization": "Bearer " + token}
            )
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
