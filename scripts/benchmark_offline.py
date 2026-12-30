"""Repeatable synthetic latency check. Does not load .env or contact Clover.

Run with an installed checkout: python scripts/benchmark_offline.py
The fixed delay models a round trip. Only compare paired runs on the same
machine and Python environment. These numbers are not production timings.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from clover_mcp.client import CloverClient
from clover_mcp.config import Config
from clover_mcp.tools.employees import list_active_shifts
from clover_mcp.tools.reporting import get_sales_by_hour, get_sales_summary

BASE = "/v3/merchants/FIXTURE"
DAY = "2024-01-15"
_START = int(datetime.fromisoformat(DAY).replace(tzinfo=UTC).timestamp() * 1000)
# One fixed ledger from the prior UTC midnight through the following day.
_SALES = tuple(range(_START - 86_400_000, _START + 172_800_000, 180_000))
_EMPLOYEES = [{"id": f"E{i}", "name": f"Employee {i}"} for i in range(25)]
_SHIFTS = [
    {
        "id": f"{employee['id']}-{out}",
        "employee": {"id": employee["id"]},
        "inTime": 1,
        "outTime": out,
    }
    for employee in _EMPLOYEES
    for out in (0, 2)
]
ROUNDS = 5
DELAY = 0.010


async def measure(case: str) -> dict[str, Any]:
    requests = 0
    active = 0
    peak = 0
    stalls: list[float] = []
    last_response = time.perf_counter()

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests, active, peak, last_response
        assert request.method == "GET" and request.url.path.startswith(BASE)
        path = request.url.path.removeprefix(BASE)
        params = request.url.params
        filters = params.get_list("filter")
        requests += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(DELAY)
        active -= 1
        now = time.perf_counter()
        stalls.append(now - last_response)
        last_response = now
        if not path:
            return httpx.Response(
                200, json={"defaultCurrency": "USD", "timezone": "America/New_York"}
            )
        rows = []
        if path == "/employees":
            rows = _EMPLOYEES
        elif path == "/shifts":
            rows = _SHIFTS
        elif path.endswith("/shifts"):
            rows = [row for row in _SHIFTS if row["employee"]["id"] == path.split("/")[2]]
        elif path == "/payments" and "result=SUCCESS" in filters:
            start, end = (int(f.split("=")[1]) for f in filters[:2])
            rows = [
                {"createdTime": ts, "amount": 100, "result": "SUCCESS"}
                for ts in _SALES
                if start <= ts <= end
            ]
        elif path not in ("/payments", "/refunds"):
            raise AssertionError(path)
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 100))
        return httpx.Response(200, json={"elements": rows[offset : offset + limit]})

    config = Config("FIXTURE", "synthetic", "na", True, "token", "", "", "", Path("unused"))
    async with CloverClient(config) as client:
        await client._http.aclose()
        client._http = httpx.AsyncClient(
            base_url=config.base_url, transport=httpx.MockTransport(respond)
        )
        start = last_response = time.perf_counter()
        if case == "metadata":
            results = await asyncio.gather(*(client.merchant_currency() for _ in range(20)))
            assert results == ["USD"] * 20
        elif case == "shifts":
            result = await list_active_shifts(client)
            assert [
                (row["id"], row["employee_id"], row["employee_name"]) for row in result["shifts"]
            ] == [(f"E{i}-0", f"E{i}", f"Employee {i}") for i in range(25)]
        elif case == "hourly":
            result = await get_sales_by_hour(client, DAY)
            assert [row["gross_sales"]["amount"] for row in result["by_hour"]] == [2000] * 24
        elif case == "summary":
            result = await get_sales_summary(client, DAY, DAY)
            assert result["gross_sales"]["amount"] == 48_000
            assert result["payment_count"] == 480
        else:
            raise ValueError(case)
        end = time.perf_counter()
    assert active == 0 and peak <= 5
    return {
        "requests": requests,
        "peak_in_flight": peak,
        "first_response_ms": stalls[0] * 1000,
        "longest_gap_ms": max(stalls) * 1000,
        "result_ms": (end - start) * 1000,
    }


async def main() -> None:
    for case in ("metadata", "shifts", "hourly", "summary"):
        samples = [await measure(case) for _ in range(ROUNDS)]
        medians = {
            key: round(statistics.median(row[key] for row in samples), 2) for key in samples[0]
        }
        print(json.dumps({"case": case, "runs": ROUNDS, **medians}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
