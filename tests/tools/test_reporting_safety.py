"""Regression coverage for accuracy, pagination and concurrency on synthetic data."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from clover_mcp.client import MAX_CONCURRENT_REQUESTS, CloverClient
from clover_mcp.formatting import format_money
from clover_mcp.tools.ai import detect_sales_anomalies
from clover_mcp.tools.employees import list_active_shifts
from clover_mcp.tools.reporting import (
    get_sales_by_employee,
    get_sales_by_hour,
    get_sales_summary,
    get_top_items,
)
from clover_mcp.windowing import date_to_ms, split_window
from tests.conftest import TEST_MERCHANT_ID

BASE = f"/v3/merchants/{TEST_MERCHANT_ID}"
MERCHANT = {"timezone": "America/New_York", "defaultCurrency": "USD"}


def test_exact_cents_and_calendar_bounds():
    assert format_money(9_007_199_254_740_993, "USD") == "$90,071,992,547,409.93"
    assert format_money(-1, "USD") == "$-0.01"
    assert date_to_ms(date(1969, 12, 31), True) == -1
    assert split_window(date.max, date.max) == [(date.max, date.max)]
    with pytest.raises(ValueError, match="positive"):
        split_window(date.min, date.max, 0)


@pytest.mark.parametrize(
    "start,end",
    [
        ("20240101", "2024-01-01"),
        ("", "2024-01-01"),
        ("2024-02-30", "2024-03-01"),
        ("0001-01-01", "9999-12-31"),
    ],
)
async def test_bad_windows_fail_before_io(client, mock_http, start, end):
    with pytest.raises(ValueError):
        await get_sales_summary(client, start, end)
    assert not mock_http.calls


@pytest.mark.parametrize(
    "day,utc_start,hours",
    [
        ("2024-03-10", 5, 23),
        ("2024-11-03", 4, 25),
    ],
)
async def test_local_midnight_to_midnight_over_dst(client, mock_http, day, utc_start, hours):
    start = int(datetime.fromisoformat(day).replace(hour=utc_start, tzinfo=UTC).timestamp()) * 1000
    stop = start + hours * 3_600_000
    mock_http.get(BASE).respond(200, json=MERCHANT)
    # Also return adjacent-day records to test defense against an ignored filter.
    route = mock_http.get(BASE + "/payments").respond(
        200,
        json={
            "elements": [
                {"result": "SUCCESS", "amount": 100, "createdTime": ts}
                for ts in [start - 1, *range(start, stop, 3_600_000), stop]
            ]
        },
    )
    result = await get_sales_by_hour(client, day)
    assert route.calls.last.request.url.params.get_list("filter") == [
        f"createdTime>={start}",
        f"createdTime<={stop - 1}",
        "result=SUCCESS",
    ]
    counts = {row["hour"]: row["payment_count"] for row in result["by_hour"]}
    assert sum(counts.values()) == hours
    assert counts[1] == 2 if hours == 25 else 2 not in counts


async def test_summary_refunds_are_counted_once_beyond_sample(client, mock_http):
    mock_http.get(BASE).respond(200, json=MERCHANT)
    mock_http.get(BASE + "/payments").respond(
        200,
        json={
            "elements": [
                {"result": "SUCCESS", "amount": 10_000, "tipAmount": None},
                {"result": "SUCCESS", "amount": 500, "voided": True},
                {"result": "FAIL", "amount": 999, "voided": False},
            ]
        },
    )
    refunds = mock_http.get(BASE + "/refunds").respond(
        200, json={"elements": [{"id": f"R{i}", "amount": 10} for i in range(75)]}
    )
    ctx = SimpleNamespace(sample=AsyncMock(return_value=SimpleNamespace(text="Report")))
    result = await detect_sales_anomalies(client, ctx, "2024-07-01", "2024-07-01")
    data = result["data"]
    summary = data["sales_summary"]
    assert data["refund_count"] == summary["refund_count"] == 75
    assert len(data["refunds"]) == 40
    assert refunds.call_count == 1
    assert summary["payment_count"] == 1
    assert summary["net_sales"]["amount"] == 9250
    assert summary["tips_collected"]["amount"] == 0


async def test_top_items_skip_ineligible_lines_and_orders(client, mock_http):
    mock_http.get(BASE).respond(200, json=MERCHANT)
    mock_http.get(BASE + "/orders").respond(
        200,
        json={
            "elements": [
                {
                    "state": state,
                    "lineItems": {
                        "elements": [
                            {"name": "Coffee", "price": 300},
                            {"name": "Tea", "price": 100, "refunded": True},
                            {"name": "Cake", "price": 200, "exchanged": True},
                            {"name": "Deposit", "price": 100, "isRevenue": False},
                        ]
                    },
                }
                for state in ["paid", "open", "refunded"]
            ]
        },
    )
    result = await get_top_items(client)
    assert [(row["name"], row["units_sold"]) for row in result["items"]] == [("Coffee", 1)]


async def test_employee_names_found_after_first_page(client, mock_http):
    mock_http.get(BASE).respond(200, json=MERCHANT)
    mock_http.get(BASE + "/payments").respond(
        200, json={"elements": [{"result": "SUCCESS", "employee": {"id": "E101"}, "amount": 100}]}
    )
    pages = mock_http.get(BASE + "/employees").mock(
        side_effect=[
            httpx.Response(200, json={"elements": [{"id": f"E{i}"} for i in range(100)]}),
            httpx.Response(200, json={"elements": [{"id": "E101", "name": "Ali"}]}),
        ]
    )
    result = await get_sales_by_employee(client)
    assert pages.calls.last.request.url.params["offset"] == "100"
    assert result["by_employee"][0]["employee_name"] == "Ali"


async def test_report_error_cancels_and_drains_other_pages(client, monkeypatch):
    client._merchant_cache = MERCHANT
    ready = asyncio.Event()
    waiting = set()

    async def rows(path, **params):
        label = params["filter"][-1]
        if label == "result=SUCCESS":
            await ready.wait()
            yield {"result": "SUCCESS", "amount": 1.5}
        else:
            waiting.add(label)
            if len(waiting) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                waiting.remove(label)

    monkeypatch.setattr(client, "iterate", rows)
    async with asyncio.timeout(2):
        with pytest.raises(ValueError, match="unreliable total"):
            await get_sales_summary(client)
    assert ready.is_set() and not waiting


async def test_shift_batches_are_bounded_and_keep_directory_order(client, monkeypatch):
    peak = active = 0
    ready = asyncio.Event()
    employee_ids = [f"E{i}" for i in range(13)]

    async def rows(path, **params):
        nonlocal peak, active
        if path == "/employees":
            for employee_id in employee_ids:
                yield {"id": employee_id}
            return
        employee_id = path.split("/")[2]
        active += 1
        peak = max(active, peak)
        if active == MAX_CONCURRENT_REQUESTS:
            ready.set()
        await ready.wait()
        yield {"id": employee_id, "outTime": 0}
        yield {"id": "closed", "outTime": 1}
        active -= 1

    monkeypatch.setattr(client, "iterate", rows)
    async with asyncio.timeout(2):
        result = await list_active_shifts(client)
    assert peak == MAX_CONCURRENT_REQUESTS and active == 0
    assert [row["employee_id"] for row in result["shifts"]] == employee_ids


async def test_concurrent_cold_metadata_reads_share_one_request(client: CloverClient, mock_http):
    async def reply(request):
        await asyncio.sleep(0)
        return httpx.Response(200, json=MERCHANT)

    route = mock_http.get(BASE).mock(side_effect=reply)
    assert await asyncio.gather(*(client.merchant_currency() for _ in range(20))) == ["USD"] * 20
    assert route.call_count == 1
