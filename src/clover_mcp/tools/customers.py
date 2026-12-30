"""Tools: search_customers, get_customer, create_customer — Customers (CUSTOMERS_R/W).

Card data is NEVER returned by any function in this module, even when explicitly
requested via the *include* parameter.  This is enforced by shape_customer().
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from clover_mcp.client import CloverClient, page_elements
from clover_mcp.confirm import confirm_write, confirmation_required
from clover_mcp.shaping import project, shape_customer
from clover_mcp.validation import validate_id, validate_page

if TYPE_CHECKING:
    from fastmcp import Context

# Fields the Clover API supports for customer filtering (verified in endpoint audit)
# Supported: customerSince, deletedTime, emailAddress, firstName, fullName,
#            id, lastName, marketingAllowed, phoneNumber
_EXPAND_DEFAULT = "emailAddresses,phoneNumbers"


async def search_customers(
    client: CloverClient,
    query: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    limit: int = 50,
    fields: list[str] | None = None,
) -> dict[str, Any]:
    """Search for customers by name, phone, or email.

    *query* matches against fullName (Clover's combined first+last field).
    *phone* matches against phoneNumber (exact).
    *email* matches against emailAddress (exact).

    Only one filter is applied at a time; precedence: phone > email > query.
    Cards are never returned. `fields` narrows each result to the named keys
    (cannot widen past the allowlist).

    Requires CUSTOMERS_R permission.
    """
    validate_page(limit)
    params: dict[str, Any] = {"limit": limit}
    # A narrow lookup (e.g. only IDs) need not pull contact details from Clover.
    if not fields:
        params["expand"] = _EXPAND_DEFAULT
    else:
        contacts = [
            source
            for target, source in (("emails", "emailAddresses"), ("phones", "phoneNumbers"))
            if target in fields
        ]
        if contacts:
            params["expand"] = ",".join(contacts)

    if phone:
        params["filter"] = f"phoneNumber={phone}"
    elif email:
        params["filter"] = f"emailAddress={email}"
    elif query:
        params["filter"] = f"fullName={query}"

    body = await client.get("/customers", **params)
    elements = page_elements(body)
    return {
        "customers": project([shape_customer(el) for el in elements], fields),
        "count": len(elements),
        "limit": limit,
    }


async def create_customer(
    client: CloverClient,
    first_name: str,
    last_name: str,
    email: str | None = None,
    phone: str | None = None,
    marketing_allowed: bool | None = None,
    confirm_duplicate: bool = False,
    dry_run: bool = False,
    *,
    ctx: Context | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Create a new customer record in Clover.

    Idempotency guard: before creating, searches for an existing customer with
    the same email (if provided) or phone (if provided). If a match is found
    and *confirm_duplicate* is False, the call is refused and the existing
    match is returned — no customer is created. Pass confirm_duplicate=True
    only after the caller has confirmed to the user that the duplicate should
    be created.

    *dry_run=True* returns the request payload that would be POSTed without
    sending it — useful for previewing the call without writing data.

    NOTE: marketingAllowed is accepted by the Clover API in the POST body but
    is silently ignored by the sandbox (always returns false). The field is
    included in the body for forward-compatibility with production behaviour.

    Requires CUSTOMERS_R (for duplicate check) and CUSTOMERS_W (for the write).
    """
    client.check_write_allowed("POST", "/customers", dry_run=dry_run)
    if not first_name.strip() or not last_name.strip():
        raise ValueError("first_name and last_name must not be empty")
    if email is not None:
        email = email.strip()
        if not email:
            raise ValueError("email must not be empty")
    if phone is not None:
        phone = phone.strip()
        if not phone:
            raise ValueError("phone must not be empty")

    body: dict[str, Any] = {
        "firstName": first_name,
        "lastName": last_name,
    }
    if email is not None:
        body["emailAddresses"] = [{"emailAddress": email}]
    if phone is not None:
        body["phoneNumbers"] = [{"phoneNumber": phone}]
    if marketing_allowed is not None:
        body["marketingAllowed"] = marketing_allowed

    # --- Dry run (no network calls at all) ---------------------------------
    if dry_run:
        return {"dry_run": True, "would_post": body}

    duplicate_note = " Skip the duplicate check." if confirm_duplicate else ""
    approved, how = await confirm_write(
        client,
        ctx,
        f"Create customer with these details: {body!r}?{duplicate_note}",
        confirm=confirm,
    )
    if not approved:
        return confirmation_required(how)

    # Serialize each local check-and-create. Clover accepts one filter per
    # customer lookup, so a miss by email must not suppress the phone check.
    async with client.write_lock:
        if not confirm_duplicate:
            for field, value in (("email", email), ("phone", phone)):
                if not value:
                    continue
                match = await search_customers(
                    client,
                    limit=1,
                    email=value if field == "email" else None,
                    phone=value if field == "phone" else None,
                )
                if match["count"]:
                    return {
                        "created": False,
                        "reason": "duplicate",
                        "matched_by": field,
                        "message": (
                            "A customer with this email or phone already exists. "
                            "Only use confirm_duplicate=True if the user wants another record."
                        ),
                        "existing_customer": match["customers"][0],
                    }

        raw = await client.post("/customers", json=body, expand=_EXPAND_DEFAULT)
    return {"created": True, "customer": shape_customer(raw)}


async def update_customer(
    client: CloverClient,
    ctx: Context | None,
    customer_id: str,
    first_name: str | None = None,
    last_name: str | None = None,
    marketing_allowed: bool | None = None,
    dry_run: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Modifies merchant data. Update a customer's name and/or marketing opt-in.

    Only the fields you pass are changed (others are left as-is). Clover updates a
    customer via POST to /customers/{id} (PUT/PATCH return 405). Email/phone are
    sub-resources and are NOT changed here. Previews on dry_run, then asks for
    confirmation (MCP elicitation, or confirm=True) before writing.

    Requires CUSTOMERS_W. Card data is never returned.
    """
    validate_id(customer_id, "customer_id")
    client.check_write_allowed("POST", f"/customers/{customer_id}", dry_run=dry_run)

    body: dict[str, Any] = {}
    if first_name is not None:
        body["firstName"] = first_name
    if last_name is not None:
        body["lastName"] = last_name
    if marketing_allowed is not None:
        body["marketingAllowed"] = marketing_allowed
    if not body:
        raise ValueError("nothing to update — pass first_name, last_name, or marketing_allowed")

    path = f"/customers/{customer_id}"
    if dry_run:
        return {"ok": True, "dry_run": True, "would_post_path": path, "would_post_body": body}

    approved, how = await confirm_write(
        client, ctx, f"Update customer {customer_id}: {body}?", confirm=confirm
    )
    if not approved:
        return confirmation_required(how)

    raw = await client.post(path, json=body, expand=_EXPAND_DEFAULT)
    return {"ok": True, "customer": shape_customer(raw)}


async def get_customer(
    client: CloverClient,
    customer_id: str,
    include: list[str] | None = None,
    *,
    include_contacts: bool = True,
) -> dict[str, Any]:
    """Return a single customer record by ID.

    *include* is the only way to opt in to optional field groups:
      - "addresses" — physical address records
      - "orders"    — order history (IDs and totals)

    "cards" is never returned regardless of what is in *include*.

    Requires CUSTOMERS_R permission.
    """
    validate_id(customer_id, "customer_id")
    expand_parts = ["emailAddresses", "phoneNumbers"] if include_contacts else []
    allowed_extras = {"addresses", "orders"}
    for field in include or []:
        if field in allowed_extras:
            expand_parts.append(field)

    params = {"expand": ",".join(expand_parts)} if expand_parts else {}
    raw = await client.get(f"/customers/{customer_id}", **params)
    return shape_customer(raw, include=include)
