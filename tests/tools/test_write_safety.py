"""Synthetic requests verifying mutations, repeated calls and unchanged neighbors."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from clover_mcp.tools.inventory import (
    create_tag,
    get_item,
    list_items,
    set_item_price_cents,
    set_item_stock_quantity,
)
from clover_mcp.tools.orders import apply_order_discount
from tests.conftest import TEST_MERCHANT_ID

BASE = f"/v3/merchants/{TEST_MERCHANT_ID}"


async def test_racing_price_changes_recheck_after_approval(client, mock_http):
    records = {
        "A": {"id": "A", "name": "Tea", "price": 100},
        "B": {"id": "B", "name": "Cake", "price": 200},
    }

    async def save(request):
        await asyncio.sleep(0)
        records["A"].update(json.loads(request.content))
        return httpx.Response(200, json=records["A"])

    mock_http.get(BASE + "/items/A").mock(
        side_effect=lambda _: httpx.Response(200, json=records["A"])
    )
    writes = mock_http.put(BASE + "/items/A").mock(side_effect=save)
    results = await asyncio.gather(
        *(set_item_price_cents(client, "A", amount, 100, confirm=True) for amount in (150, 175))
    )
    assert [r.get("reason") for r in results] == [None, "optimistic_lock_mismatch"]
    assert writes.call_count == 1
    assert (await get_item(client, "A"))["price"] == 150
    assert records["B"] == {"id": "B", "name": "Cake", "price": 200}


async def test_stock_acknowledgment_survives_detail_read_failure(client, mock_http):
    mock_http.get(BASE + "/item_stocks/A").respond(200, json={"quantity": 20.0})
    writes = mock_http.put(BASE + "/item_stocks/A").respond(204)
    mock_http.get(BASE + "/items/A").respond(403, json={"message": "private"})
    result = await set_item_stock_quantity(client, "A", 12, 20, confirm=True)
    assert result["ok"] and result["item"] == {"id": "A", "stock_quantity": 12}
    assert "accepted" in result["note"] and "private" not in str(result)
    assert writes.call_count == 1


async def test_malformed_stock_value_is_never_echoed(client, mock_http):
    mock_http.get(BASE + "/item_stocks/A").respond(200, json={"quantity": {"private": "secret"}})
    result = await set_item_stock_quantity(client, "A", 12, 20, confirm=True)
    assert result["reason"] == "optimistic_lock_mismatch"
    assert "secret" not in str(result) and result["actual"] is None


async def test_wrong_record_and_closed_order_are_never_modified(client, mock_http):
    mock_http.get(BASE + "/items/A").respond(200, json={"id": "B", "name": "Cake", "price": 200})
    with pytest.raises(ValueError, match="different item"):
        await set_item_price_cents(client, "A", 220, 200, confirm=True)
    mock_http.get(BASE + "/orders/O").respond(200, json={"id": "O", "state": "paid"})
    result = await apply_order_discount(client, None, "O", percentage=20, confirm=True)
    assert result["reason"] == "order_not_open"
    assert all(c.request.method == "GET" for c in mock_http.calls)


@pytest.mark.parametrize("amount", [125, -125])
async def test_catalogue_discovers_later_pages_and_sends_negative_cents(client, mock_http, amount):
    mock_http.get(BASE + "/orders/O").respond(200, json={"id": "O", "state": "open"})
    pages = mock_http.get(BASE + "/discounts").mock(
        side_effect=[
            httpx.Response(200, json={"elements": [{"id": f"D{i}"} for i in range(100)]}),
            httpx.Response(
                200, json={"elements": [{"id": "MATCH", "name": "Tea", "amount": amount}]}
            ),
        ]
    )
    write = mock_http.post(BASE + "/orders/O/discounts").respond(
        200, json={"id": "D", "amount": -125}
    )
    result = await apply_order_discount(
        client, None, "O", catalogue_discount_id="MATCH", confirm=True
    )
    assert pages.calls.last.request.url.params["offset"] == "100"
    assert write.call_count == 1
    assert json.loads(write.calls.last.request.content) == {
        "discount": {"id": "MATCH"},
        "name": "Tea",
        "amount": -125,
    }
    assert result["discount"]["amount"] == -125


@pytest.mark.parametrize(
    "data",
    [
        {"amount": 0},
        {"amount": True},
        {"percentage": 101},
        {"percentage": 5, "amount": 30},
        {"percentage": 10.5},
        {"amount": -100_000_001},
    ],
)
async def test_invalid_catalogue_discounts_are_refused(client, mock_http, data):
    mock_http.get(BASE + "/orders/O").respond(200, json={"id": "O", "state": "open"})
    mock_http.get(BASE + "/discounts").respond(200, json={"elements": [{"id": "D", **data}]})
    result = await apply_order_discount(client, None, "O", catalogue_discount_id="D", confirm=True)
    assert result["reason"] == "invalid_catalogue_discount"
    assert all(c.request.method == "GET" for c in mock_http.calls)


async def test_duplicate_guard_checks_beyond_the_display_limit(client, mock_http):
    def response(request):
        offset = int(request.url.params["offset"])
        rows = [{"id": f"T{i}", "name": str(i)} for i in range(offset, offset + 100)]
        if offset == 1000:
            rows = [{"id": "LAST", "name": "  tEA ", "other": "private"}]
        return httpx.Response(200, json={"elements": rows})

    pages = mock_http.get(BASE + "/tags").mock(side_effect=response)
    result = await create_tag(client, None, "Tea", confirm=True)
    assert result["reason"] == "duplicate"
    assert pages.call_count == 11
    assert result["existing_tag"] == {"id": "LAST", "name": "  tEA "}


async def test_combined_inventory_filters_remain_separate(client, mock_http):
    page = mock_http.get(BASE + "/items").respond(200, json={"elements": []})
    await list_items(client, query="Tea & Cake", category_id="C")
    assert page.calls.last.request.url.params.get_list("filter") == [
        "name=Tea & Cake",
        "categoryId=C",
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"state": "paid"},
        {"discounts": {"elements": [{"name": "Another", "percentage": 20}]}},
        {"lineItems": {"elements": [{"id": "L2", "name": "Other", "price": 500}]}},
    ],
)
async def test_discount_is_bound_to_the_previewed_order(client, mock_http, change):
    from tests.tools.test_writes import AcceptCtx

    before = {
        "id": "O",
        "state": "open",
        "lineItems": {"elements": [{"id": "L1", "name": "Tea", "price": 500}]},
    }
    mock_http.get(BASE + "/orders/O").mock(
        side_effect=[
            httpx.Response(200, json=before),
            httpx.Response(200, json={**before, **change}),
        ]
    )
    ctx = AcceptCtx()
    result = await apply_order_discount(client, ctx, "O", percentage=10)
    assert "10%" in ctx.last_message and "500 cents" in ctx.last_message
    assert result["reason"] == "order_changed"
    assert [call.request.method for call in mock_http.calls] == ["GET", "GET"]


async def test_discount_catalogue_change_during_approval_is_refused(client, mock_http):
    from tests.tools.test_writes import AcceptCtx

    mock_http.get(BASE + "/orders/O").respond(200, json={"id": "O", "state": "open"})
    mock_http.get(BASE + "/discounts").mock(
        side_effect=[
            httpx.Response(200, json={"elements": [{"id": "D", "percentage": value}]})
            for value in (5, 50)
        ]
    )
    result = await apply_order_discount(client, AcceptCtx(), "O", catalogue_discount_id="D")
    assert result["reason"] == "catalogue_discount_changed"
    assert all(call.request.method == "GET" for call in mock_http.calls)


@pytest.mark.parametrize("record", [{"id": "O"}, {"id": "O", "state": "unknown"}])
async def test_unverified_open_state_cannot_be_discounted(client, mock_http, record):
    mock_http.get(BASE + "/orders/O").respond(200, json=record)
    result = await apply_order_discount(client, None, "O", percentage=10, confirm=True)
    assert result["reason"] == "order_not_open" and len(mock_http.calls) == 1


async def test_concurrent_approvals_cannot_silently_stack_discounts(client, mock_http):
    from fastmcp.server.elicitation import AcceptedElicitation

    from clover_mcp.tools.orders import get_order

    records = {
        key: {"id": key, "state": "open", "discounts": {"elements": []}}
        for key in ("O", "neighbor")
    }
    ready = asyncio.Barrier(2)

    class ApproveTogether:
        async def elicit(self, *args, **kwargs):
            await asyncio.wait_for(ready.wait(), timeout=2)
            return AcceptedElicitation(data=None)

    async def save(request):
        await asyncio.sleep(0)  # allow competing tasks to attempt a second write
        data = {"id": "D", **json.loads(request.content)}
        records["O"]["discounts"]["elements"].append(data)
        return httpx.Response(200, json=data)

    mock_http.route(method="GET").mock(
        side_effect=lambda r: httpx.Response(200, json=records[r.url.path.split("/")[-1]])
    )
    post = mock_http.post(BASE + "/orders/O/discounts").mock(side_effect=save)
    outcomes = await asyncio.gather(
        *(apply_order_discount(client, ApproveTogether(), "O", percentage=10) for _ in range(2))
    )
    assert sum(result["ok"] for result in outcomes) == 1
    assert [r.get("reason") for r in outcomes if not r["ok"]] == ["order_changed"]
    assert post.call_count == 1
    assert (await get_order(client, "O"))["discounts"] == [{"percentage": 10}]
    assert (await get_order(client, "neighbor"))["discounts"] == []
