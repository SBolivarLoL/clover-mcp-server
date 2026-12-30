"""The real MCP boundary must enforce approval before any mutation."""

import json
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult

from clover_mcp import server
from tests.conftest import TEST_MERCHANT_ID
from tests.contract.test_tool_annotations import WRITE_TOOLS

BASE = f"/v3/merchants/{TEST_MERCHANT_ID}"
WRITES = {
    "create_customer": {"first_name": "Test", "last_name": "Shopper", "email": "x@example.org"},
    "create_category": {"name": "Tea"},
    "create_item": {"name": "Latte", "price_cents": 100},
    "create_order": {"note": "Pickup"},
    "add_line_item": {"order_id": "O1", "item_id": "I"},
    "update_customer": {"customer_id": "C1", "first_name": "T"},
    "apply_order_discount": {"order_id": "O1", "percentage": 10},
    "set_item_price_cents": {
        "item_id": "I",
        "new_price_cents": 200,
        "expected_current_price_cents": 100,
    },
    "set_item_stock_quantity": {
        "item_id": "I",
        "new_quantity": 20,
        "expected_current_quantity": 10,
    },
    "update_item_name": {"item_id": "I", "new_name": "New Tea", "expected_current_name": "Tea"},
    "create_modifier_group": {"name": "Size"},
    "create_modifier": {"modifier_group_id": "G1", "name": "Large", "price_cents": 100},
    "create_tag": {"name": "Lunch"},
}


@pytest.fixture
def wire_server(monkeypatch, test_config, mock_http):
    # Startup probes have their own tests. All tool traffic must hit respx.
    monkeypatch.setattr(server, "check_permissions", AsyncMock())

    def wire(handler=None, **options):
        config = replace(test_config, **options)
        monkeypatch.setattr(server, "_BOOT_CONFIG", config)
        return Client(server.mcp, elicitation_handler=handler)

    return wire


async def test_all_writes_refused_before_reads_or_prompts_in_read_only(wire_server, mock_http):
    assert set(WRITES) == set(WRITE_TOOLS)
    prompts = []

    async def accept(message, *_):
        prompts.append(message)
        return ElicitResult(action="accept")

    async with wire_server(accept, read_only=True) as mcp:
        for name, args in WRITES.items():
            result = await mcp.call_tool(name, {**args, "confirm": True}, raise_on_error=False)
            assert result.is_error and "CLOVER_READ_ONLY" in result.content[0].text, name
        preview = await mcp.call_tool("create_category", {"name": "Tea", "dry_run": True})
        assert preview.structured_content["dry_run"]
    assert not prompts and not mock_http.calls


@pytest.mark.parametrize("strict", [False, True])
async def test_declining_any_prompt_never_writes(wire_server, mock_http, strict):
    prompts = []

    async def decline(message, *_):
        prompts.append(message)
        return ElicitResult(action="decline")

    mock_http.route(method="GET").mock(
        side_effect=lambda request: httpx.Response(
            200,
            json={
                "id": request.url.path.rsplit("/", 1)[-1],
                "name": "Tea",
                "price": 100,
                "quantity": 10,
                "elements": [],
                "state": "open",
            },
        )
    )
    async with wire_server(decline, require_elicitation=strict) as mcp:
        for name, args in WRITES.items():
            # In strict mode a caller-supplied true must still prompt.
            result = await mcp.call_tool(name, {**args, "confirm": strict})
            assert result.structured_content["how"] == "elicited_declined", name
    assert len(prompts) == len(WRITES)
    assert all(call.request.method == "GET" for call in mock_http.calls)


async def test_approved_price_change_is_checked_again_on_repetition(wire_server, mock_http):
    inventory = {
        "I": {"id": "I", "name": "Tea", "price": 100},
        "J": {"id": "J", "name": "Coffee", "price": 300},
    }

    async def accept(message, *_):
        assert "100" in message and "200" in message
        return ElicitResult(action="accept")

    def save(request):
        inventory["I"].update(json.loads(request.content))
        return httpx.Response(200, json=inventory["I"])

    mock_http.get(f"{BASE}/items/I").mock(
        side_effect=lambda _: httpx.Response(200, json=inventory["I"])
    )
    writes = mock_http.put(f"{BASE}/items/I").mock(side_effect=save)
    async with wire_server(accept, require_elicitation=True) as mcp:
        args = WRITES["set_item_price_cents"]
        result = await mcp.call_tool("set_item_price_cents", args)
        assert result.structured_content["item"]["price"] == 200
        repeat = await mcp.call_tool("set_item_price_cents", args)
        assert repeat.structured_content["reason"] == "optimistic_lock_mismatch"
        item = await mcp.call_tool("get_item", {"item_id": "I"})
        assert item.structured_content == {"id": "I", "name": "Tea", "price": 200}
    assert writes.call_count == 1
    assert inventory["J"] == {"id": "J", "name": "Coffee", "price": 300}


async def test_write_arguments_do_not_coerce_strings_or_numbers(wire_server, mock_http):
    async with wire_server() as mcp:
        for invalid in ("true", "yes", 1, "1"):
            result = await mcp.call_tool(
                "create_category", {"name": "Tea", "confirm": invalid}, raise_on_error=False
            )
            assert result.is_error
    assert not mock_http.calls


@pytest.mark.parametrize("change", ["expiry", "scope"])
async def test_approval_cannot_outlive_the_callers_grant(
    wire_server, mock_http, monkeypatch, change
):
    """All 13 tools must stop before even a post-approval duplicate lookup."""
    import time
    from types import SimpleNamespace

    from clover_mcp import remote

    token = SimpleNamespace()
    monkeypatch.setattr(remote, "_request_token", lambda: token)
    prompts = []

    async def approve(message, *_):
        prompts.append(message)
        if change == "expiry":
            token.expires_at = 0
        else:
            token.scopes = ["read"]
        return ElicitResult(action="accept")

    # Some tools need a GET to construct an approval. No request is allowed
    # after the prompt, including the reads that can reveal prices or contacts.
    def lookup(request):
        assert remote.request_authorized(config, write=True)
        return httpx.Response(
            200,
            json={
                "id": request.url.path.rsplit("/", 1)[-1],
                "name": "Tea",
                "price": 100,
                "quantity": 10,
                "elements": [],
                "state": "open",
            },
        )

    mock_http.route(method="GET").mock(side_effect=lookup)
    async with wire_server(approve, transport="http", require_elicitation=True) as mcp:
        config = server._BOOT_CONFIG
        for name, args in WRITES.items():
            token.expires_at = int(time.time()) + 60
            token.scopes = ["read", "clover:write"]
            result = await mcp.call_tool(name, args, raise_on_error=False)
            assert result.is_error and "clover:write" in result.content[0].text, name
    assert len(prompts) == len(WRITES)
    assert all(call.request.method == "GET" for call in mock_http.calls)
