"""Tools: list_employees, get_employee, list_shifts, list_active_shifts.

All require EMPLOYEES_R. Shapers drop PIN fields (shape_employee). Shifts live
under /employees/{id}/shifts in the Clover v3 API, so the merchant-wide listings
iterate employees and aggregate.
"""

from __future__ import annotations

from typing import Any

from clover_mcp.client import MAX_CONCURRENT_REQUESTS, CloverClient, gather_reads, page_elements
from clover_mcp.shaping import shape_employee, shape_role, shape_shift
from clover_mcp.validation import validate_id, validate_page
from clover_mcp.windowing import date_bounds, date_to_ms


async def list_employees(
    client: CloverClient,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Return a page of employees. PIN fields are never returned.

    Requires EMPLOYEES_R.
    """
    validate_page(limit, offset)

    body = await client.get("/employees", limit=limit, offset=offset)
    elements = page_elements(body)
    return {
        "employees": [shape_employee(el) for el in elements],
        "count": len(elements),
        "offset": offset,
        "limit": limit,
    }


async def get_employee(client: CloverClient, employee_id: str) -> dict[str, Any]:
    """Return a single employee by ID. PIN fields are never returned.

    Requires EMPLOYEES_R.
    """
    validate_id(employee_id, "employee_id")
    raw = await client.get(f"/employees/{employee_id}")
    return shape_employee(raw)


async def list_roles(client: CloverClient) -> dict[str, Any]:
    """Return the merchant's employee roles (name + system role category).

    Requires EMPLOYEES_R.
    """
    roles: list[dict[str, Any]] = []
    async for el in client.iterate("/roles", limit=100):
        roles.append(shape_role(el))
    return {"roles": roles, "count": len(roles)}


async def _shifts_for_employee(
    client: CloverClient,
    employee_id: str,
    ts_filters: list[str],
    employee_name: str | None = None,
    *,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    validate_id(employee_id, "employee_id")
    params: dict[str, Any] = {"filter": ts_filters} if ts_filters else {}
    out: list[dict[str, Any]] = []
    async for raw in client.iterate(f"/employees/{employee_id}/shifts", limit=100, **params):
        if active_only and raw.get("outTime"):
            continue
        shaped = shape_shift(raw)
        if not shaped.get("employee_id"):
            shaped["employee_id"] = employee_id
        # The shift payload carries only employee.id; fill the name when the
        # caller already has the employee record (avoids a per-shift lookup).
        if employee_name and not shaped.get("employee_name"):
            shaped["employee_name"] = employee_name
        out.append(shaped)
    return out


async def _all_shifts(
    client: CloverClient, filters: list[str], *, active_only: bool = False
) -> list[dict[str, Any]]:
    """At most one batch of employees is scheduled, in directory order."""
    shifts: list[dict[str, Any]] = []
    batch: list[dict[str, Any]] = []

    async def collect() -> None:
        groups = await gather_reads(
            *(
                _shifts_for_employee(
                    client, emp["id"], filters, emp.get("name"), active_only=active_only
                )
                for emp in batch
            )
        )
        for group in groups:
            shifts.extend(group)
        batch.clear()

    async for employee in client.iterate("/employees", limit=100):
        batch.append(shape_employee(employee))
        if len(batch) == MAX_CONCURRENT_REQUESTS:
            await collect()
    if batch:
        await collect()
    return shifts


async def list_shifts(
    client: CloverClient,
    employee_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """List shifts, optionally filtered by employee and/or a date window.

    Without `employee_id`, iterates all employees and aggregates their shifts
    (one extra request per employee — fine for a single small-business merchant).
    Date filtering uses the shift start time in UTC.

    Requires EMPLOYEES_R.
    """
    ts_filters: list[str] = []
    if date_from is not None or date_to is not None:
        start, end = date_bounds(date_from, date_to)
        ts_filters = [f"inTime>={date_to_ms(start)}", f"inTime<={date_to_ms(end, end_of_day=True)}"]

    if employee_id is not None:
        shifts = await _shifts_for_employee(client, employee_id, ts_filters)
    else:
        shifts = await _all_shifts(client, ts_filters)

    return {"shifts": shifts, "count": len(shifts)}


async def list_active_shifts(client: CloverClient) -> dict[str, Any]:
    """Return shifts that are currently open (clocked in, not yet clocked out).

    A shift is active when it has no `outTime`. Iterates all employees.

    Requires EMPLOYEES_R.
    """
    active = await _all_shifts(client, [], active_only=True)
    return {"shifts": active, "count": len(active)}
