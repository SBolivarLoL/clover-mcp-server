"""Tools: list_items, get_item, list_low_stock_items — Inventory (INVENTORY_R).

Write tools: set_item_price_cents, set_item_stock_quantity, update_item_name,
create_modifier_group, create_modifier, create_tag — require INVENTORY_W.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from clover_mcp.client import CloverClient, page_elements
from clover_mcp.confirm import confirm_write, confirmation_required
from clover_mcp.errors import CloverAPIError
from clover_mcp.shaping import (
    project,
    shape_attribute,
    shape_category,
    shape_discount,
    shape_item,
    shape_item_group,
    shape_modifier,
    shape_modifier_group,
    shape_tag,
    shape_tax,
)
from clover_mcp.validation import validate_id, validate_page

if TYPE_CHECKING:
    from fastmcp import Context


async def list_items(
    client: CloverClient,
    query: str | None = None,
    category_id: str | None = None,
    limit: int = 100,
    offset: int = 0,
    fields: list[str] | None = None,
    *,
    expand_categories: bool = False,
) -> dict[str, Any]:
    """Return a page of inventory items.

    Optionally filter by name (exact match, case-insensitive on Clover's side)
    via *query*, or by category via *category_id*.  Pagination is controlled by
    *limit* (max 100) and *offset*.

    `fields` narrows each item to the named keys (cannot widen past the
    allowlist).

    Requires INVENTORY_R permission.
    """
    validate_page(limit, offset)
    if category_id is not None:
        validate_id(category_id, "category_id")
    params: dict[str, Any] = {"limit": limit, "offset": offset}

    if expand_categories:
        params["expand"] = "categories"
    filters: list[str] = []
    if query:
        # Clover filter syntax: field=value  (name supports wildcard * suffix)
        filters.append(f"name={query}")
    if category_id:
        # Items can be filtered by category using filter=categoryId=<id>
        # Note: categories.id is NOT supported; use categoryId
        filters.append(f"categoryId={category_id}")
    if filters:
        params["filter"] = filters

    body = await client.get("/items", **params)
    elements = page_elements(body)
    return {
        "items": project([shape_item(el) for el in elements], fields),
        "count": len(elements),
        "offset": offset,
        "limit": limit,
    }


# Maps a get_item(include=...) value to its Clover expand parameter. `categories`
# is deliberately its own include: the base call already expands `categories` for
# the flattened id list, so requesting it again fetches the full category records
# under a distinct raw key (see get_item below) to avoid clobbering that id list.
_ITEM_INCLUDE_EXPAND = {
    "modifier_groups": "modifierGroups",
    "tax_rates": "taxRates",
    "categories": "categories",
    "tags": "tags",
}


async def get_item(
    client: CloverClient,
    item_id: str,
    include: list[str] | None = None,
) -> dict[str, Any]:
    """Return a single inventory item by ID, including stock quantity.

    Always expands itemStock and categories (flattened to a `categories` id list).

    *include* opts in to additional association detail (verified sandbox-side
    2026-07-05 — all four accepted together, each a `{elements:[...]}` container):
      - "modifier_groups" — full modifier group records (adds `modifier_groups`)
      - "tax_rates"        — tax rates applied to the item (adds `tax_rates`)
      - "categories"       — full category records, not just ids (adds `category_details`)
      - "tags"             — tags/labels on the item (adds `tags`)

    Requires INVENTORY_R permission.
    """
    validate_id(item_id, "item_id")
    expand_parts = ["itemStock", "categories"]
    allowed_extras = set(_ITEM_INCLUDE_EXPAND)
    for field in include or []:
        if field in allowed_extras and _ITEM_INCLUDE_EXPAND[field] not in expand_parts:
            expand_parts.append(_ITEM_INCLUDE_EXPAND[field])

    raw = await client.get(f"/items/{item_id}", expand=",".join(expand_parts))

    if "id" in raw and raw["id"] != item_id:
        raise ValueError("Clover returned a different item than requested.")

    # The full category records (not just ids) are surfaced under a separate raw
    # key so shape_item can keep the base `categories` id list intact.
    if include and "categories" in include and "categories" in raw:
        raw = {**raw, "categoryDetails": raw["categories"]}

    return shape_item(raw)


async def list_low_stock_items(
    client: CloverClient,
    threshold: int = 5,
) -> dict[str, Any]:
    """Return all inventory items whose stock quantity is at or below *threshold*.

    Iterates all items with itemStock expanded and filters client-side (Clover
    does not support a server-side stock-quantity filter).  Items with no stock
    tracking (stock_quantity is None) are excluded from results.

    Requires INVENTORY_R permission.
    """
    low: list[dict[str, Any]] = []
    async for el in client.iterate("/items", limit=100, expand="itemStock"):
        shaped = shape_item(el)
        qty = shaped.get("stock_quantity")
        if qty is not None and qty <= threshold:
            low.append(shaped)
    return {
        "threshold": threshold,
        "items": low,
        "count": len(low),
    }


async def list_categories(client: CloverClient) -> dict[str, Any]:
    """Return all inventory categories (up to 1000). Requires INVENTORY_R."""
    cats: list[dict[str, Any]] = []
    async for el in client.iterate("/categories", limit=100):
        cats.append(shape_category(el))
        if len(cats) >= 1000:
            break
    return {"categories": cats, "count": len(cats)}


async def list_item_groups(client: CloverClient) -> dict[str, Any]:
    """Return item groups (sets of item variants, e.g. size/color). Requires INVENTORY_R."""
    groups: list[dict[str, Any]] = []
    async for el in client.iterate("/item_groups", limit=100):
        groups.append(shape_item_group(el))
        if len(groups) >= 1000:
            break
    return {"item_groups": groups, "count": len(groups)}


async def list_discounts(client: CloverClient) -> dict[str, Any]:
    """Return the merchant's discount catalogue (fixed-amount or percentage).
    Requires INVENTORY_R."""
    discounts: list[dict[str, Any]] = []
    async for el in client.iterate("/discounts", limit=100):
        discounts.append(shape_discount(el))
        if len(discounts) >= 1000:
            break
    return {"discounts": discounts, "count": len(discounts)}


async def list_modifiers(client: CloverClient) -> dict[str, Any]:
    """Return all modifier groups with their modifiers (up to 1000 groups).

    Requires INVENTORY_R.
    """
    groups: list[dict[str, Any]] = []
    async for el in client.iterate("/modifier_groups", limit=100, expand="modifiers"):
        groups.append(shape_modifier_group(el))
        if len(groups) >= 1000:
            break
    return {"modifier_groups": groups, "count": len(groups)}


async def list_taxes(client: CloverClient) -> dict[str, Any]:
    """Return the merchant's tax rates. Requires INVENTORY_R."""
    taxes: list[dict[str, Any]] = []
    async for el in client.iterate("/tax_rates", limit=100):
        taxes.append(shape_tax(el))
    return {"tax_rates": taxes, "count": len(taxes)}


async def list_attributes(client: CloverClient) -> dict[str, Any]:
    """Return item attributes (variant axes like Size/Color) with their options.

    Attributes + options define an item's variants. Requires INVENTORY_R.
    """
    attrs: list[dict[str, Any]] = []
    async for el in client.iterate("/attributes", limit=100, expand="options"):
        attrs.append(shape_attribute(el))
        if len(attrs) >= 1000:
            break
    return {"attributes": attrs, "count": len(attrs)}


async def list_tags(client: CloverClient) -> dict[str, Any]:
    """Return the merchant's tags/labels (used to group items). Requires INVENTORY_R."""
    tags: list[dict[str, Any]] = []
    async for el in client.iterate("/tags", limit=100):
        tags.append(shape_tag(el))
        if len(tags) >= 1000:
            break
    return {"tags": tags, "count": len(tags)}


# ── Write tools ───────────────────────────────────────────────────────────────

_PRICE_MAX = 100_000_000  # $1 000 000.00 in cents
_STOCK_MAX = 1_000_000


async def create_category(
    client: CloverClient,
    ctx: Context | None,
    name: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Create a new inventory category.

    Validates a non-empty name, previews on dry_run, then asks for confirmation
    (MCP elicitation, or confirm=True) before POSTing. Requires INVENTORY_W.
    """
    client.check_write_allowed("POST", "/categories", dry_run=dry_run)
    name = name.strip()
    if not name:
        raise ValueError("name must not be empty")

    body = {"name": name}
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "would_post_path": "/categories",
            "would_post_body": body,
        }

    approved, how = await confirm_write(client, ctx, f"Create category {name!r}?", confirm=confirm)
    if not approved:
        return confirmation_required(how)

    raw = await client.post("/categories", json=body)
    return {"ok": True, "category": shape_category(raw)}


async def create_item(
    client: CloverClient,
    ctx: Context | None,
    name: str,
    price_cents: int,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Create a new inventory item.

    Bounds: 0 <= price_cents <= 100_000_000. Validates a non-empty name, previews
    on dry_run, then asks for confirmation (MCP elicitation, or confirm=True)
    before POSTing. Requires INVENTORY_W.
    """
    client.check_write_allowed("POST", "/items", dry_run=dry_run)
    name = name.strip()
    if not name:
        raise ValueError("name must not be empty")
    if not (type(price_cents) is int and 0 <= price_cents <= _PRICE_MAX):
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": f"price_cents {price_cents} is out of bounds (0 – {_PRICE_MAX}).",
        }

    body = {"name": name, "price": price_cents}
    if dry_run:
        return {"ok": True, "dry_run": True, "would_post_path": "/items", "would_post_body": body}

    approved, how = await confirm_write(
        client, ctx, f"Create item {name!r} priced at {price_cents} cents?", confirm=confirm
    )
    if not approved:
        return confirmation_required(how)

    raw = await client.post("/items", json=body)
    return {"ok": True, "item": shape_item(raw)}


async def set_item_price_cents(
    client: CloverClient,
    item_id: str,
    new_price_cents: int,
    expected_current_price_cents: int,
    dry_run: bool = False,
    *,
    ctx: Context | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Update an item's price (in cents).

    Safety mechanics
    ----------------
    * **Optimistic-lock pre-check**: the current price is fetched before writing.
      If it does not equal *expected_current_price_cents* the call is refused with
      a diff so the caller can reconcile stale context before retrying.
    * **Bounds**: *new_price_cents* must satisfy ``0 <= new_price_cents <= 100_000_000``
      (i.e. $0.00 to $1 000 000.00). Requests outside this range are refused before
      any network call.
    * **dry_run=True**: returns the would-be PUT body without sending it.  No
      network call is made beyond the pre-check GET.
    * PUT is never auto-retried on error.

    Note: The Clover PUT /items/{id} endpoint requires the item ``name`` field in
    the request body.  This function fetches it from the pre-check GET automatically.

    Requires INVENTORY_R + INVENTORY_W permissions.
    """
    validate_id(item_id, "item_id")
    client.check_write_allowed("PUT", f"/items/{item_id}", dry_run=dry_run)
    # Bounds check — refuse before any network call
    if not (type(new_price_cents) is int and 0 <= new_price_cents <= _PRICE_MAX):
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": (
                f"new_price_cents {new_price_cents} is out of bounds (must be 0 – {_PRICE_MAX})."
            ),
        }

    if not dry_run:
        approved, how = await confirm_write(
            client,
            ctx,
            f"Set item {item_id} price from {expected_current_price_cents} to {new_price_cents} cents?",
            confirm=confirm,
        )
        if not approved:
            return confirmation_required(how)

    async with client.write_lock:
        # Pre-check GET — also retrieves name required by the PUT body
        current_item = await get_item(client, item_id)
        current_price = current_item.get("price")

        if (
            type(expected_current_price_cents) is not int
            or type(current_price) is not int
            or current_price != expected_current_price_cents
        ):
            return {
                "ok": False,
                "reason": "optimistic_lock_mismatch",
                "message": (
                    f"Price mismatch: expected {expected_current_price_cents} cents "
                    f"but current value is {current_price} cents. "
                    "Refresh item data before retrying."
                ),
                "expected": expected_current_price_cents,
                "actual": current_price,
            }

        # Build PUT body — Clover requires name alongside price
        item_name = current_item.get("name")
        if not isinstance(item_name, str) or not item_name.strip():
            return {
                "ok": False,
                "reason": "missing_item_name",
                "message": "Cannot safely preserve item name.",
            }
        put_body: dict[str, Any] = {"name": item_name, "price": new_price_cents}

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "would_put_path": f"/items/{item_id}",
                "would_put_body": put_body,
            }

        raw = await client.put(f"/items/{item_id}", json=put_body)
        # Clover may return the full updated item or an empty body on success.  The
        # pre-check is the last complete snapshot we have, so preserve it while
        # overlaying the field the successful PUT acknowledged.
        shaped = {**current_item, "price": new_price_cents, **(shape_item(raw) if raw else {})}
        return {"ok": True, "item": shaped}


async def set_item_stock_quantity(
    client: CloverClient,
    item_id: str,
    new_quantity: int,
    expected_current_quantity: int,
    dry_run: bool = False,
    *,
    ctx: Context | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Set an item's stock quantity to an absolute value.

    **This sets stock to the absolute value provided — it is NOT a delta.**
    For example, passing ``new_quantity=10`` always results in a stock of 10,
    regardless of the previous value.

    Safety mechanics
    ----------------
    * **Optimistic-lock pre-check**: the current stock quantity is fetched from
      ``GET /item_stocks/{itemId}`` before writing.  If it does not equal
      *expected_current_quantity* the call is refused with a diff so the caller
      can reconcile stale context before retrying.
    * **Bounds**: *new_quantity* must satisfy ``0 <= new_quantity <= 1_000_000``.
      Requests outside this range are refused before any network call.
    * **dry_run=True**: returns the would-be PUT body without sending it.  Only
      the pre-check GET is made.
    * PUT is never auto-retried on error.

    Requires INVENTORY_R + INVENTORY_W permissions.
    """
    validate_id(item_id, "item_id")
    client.check_write_allowed("PUT", f"/item_stocks/{item_id}", dry_run=dry_run)
    # Bounds check — refuse before any network call
    if not (type(new_quantity) is int and 0 <= new_quantity <= _STOCK_MAX):
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": (
                f"new_quantity {new_quantity} is out of bounds (must be 0 – {_STOCK_MAX})."
            ),
        }

    if not dry_run:
        approved, how = await confirm_write(
            client,
            ctx,
            f"Set item {item_id} stock from {expected_current_quantity} to {new_quantity} units (absolute)?",
            confirm=confirm,
        )
        if not approved:
            return confirmation_required(how)

    async with client.write_lock:
        # Pre-check GET from item_stocks endpoint
        stock_raw = await client.get(f"/item_stocks/{item_id}")
        # Clover commonly returns an integral quantity as a float (e.g. 20.0), but
        # fractional stock is meaningful and must not be truncated for the lock.
        stock_item = stock_raw.get("item")
        if isinstance(stock_item, dict) and stock_item.get("id") != item_id:
            raise ValueError("Clover returned stock for a different item than requested.")
        current_quantity = stock_raw.get("quantity")
        if (
            type(expected_current_quantity) is not int
            or isinstance(current_quantity, bool)
            or not isinstance(current_quantity, (int, float))
            or (isinstance(current_quantity, float) and not math.isfinite(current_quantity))
        ):
            return {
                "ok": False,
                "reason": "optimistic_lock_mismatch",
                "message": "Stock mismatch. Cannot verify the current quantity. Refresh before retrying.",
                "expected": expected_current_quantity,
                "actual": None,
            }

        if current_quantity != expected_current_quantity:
            return {
                "ok": False,
                "reason": "optimistic_lock_mismatch",
                "message": (
                    f"Stock mismatch: expected {expected_current_quantity} units "
                    f"but current value is {current_quantity}. "
                    "Refresh item data before retrying."
                ),
                "expected": expected_current_quantity,
                "actual": current_quantity,
            }

        put_body: dict[str, Any] = {"quantity": new_quantity}

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "would_put_path": f"/item_stocks/{item_id}",
                "would_put_body": put_body,
            }

        raw = await client.put(f"/item_stocks/{item_id}", json=put_body)
        # The PUT has succeeded. A failed detail read must not invite a second write.
        quantity = raw.get("quantity", new_quantity)
        if (
            not isinstance(quantity, (int, float))
            or isinstance(quantity, bool)
            or (isinstance(quantity, float) and not math.isfinite(quantity))
        ):
            return {
                "ok": True,
                "item": {"id": item_id},
                "note": "Stock write accepted. Verify the quantity with get_item before any further write.",
            }
        try:
            updated_item = await get_item(client, item_id)
        except Exception:
            return {
                "ok": True,
                "item": {"id": item_id, "stock_quantity": quantity},
                "note": "Stock write accepted. Item details unavailable. Refresh with get_item.",
            }
        # Overlay the new stock quantity in case expand=itemStock isn't immediately
        # reflected (sandbox may lag); raw contains the authoritative new quantity
        updated_item["stock_quantity"] = quantity
        return {"ok": True, "item": updated_item}


_ITEM_NAME_MAX = 127


async def update_item_name(
    client: CloverClient,
    ctx: Context | None,
    item_id: str,
    new_name: str,
    expected_current_name: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Rename an inventory item.

    Uses POST /items/{itemId}, which — unlike PUT — is a true partial update:
    only `name` changes, price and all other fields are preserved (sandbox-
    verified 2026-07-05).

    Safety mechanics
    ----------------
    * **Optimistic-lock pre-check**: the current name is fetched before writing.
      If it does not equal *expected_current_name* the call is refused with a
      diff so the caller can reconcile stale context before retrying.
    * **Bounds**: *new_name* must be non-empty and at most 127 characters.
    * **dry_run=True**: returns the would-be POST body without sending it (still
      performs the pre-check GET).
    * POST is never auto-retried on error.

    Previews on dry_run, then asks for confirmation (MCP elicitation, or
    confirm=True) before writing. Requires INVENTORY_R + INVENTORY_W.
    """
    validate_id(item_id, "item_id")
    client.check_write_allowed("POST", f"/items/{item_id}", dry_run=dry_run)

    stripped_name = new_name.strip()
    if not stripped_name:
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": "new_name must not be empty.",
        }
    if len(stripped_name) > _ITEM_NAME_MAX:
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": f"new_name exceeds {_ITEM_NAME_MAX} characters.",
        }

    if not dry_run:
        approved, how = await confirm_write(
            client,
            ctx,
            f"Rename item {item_id} from {expected_current_name!r} to {stripped_name!r}?",
            confirm=confirm,
        )
        if not approved:
            return confirmation_required(how)

    async with client.write_lock:
        # Pre-check GET — optimistic lock on the current name
        current_item = await get_item(client, item_id)
        current_name = current_item.get("name")

        if not isinstance(current_name, str) or current_name != expected_current_name:
            return {
                "ok": False,
                "reason": "optimistic_lock_mismatch",
                "message": (
                    f"Name mismatch: expected {expected_current_name!r} but current "
                    f"value is {current_name!r}. Refresh item data before retrying."
                ),
                "expected": expected_current_name,
                "actual": current_name,
            }

        path = f"/items/{item_id}"
        body = {"name": stripped_name}

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "would_post_path": path,
                "would_post_body": body,
            }

        raw = await client.post(path, json=body)
        # A successful partial update may have an empty response.  Keep the
        # pre-check snapshot for unrelated fields and report the acknowledged name.
        shaped = {**current_item, "name": stripped_name, **(shape_item(raw) if raw else {})}
        return {"ok": True, "item": shaped}


async def _create_unique_named(
    client: CloverClient,
    ctx: Context | None,
    name: str,
    dry_run: bool,
    confirm: bool,
    *,
    path: str,
    kind: str,
    shape: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Check every page up to the client's safety limit, without expanding associations."""
    client.check_write_allowed("POST", path, dry_run=dry_run)
    name = name.strip()
    if not name:
        raise ValueError("name must not be empty")
    body = {"name": name}
    if dry_run:
        return {"ok": True, "dry_run": True, "would_post_path": path, "would_post_body": body}

    label = kind.replace("_", " ")
    approved, how = await confirm_write(client, ctx, f"Create {label} {name!r}?", confirm=confirm)
    if not approved:
        return confirmation_required(how)

    normalized = name.casefold()
    async with client.write_lock:
        async for row in client.iterate(path):
            existing = row.get("name")
            if isinstance(existing, str) and existing.strip().casefold() == normalized:
                return {
                    "ok": False,
                    "reason": "duplicate",
                    "message": f"A {label} named {name!r} already exists.",
                    f"existing_{kind}": shape(row),
                }
        raw = await client.post(path, json=body)
    return {"ok": True, kind: shape(raw)}


async def create_modifier_group(
    client: CloverClient,
    ctx: Context | None,
    name: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Create a new modifier group (e.g. "Milk options").

    Duplicate guard: refuses if a modifier group with the same name already
    exists (case-insensitive, trimmed comparison) — mirrors create_customer's
    dup-guard pattern. Previews on dry_run, then asks for confirmation (MCP
    elicitation, or confirm=True) before POSTing. Requires INVENTORY_W.
    """
    return await _create_unique_named(
        client,
        ctx,
        name,
        dry_run,
        confirm,
        path="/modifier_groups",
        kind="modifier_group",
        shape=shape_modifier_group,
    )


_MODIFIER_PRICE_MAX = 100_000_000  # $1 000 000.00 in cents


async def create_modifier(
    client: CloverClient,
    ctx: Context | None,
    modifier_group_id: str,
    name: str,
    price_cents: int,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Create a new modifier within a modifier group.

    Pre-check: verifies the modifier group exists via GET before writing; a
    404 there is surfaced as a clear error instead of a raw Clover 404.
    Bounds: 0 <= price_cents <= 100_000_000. Previews on dry_run, then asks for
    confirmation (MCP elicitation, or confirm=True) before POSTing. Requires
    INVENTORY_W.
    """
    validate_id(modifier_group_id, "modifier_group_id")
    client.check_write_allowed(
        "POST", f"/modifier_groups/{modifier_group_id}/modifiers", dry_run=dry_run
    )

    name = name.strip()
    if not name:
        raise ValueError("name must not be empty")

    if not (type(price_cents) is int and 0 <= price_cents <= _MODIFIER_PRICE_MAX):
        return {
            "ok": False,
            "reason": "bounds_violation",
            "message": f"price_cents {price_cents} is out of bounds (0 – {_MODIFIER_PRICE_MAX}).",
        }

    try:
        await client.get(f"/modifier_groups/{modifier_group_id}")
    except CloverAPIError as exc:
        if exc.status_code == 404:
            return {
                "ok": False,
                "reason": "not_found",
                "message": f"Modifier group {modifier_group_id!r} does not exist.",
            }
        raise

    path = f"/modifier_groups/{modifier_group_id}/modifiers"
    body = {"name": name, "price": price_cents}

    if dry_run:
        return {"ok": True, "dry_run": True, "would_post_path": path, "would_post_body": body}

    approved, how = await confirm_write(
        client,
        ctx,
        f"Create modifier {name!r} (price {price_cents} cents) in group {modifier_group_id}?",
        confirm=confirm,
    )
    if not approved:
        return confirmation_required(how)

    raw = await client.post(path, json=body)
    return {"ok": True, "modifier": shape_modifier(raw)}


async def create_tag(
    client: CloverClient,
    ctx: Context | None,
    name: str,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Create a new tag/label used to group items.

    Duplicate guard: refuses if a tag with the same name already exists
    (case-insensitive, trimmed comparison) against list_tags. Previews on
    dry_run, then asks for confirmation (MCP elicitation, or confirm=True)
    before POSTing. Requires INVENTORY_W.
    """
    return await _create_unique_named(
        client,
        ctx,
        name,
        dry_run,
        confirm,
        path="/tags",
        kind="tag",
        shape=shape_tag,
    )
