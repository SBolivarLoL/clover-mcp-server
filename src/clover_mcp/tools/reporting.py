"""Tools: get_sales_summary, list_payments, list_refunds, list_credits,
get_sales_by_employee, get_tips_by_employee, get_sales_by_hour.

get_sales_summary/list_payments/list_refunds use 90-day windowing so arbitrary
date ranges work transparently. Payments are filtered to result=SUCCESS for
counts; voids and refunds are reported separately per the plan's Sales
Semantics spec. list_credits is a simple paginated listing (no date window —
mirrors list_item_groups/list_discounts). All require PAYMENTS_R except
get_top_items (ORDERS_R, in this module for its aggregation logic).

get_sales_by_employee/get_tips_by_employee/get_sales_by_hour are thin
aggregators over the same SUCCESS-payments window used by get_sales_summary —
they add grouping (by employee or by local hour) but reuse the same filter
and windowing pattern.
"""

from __future__ import annotations

import contextlib
import heapq
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from clover_mcp.client import CloverClient, gather_reads, page_elements
from clover_mcp.errors import CloverAPIError
from clover_mcp.formatting import format_money
from clover_mcp.shaping import project, shape_credit, shape_employee, shape_payment, shape_refund
from clover_mcp.windowing import date_bounds, date_to_ms, parse_date, split_window

if TYPE_CHECKING:
    from fastmcp import Context

_DEFAULT_LIMIT = 50
_CREDITS_MAX = 1000


async def _log(ctx: Context | None, message: str) -> None:
    """Best-effort progress log to the client — never fails the tool if the
    client doesn't support logging."""
    if ctx is None:
        return
    with contextlib.suppress(Exception):  # logging is optional; ignore unsupported/transport
        await ctx.info(message)


def _money(cents: int, currency: str) -> dict[str, Any]:
    return {"amount": cents, "formatted": format_money(cents, currency)}


def _cents(raw: dict[str, Any], field: str = "amount") -> int:
    value = raw.get(field)
    if value is None and field in ("tipAmount", "taxAmount"):
        return 0
    if type(value) is not int:
        raise ValueError(
            f"Missing or invalid {field} in Clover data. Refusing an unreliable total."
        )
    return value


async def _payment_rows(
    client: CloverClient, start_ms: int, end_ms: int, *, limit: int = 100
) -> AsyncIterator[dict[str, Any]]:
    filters = [f"createdTime>={start_ms}", f"createdTime<={end_ms}", "result=SUCCESS"]
    async for row in client.iterate("/payments", limit=limit, filter=filters):
        result = row.get("result")
        if not isinstance(result, str) or not result.strip():
            raise ValueError("Missing payment result. Cannot verify successful sales.")
        if not isinstance(row.get("voided", False), bool):
            raise ValueError("Invalid payment void status. Cannot verify successful sales.")
        if result == "SUCCESS" and not row.get("voided"):
            yield row


async def get_sales_summary(
    client: CloverClient,
    date_from: str | None = None,
    date_to: str | None = None,
    ctx: Context | None = None,
    *,
    refund_sample_limit: int = 0,
) -> dict[str, Any]:
    """Return an aggregated sales summary for the given date window.

    Defaults to today (UTC) when no dates are supplied. Uses 90-day chunking
    so multi-month or full-year queries work transparently.

    Rules applied:
    - Only result=SUCCESS payments are counted in payment_count and gross_sales.
    - Refunds come from the dedicated /refunds endpoint (Clover refunds are
      separate objects, not negative-amount payments). Voids are counted from
      voided payments. Both are tallied separately (refund_count/refund_amount,
      void_count) — never silently netted into payment_count.
    - net_sales = gross_sales - refund_amount.
    - Tips and taxes are broken out as their own line items.
    - Service charges are NOT reported separately: Clover exposes them on the
      order only as a percentage (no per-order computed amount), and the amount
      customers actually paid is already included in gross_sales via the payment
      totals. Breaking them out would require recomputing percentage × subtotal
      per order, which is out of scope for this summary.
    - Offline payments are included; a warning flag is set if any are present.
    - Currency is fetched from the merchant record — never defaulted to USD.

    Requires PAYMENTS_R (covers payments and refunds).
    This tool does NOT support payment capture, refund, or void actions.
    """
    d_from, d_to = date_bounds(date_from, date_to)

    currency = await client.merchant_currency()
    timezone = await client.merchant_timezone()

    gross_cents = 0
    tip_cents = 0
    tax_cents = 0
    payment_count = 0
    refund_count = 0
    void_count = 0
    refund_cents = 0
    has_offline = False
    by_tender: dict[str, int] = {}

    refund_sample: list[dict[str, Any]] = []
    chunks = split_window(d_from, d_to)

    async def payments() -> None:
        nonlocal gross_cents, tip_cents, tax_cents, payment_count, has_offline
        if len(chunks) > 1:
            await _log(ctx, f"Aggregating sales over {len(chunks)} 90-day windows…")
        for i, (start, end) in enumerate(chunks, 1):
            if len(chunks) > 1:
                await _log(ctx, f"Window {i}/{len(chunks)}: {start} → {end}")
            async for raw in _payment_rows(client, date_to_ms(start), date_to_ms(end, True)):
                amount = _cents(raw)
                gross_cents += amount
                tip_cents += _cents(raw, "tipAmount")
                tax_cents += _cents(raw, "taxAmount")
                payment_count += 1
                has_offline |= bool(raw.get("offline"))
                tender = raw.get("tender")
                label = (
                    (tender.get("label") or tender.get("id")) if isinstance(tender, dict) else None
                )
                if not isinstance(label, str) or not label:
                    label = "UNKNOWN"
                by_tender[label] = by_tender.get(label, 0) + amount

    async def voids() -> None:
        nonlocal void_count
        for start, end in chunks:
            filters = [
                f"createdTime>={date_to_ms(start)}",
                f"createdTime<={date_to_ms(end, True)}",
                "voided=true",
            ]
            async for raw in client.iterate("/payments", limit=100, filter=filters):
                # Clover can omit an optional flag on a filtered response.
                # Reject malformed flags instead of counting e.g. the string "false".
                voided = raw.get("voided", True)
                if not isinstance(voided, bool):
                    raise ValueError("Invalid payment void status. Cannot verify void count.")
                if voided:
                    void_count += 1

    async def refunds() -> None:
        nonlocal refund_count, refund_cents
        for start, end in chunks:
            filters = [f"createdTime>={date_to_ms(start)}", f"createdTime<={date_to_ms(end, True)}"]
            async for raw in client.iterate("/refunds", limit=100, filter=filters):
                refund_count += 1
                refund_cents += _cents(raw)
                if len(refund_sample) < refund_sample_limit:
                    refund_sample.append(shape_refund(raw))

    # Three independent streams. Each walks its own pages sequentially and only
    # holds one page. A failed stream cancels the others and no totals escape.
    await gather_reads(payments(), voids(), refunds())

    net_cents = gross_cents - refund_cents

    avg_ticket = (gross_cents // payment_count) if payment_count > 0 else 0

    by_tender_fmt = {label: _money(amount, currency) for label, amount in by_tender.items()}

    result: dict[str, Any] = {
        "window": {
            "from": d_from.isoformat(),
            "to": d_to.isoformat(),
            "timezone": timezone,
            "filter_timezone": "UTC",
        },
        "currency": currency,
        "gross_sales": _money(gross_cents, currency),
        "net_sales": _money(net_cents, currency),
        "tax_collected": _money(tax_cents, currency),
        "tips_collected": _money(tip_cents, currency),
        "refund_amount": _money(refund_cents, currency),
        "payment_count": payment_count,
        "refund_count": refund_count,
        "void_count": void_count,
        "average_ticket": _money(avg_ticket, currency),
        "by_tender": by_tender_fmt,
    }

    if refund_sample_limit:
        result["refund_sample"] = refund_sample
    if has_offline:
        result["note"] = "includes offline payments pending sync"

    return result


async def get_top_items(
    client: CloverClient,
    date_from: str | None = None,
    date_to: str | None = None,
    top_n: int = 10,
) -> dict[str, Any]:
    """Return the best-selling items in a date window, ranked by units sold.

    Aggregates line items across orders in the window (default: today, UTC),
    90-day chunked. Each line item counts as one unit and its `price` (cents) as
    revenue — Clover represents quantity via repeated line items, so per-unit
    weighted items (unitQty) are approximated as a single unit.

    Requires ORDERS_R.
    """
    if not 1 <= top_n <= 100:
        raise ValueError("top_n must be between 1 and 100")

    d_from, d_to = date_bounds(date_from, date_to)

    currency = await client.merchant_currency()

    # name -> [units, revenue_cents]
    tally: dict[str, list[int]] = {}
    for chunk_start, chunk_end in split_window(d_from, d_to):
        ts_from = date_to_ms(chunk_start, end_of_day=False)
        ts_to = date_to_ms(chunk_end, end_of_day=True)
        params: dict[str, Any] = {
            "filter": [f"createdTime>={ts_from}", f"createdTime<={ts_to}"],
        }
        async for order in client.iterate("/orders", limit=100, expand="lineItems", **params):
            if order.get("state") in ("open", "refunded", "voided", "cancelled"):
                continue
            line_items = order.get("lineItems", {"elements": []})
            if not isinstance(line_items, dict):
                raise ValueError("Invalid order line items. Cannot verify sales by item.")
            for li in page_elements(line_items):
                if li.get("refunded") or li.get("exchanged") or li.get("isRevenue") is False:
                    continue
                name = li.get("name")
                if not isinstance(name, str) or not name:
                    name = "(unnamed)"
                entry = tally.setdefault(name, [0, 0])
                entry[0] += 1
                entry[1] += _cents(li, "price")

    ranked = heapq.nlargest(top_n, tally.items(), key=lambda kv: (kv[1][0], kv[1][1]))
    items = [
        {"name": name, "units_sold": units, "revenue": _money(rev, currency)}
        for name, (units, rev) in ranked
    ]

    return {
        "window": {"from": d_from.isoformat(), "to": d_to.isoformat(), "filter_timezone": "UTC"},
        "currency": currency,
        "items": items,
        "count": len(items),
    }


async def list_payments(
    client: CloverClient,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = _DEFAULT_LIMIT,
    fields: list[str] | None = None,
) -> list[dict[str, Any]]:
    """List payments within an optional date window.

    Defaults to today (UTC) when no dates are supplied. Uses 90-day chunking
    so multi-month queries work transparently. Results are limited to `limit`
    total items (default 50, max 200). Only result=SUCCESS payments are
    returned; use get_sales_summary for void/refund counts.

    Allowlisted fields only — card transaction details are never included.
    `fields` further narrows each result to the named keys (cannot widen past
    the allowlist). This tool does NOT support payment capture, refund, or
    void actions.
    """
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")

    d_from, d_to = date_bounds(date_from, date_to)

    results: list[dict[str, Any]] = []

    for chunk_start, chunk_end in split_window(d_from, d_to):
        if len(results) >= limit:
            break
        ts_from = date_to_ms(chunk_start, end_of_day=False)
        ts_to = date_to_ms(chunk_end, end_of_day=True)

        chunk_limit = min(100, limit - len(results))
        async for raw in _payment_rows(client, ts_from, ts_to, limit=chunk_limit):
            results.append(shape_payment(raw))
            if len(results) >= limit:
                break

    return project(results, fields)


async def list_refunds(
    client: CloverClient,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = _DEFAULT_LIMIT,
) -> list[dict[str, Any]]:
    """List refunds within an optional date window.

    Defaults to today (UTC) when no dates are supplied. Uses 90-day chunking
    so multi-month queries work transparently. Results are limited to `limit`
    total items (default 50, max 200). Clover refunds are separate objects with
    a positive `amount` (cents) — not negative payments.

    Allowlisted fields only — card/transaction detail is never included.
    Requires PAYMENTS_R. This tool does NOT issue refunds.
    """
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")

    d_from, d_to = date_bounds(date_from, date_to)

    results: list[dict[str, Any]] = []

    for chunk_start, chunk_end in split_window(d_from, d_to):
        if len(results) >= limit:
            break
        ts_from = date_to_ms(chunk_start, end_of_day=False)
        ts_to = date_to_ms(chunk_end, end_of_day=True)

        params: dict[str, Any] = {
            "filter": [f"createdTime>={ts_from}", f"createdTime<={ts_to}"],
        }

        chunk_limit = min(100, limit - len(results))
        async for raw in client.iterate("/refunds", limit=chunk_limit, **params):
            results.append(shape_refund(raw))
            if len(results) >= limit:
                break

    return results


async def _employee_names(
    client: CloverClient, employee_ids: set[str]
) -> tuple[dict[str, str | None], str | None]:
    """Read only as much of the directory as needed to name the attributed sales."""
    pending = employee_ids - {"unassigned"}
    names: dict[str, str | None] = {}
    if not pending:
        return names, None
    try:
        async for raw in client.iterate("/employees", limit=100):
            employee = shape_employee(raw)
            key = employee.get("id")
            if isinstance(key, str) and key in pending:
                names[key] = employee.get("name")
                pending.remove(key)
                if not pending:
                    break
    except CloverAPIError as exc:
        if exc.status_code == 403:
            return names, "employee names unavailable (EMPLOYEES_R not granted)"
        raise
    return names, None


async def _group_by_employee(
    payments: AsyncIterator[dict[str, Any]], amount_key: str
) -> dict[str, tuple[int, int]]:
    """Group raw payments by employee.id, summing `amount_key` per group.

    Returns {employee_id: (total_cents, payment_count)}; unattributed payments
    are grouped under "unassigned".
    """
    groups: dict[str, list[int]] = {}
    async for raw in payments:
        employee = raw.get("employee")
        employee_id = employee.get("id") if isinstance(employee, dict) else None
        key = employee_id if isinstance(employee_id, str) and employee_id else "unassigned"
        entry = groups.setdefault(key, [0, 0])
        entry[0] += _cents(raw, amount_key)
        entry[1] += 1
    return {key: (total, count) for key, (total, count) in groups.items()}


async def _success_payments(
    client: CloverClient, d_from: date, d_to: date
) -> AsyncIterator[dict[str, Any]]:
    """Stream successful payments across windows without retaining earlier pages."""
    for chunk_start, chunk_end in split_window(d_from, d_to):
        ts_from = date_to_ms(chunk_start, end_of_day=False)
        ts_to = date_to_ms(chunk_end, end_of_day=True)
        async for raw in _payment_rows(client, ts_from, ts_to):
            yield raw


async def get_sales_by_employee(
    client: CloverClient,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Return gross sales grouped by employee for the given date window.

    Defaults to today (UTC); 90-day chunked. Only result=SUCCESS payments are
    counted; payments with no employee attribution are grouped as "unassigned".
    Employee names are best-effort (requires EMPLOYEES_R) — if unavailable,
    only IDs are returned and a note explains why.

    Requires PAYMENTS_R.
    """
    d_from, d_to = date_bounds(date_from, date_to)

    currency = await client.merchant_currency()
    timezone = await client.merchant_timezone()

    grouped = await _group_by_employee(_success_payments(client, d_from, d_to), "amount")
    names, note = await _employee_names(client, set(grouped))

    ranked = sorted(grouped.items(), key=lambda kv: kv[1][0], reverse=True)
    by_employee = [
        {
            "employee_id": employee_id,
            "employee_name": names.get(employee_id),
            "gross_sales": _money(total, currency),
            "payment_count": count,
        }
        for employee_id, (total, count) in ranked
    ]

    result: dict[str, Any] = {
        "window": {
            "from": d_from.isoformat(),
            "to": d_to.isoformat(),
            "timezone": timezone,
            "filter_timezone": "UTC",
        },
        "currency": currency,
        "by_employee": by_employee,
        "payment_count": sum(count for _, count in grouped.values()),
    }
    if note:
        result["note"] = note
    return result


async def get_tips_by_employee(
    client: CloverClient,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """Return a tip-out sheet: tips collected grouped by employee.

    Defaults to today (UTC); 90-day chunked. Only result=SUCCESS payments are
    counted; payments with no employee attribution are grouped as "unassigned".
    Employee names are best-effort (requires EMPLOYEES_R) — if unavailable,
    only IDs are returned and a note explains why.

    Requires PAYMENTS_R.
    """
    d_from, d_to = date_bounds(date_from, date_to)

    currency = await client.merchant_currency()
    timezone = await client.merchant_timezone()

    grouped = await _group_by_employee(_success_payments(client, d_from, d_to), "tipAmount")
    names, note = await _employee_names(client, set(grouped))

    ranked = sorted(grouped.items(), key=lambda kv: kv[1][0], reverse=True)
    by_employee = [
        {
            "employee_id": employee_id,
            "employee_name": names.get(employee_id),
            "tips": _money(total, currency),
            "payment_count": count,
        }
        for employee_id, (total, count) in ranked
    ]
    total_tips = sum(total for total, _count in grouped.values())

    result: dict[str, Any] = {
        "window": {
            "from": d_from.isoformat(),
            "to": d_to.isoformat(),
            "timezone": timezone,
            "filter_timezone": "UTC",
        },
        "currency": currency,
        "by_employee": by_employee,
        "total_tips": _money(total_tips, currency),
        "payment_count": sum(count for _, count in grouped.values()),
    }
    if note:
        result["note"] = note
    return result


async def get_sales_by_hour(
    client: CloverClient,
    date: str | None = None,
) -> dict[str, Any]:
    """Return gross sales bucketed by local hour-of-day for a single day.

    Defaults to the merchant’s local day. Only result=SUCCESS payments are counted. Hours
    are bucketed in the merchant's local timezone; if the merchant timezone is
    missing or invalid, buckets fall back to UTC and a note is added. Only
    hours with at least one payment are included.

    Requires PAYMENTS_R.
    """
    requested = parse_date(date, "date") if date is not None else None
    currency = await client.merchant_currency()
    tz_name = (await client.get_merchant_info()).get("timezone")
    note: str | None = None
    tz: tzinfo
    try:
        if not isinstance(tz_name, str) or not tz_name:
            raise ValueError("missing timezone")
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = UTC
        note = "merchant timezone unavailable — hour buckets are in UTC"

    # Construct successive *local* midnights. The UTC interval can have 23 or
    # 25 hours. Take one millisecond off the exclusive end for Clover's <= filter.
    d = requested or datetime.now(tz).date()
    if (d.year, d.month, d.day) in ((1, 1, 1), (9999, 12, 31)):
        raise ValueError("Use a date whose local day fits within the supported UTC range.")
    start = datetime.combine(d, time.min, tz)
    start_ms = int(start.timestamp()) * 1000
    end_ms = int((start + timedelta(days=1)).timestamp()) * 1000 - 1
    buckets: dict[int, list[int]] = {}
    async for raw in _payment_rows(client, start_ms, end_ms):
        created_ms = raw.get("createdTime")
        if type(created_ms) is not int:
            raise ValueError("Missing or invalid payment time. Cannot calculate hourly sales.")
        local_dt = datetime.fromtimestamp(created_ms / 1000, tz=tz)
        if local_dt.date() != d:
            continue
        entry = buckets.setdefault(local_dt.hour, [0, 0])
        entry[0] += _cents(raw)
        entry[1] += 1

    by_hour = [
        {"hour": hour, "gross_sales": _money(total, currency), "payment_count": count}
        for hour, (total, count) in sorted(buckets.items())
    ]

    result: dict[str, Any] = {
        "date": d.isoformat(),
        "timezone": tz_name if not note else "UTC",
        "currency": currency,
        "by_hour": by_hour,
    }
    if note:
        result["note"] = note
    return result


async def list_credits(client: CloverClient) -> dict[str, Any]:
    """Return the merchant's credits (store/account-credit adjustments, up to 1000).

    Sandbox-verified 2026-07-05: `GET /credits` returns 200 with a standard
    paginated `{elements:[],href}` container; the sandbox has no credits
    provisioned so the element shape is UNVERIFIED (same situation as
    list_item_groups/list_discounts before them). Shaped conservatively via
    shape_credit — revisit the allowlist once a live credit exists to audit.

    Requires PAYMENTS_R.
    """
    credits_list: list[dict[str, Any]] = []
    async for el in client.iterate("/credits", limit=100):
        credits_list.append(shape_credit(el))
        if len(credits_list) >= _CREDITS_MAX:
            break
    return {"credits": credits_list, "count": len(credits_list)}
