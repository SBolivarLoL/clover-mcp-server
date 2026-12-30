"""Tools: list_orders, get_order, list_open_orders.

Clover orders support a `state` filter (open, paid, etc.) and time-range
filtering via ms-epoch `createdTime`. All list tools use 90-day windowing.
get_order expands lineItems and payments but never customers.cards.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from clover_mcp.client import CloverClient, page_elements
from clover_mcp.confirm import confirm_write, confirmation_required
from clover_mcp.shaping import (
    _shape_line_item,
    project,
    shape_discount,
    shape_order,
    shape_order_discount,
)
from clover_mcp.validation import validate_id
from clover_mcp.windowing import date_bounds, date_to_ms, split_window

if TYPE_CHECKING:
    from fastmcp import Context

_DEFAULT_LIMIT = 50

# States documented in the Clover API
_VALID_STATES = frozenset({"open", "paid", "refunded", "partially_refunded"})


async def list_orders(
    client: CloverClient,
    date_from: str | None = None,
    date_to: str | None = None,
    state: str | None = None,
    limit: int = _DEFAULT_LIMIT,
    fields: list[str] | None = None,
) -> list[dict[str, Any]]:
    """List orders within an optional date window and/or state filter.

    Defaults to today (UTC) when no dates are supplied. Uses 90-day chunking
    so multi-month queries work transparently. Results are capped at `limit`
    total items (default 50, max 200).

    `state` must be one of: open, paid, refunded, partially_refunded.
    Leave empty to return all states.

    Allowlisted projection is applied — customer card data is never included.
    `fields` further narrows each result to the named keys (cannot widen past
    the allowlist). This tool is read-only and does NOT modify any order state.
    """
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200")

    if state is not None and state not in _VALID_STATES:
        raise ValueError(f"state must be one of {sorted(_VALID_STATES)}, got {state!r}")

    d_from, d_to = date_bounds(date_from, date_to)

    results: list[dict[str, Any]] = []

    for chunk_start, chunk_end in split_window(d_from, d_to):
        if len(results) >= limit:
            break
        ts_from = date_to_ms(chunk_start, end_of_day=False)
        ts_to = date_to_ms(chunk_end, end_of_day=True)

        filters = [
            f"createdTime>={ts_from}",
            f"createdTime<={ts_to}",
        ]
        if state is not None:
            filters.append(f"state={state}")

        params: dict[str, Any] = {"filter": filters}
        chunk_limit = min(100, limit - len(results))

        async for raw in client.iterate("/orders", limit=chunk_limit, **params):
            results.append(shape_order(raw))
            if len(results) >= limit:
                break

    return project(results, fields)


async def get_order(
    client: CloverClient,
    order_id: str,
) -> dict[str, Any]:
    """Fetch a single order by ID, including line items, payments, and discounts.

    Expands lineItems (with their modifications + discounts), payments, and
    order-level discounts. Customer card data is never expanded. Returns a 404
    error if the order_id does not exist.

    This tool is read-only and does NOT modify any order state.
    """
    validate_id(order_id, "order_id")

    raw = await client.get(
        f"/orders/{order_id}",
        expand="lineItems.modifications,lineItems.discounts,payments,discounts",
    )
    if raw.get("id") != order_id:
        raise ValueError("Clover returned a different order than requested.")
    # Never allow a malformed expansion to look like an empty order preview.
    for field in ("lineItems", "discounts", "payments"):
        if field in raw:
            if not isinstance(raw[field], dict):
                raise ValueError("Invalid order detail. Cannot verify the order.")
            page_elements(raw[field])
    return shape_order(raw)


async def list_open_orders(
    client: CloverClient,
) -> list[dict[str, Any]]:
    """Return all currently open orders for this merchant.

    Convenience wrapper around list_orders(state='open') with no date filter.
    Returns up to 200 open orders; open order counts above 200 are unusual
    in a healthy POS environment.

    Allowlisted projection is applied — customer card data is never included.
    This tool is read-only and does NOT modify any order state.
    """
    # No date filter — scan all open orders regardless of age
    params: dict[str, Any] = {"filter": ["state=open"]}
    results: list[dict[str, Any]] = []

    async for raw in client.iterate("/orders", limit=100, **params):
        results.append(shape_order(raw))
        if len(results) >= 200:
            break

    return results


# ── Write tools ───────────────────────────────────────────────────────────────


async def create_order(
    client: CloverClient,
    ctx: Context | None,
    note: str | None = None,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Create a new open order (no line items yet).

    Previews on dry_run, then asks for confirmation (MCP elicitation, or
    confirm=True) before POSTing. Add items with add_line_item. Requires ORDERS_W.
    Does NOT take payment — this server never captures payments.
    """
    client.check_write_allowed("POST", "/orders", dry_run=dry_run)
    body: dict[str, Any] = {}
    if note and note.strip():
        body["note"] = note.strip()

    if dry_run:
        return {"ok": True, "dry_run": True, "would_post_path": "/orders", "would_post_body": body}

    approved, how = await confirm_write(
        client,
        ctx,
        f"Create a new open order with note {body['note']!r}?"
        if body
        else "Create a new open order?",
        confirm=confirm,
    )
    if not approved:
        return confirmation_required(how)

    raw = await client.post("/orders", json=body)
    return {"ok": True, "order": shape_order(raw)}


async def add_line_item(
    client: CloverClient,
    ctx: Context | None,
    order_id: str,
    item_id: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Add a catalog item as a line item to an order.

    The line item's name/price are copied from the catalog item by Clover.
    Previews on dry_run, then asks for confirmation (MCP elicitation, or
    confirm=True) before POSTing. Requires ORDERS_W. Does NOT take payment.
    """
    validate_id(order_id, "order_id")
    validate_id(item_id, "item_id")
    client.check_write_allowed("POST", f"/orders/{order_id}/line_items", dry_run=dry_run)

    path = f"/orders/{order_id}/line_items"
    body = {"item": {"id": item_id}}
    if dry_run:
        return {"ok": True, "dry_run": True, "would_post_path": path, "would_post_body": body}

    approved, how = await confirm_write(
        client, ctx, f"Add item {item_id} to order {order_id}?", confirm=confirm
    )
    if not approved:
        return confirmation_required(how)

    async with client.write_lock:
        raw = await client.post(path, json=body)
    return {"ok": True, "line_item": _shape_line_item(raw)}


_DISCOUNT_AMOUNT_MAX = 100_000_000  # $1 000 000.00 in cents


async def _catalogue_discount(client: CloverClient, discount_id: str) -> dict[str, Any] | None:
    async for discount in client.iterate("/discounts"):
        if discount.get("id") == discount_id:
            return shape_discount(discount)
    return None


async def apply_order_discount(
    client: CloverClient,
    ctx: Context | None,
    order_id: str,
    name: str | None = None,
    percentage: int | None = None,
    amount_cents: int | None = None,
    catalogue_discount_id: str | None = None,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Apply an order-level discount.

    Exactly one discount source must be given:
      - `percentage` (1–100, whole number), OR
      - `amount_cents` (1–100_000_000, a POSITIVE number of cents), OR
      - `catalogue_discount_id` (an id from list_discounts).

    Clover's API requires the `amount` field in the POST body to be NEGATIVE —
    this tool accepts a POSITIVE `amount_cents` and sends the negated value on
    the wire, so the caller never has to think in negative money.

    Catalogue path: Clover does NOT resolve `discount:{id}` server-side. This
    tool fetches the catalogue discount first (GET /discounts) and sends its
    name + percentage/amount inline alongside the `discount` reference. Fails
    clearly if the catalogue discount has neither field set.

    Pre-check: fetches the order (expand=lineItems,discounts) and previews the
    current discounts + a CLIENT-COMPUTED line-item subtotal — Clover exposes no
    computed order total, so the discount's effect on the total is never
    server-computed and is not returned here.

    Previews on dry_run, then asks for confirmation (MCP elicitation, or
    confirm=True) before POSTing. Requires ORDERS_W.
    """
    validate_id(order_id, "order_id")
    client.check_write_allowed("POST", f"/orders/{order_id}/discounts", dry_run=dry_run)

    if catalogue_discount_id is not None:
        validate_id(catalogue_discount_id, "catalogue_discount_id")

    sources = [percentage is not None, amount_cents is not None, catalogue_discount_id is not None]
    if sum(sources) != 1:
        raise ValueError(
            "exactly one of percentage, amount_cents, or catalogue_discount_id must be given"
        )

    if percentage is not None and not (type(percentage) is int and 1 <= percentage <= 100):
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": f"percentage {percentage} is out of bounds (must be 1 – 100).",
        }
    if amount_cents is not None and not (
        type(amount_cents) is int and 1 <= amount_cents <= _DISCOUNT_AMOUNT_MAX
    ):
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": (
                f"amount_cents {amount_cents} is out of bounds (must be 1 – {_DISCOUNT_AMOUNT_MAX})."
            ),
        }

    # Pre-check: fetch the order for a diff-style preview. Clover computes no
    # order total server-side, so we sum lineItems[].price ourselves and say so.
    order = await get_order(client, order_id)
    if order.get("state") != "open":
        return {
            "ok": False,
            "reason": "order_not_open",
            "message": "Select an open order to discount.",
        }
    prices = [li.get("price") for li in order.get("line_items", [])]
    if any(type(price) is not int for price in prices):
        raise ValueError("Cannot verify the order subtotal. Check the line-item prices.")
    subtotal_cents = sum(prices)
    current_discounts = order.get("discounts", [])

    body: dict[str, Any] = {}
    match = None
    if catalogue_discount_id is not None:
        match = await _catalogue_discount(client, catalogue_discount_id)
        if match is None:
            return {
                "ok": False,
                "reason": "not_found",
                "message": f"catalogue_discount_id {catalogue_discount_id!r} not found in /discounts.",
            }
        cat_name = match.get("name")
        cat_percentage = match.get("percentage")
        cat_amount = match.get("amount")
        if cat_amount is None and type(cat_percentage) is int and 1 <= cat_percentage <= 100:
            body["percentage"] = cat_percentage
        elif (
            cat_percentage is None
            and type(cat_amount) is int
            and 1 <= abs(cat_amount) <= _DISCOUNT_AMOUNT_MAX
        ):
            # The order endpoint requires a negative fixed discount.
            body["amount"] = -abs(cat_amount)
        else:
            return {
                "ok": False,
                "reason": "invalid_catalogue_discount",
                "message": "Catalogue discount must have exactly one valid percentage or fixed amount.",
            }
        body["discount"] = {"id": catalogue_discount_id}
        if isinstance(cat_name, str) and cat_name:
            body["name"] = cat_name
    elif percentage is not None:
        if name:
            body["name"] = name
        body["percentage"] = percentage
    else:
        assert amount_cents is not None
        if name:
            body["name"] = name
        # Clover 400s on a positive amount — negate the caller-facing positive value.
        body["amount"] = -amount_cents

    path = f"/orders/{order_id}/discounts"

    preview = {
        "current_discounts": current_discounts,
        "line_item_subtotal_cents": subtotal_cents,
        "note": (
            "Clover exposes no computed order total — this subtotal is summed "
            "client-side from line-item prices. The discount's effect on the "
            "order total is not server-computed."
        ),
    }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_post_path": path,
            "would_post_body": body,
            "preview": preview,
        }

    value = f"{body['percentage']}%" if "percentage" in body else f"{-body['amount']} cents"
    label = f" {body['name']!r}" if body.get("name") else ""
    prompt = (
        f"Apply a {value} discount{label} to order {order_id}? "
        f"The line-item subtotal is {subtotal_cents} cents. "
        f"This order already has {len(current_discounts)} discount(s)."
    )
    approved, how = await confirm_write(client, ctx, prompt, confirm=confirm)
    if not approved:
        return confirmation_required(how)

    # Compare the same order the operator approved, including any existing
    # discounts. Do not hold the lock while a person is deciding. Other Clover
    # devices can still change the order after this final read.
    async with client.write_lock:
        if (
            catalogue_discount_id is not None
            and how == "elicited_accept"
            and await _catalogue_discount(client, catalogue_discount_id) != match
        ):
            return {
                "ok": False,
                "reason": "catalogue_discount_changed",
                "message": "The catalogue discount changed. Review it and request fresh approval.",
            }
        if await get_order(client, order_id) != order:
            return {
                "ok": False,
                "reason": "order_changed",
                "message": "The order changed. Review a new preview and request fresh approval.",
            }
        raw = await client.post(path, json=body)
    return {"ok": True, "discount": shape_order_discount(raw), "preview": preview}
