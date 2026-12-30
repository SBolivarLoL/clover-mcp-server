"""Tools: list_employees, get_employee, list_shifts, list_active_shifts.

All require EMPLOYEES_R. Join merchant-wide shifts to directory names by
employee id. A request for one employee uses the employee-specific endpoint.
"""

from __future__ import annotations

from typing import Any

from clover_mcp.client import CloverClient, gather_reads, page_elements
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


async def _read_shifts(
    client: CloverClient,
    window: tuple[int, int] | None,
    *,
    employee_id: str | None = None,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    path = "/shifts"
    if employee_id is not None:
        validate_id(employee_id, "employee_id")
        path = f"/employees/{employee_id}/shifts"
    params: dict[str, Any] = {}
    if window:
        # Clover's filter names are snake_case even though JSON uses inTime.
        params["filter"] = [f"in_time>={window[0]}", f"in_time<={window[1]}"]

    shifts = []
    async for raw in client.iterate(path, limit=100, **params):
        if active_only and raw.get("outTime"):
            continue
        shift = shape_shift(raw)
        if window:
            started = shift.get("inTime")
            if type(started) is not int:
                raise ValueError("Clover returned a shift without a valid inTime.")
            if not window[0] <= started <= window[1]:
                continue
        if employee_id is not None:
            if shift.get("employee_id") not in (None, employee_id):
                raise ValueError("Clover returned a shift for a different employee.")
            shift["employee_id"] = employee_id
        shifts.append(shift)
    return shifts


async def _all_shifts(
    client: CloverClient, window: tuple[int, int] | None, *, active_only: bool = False
) -> list[dict[str, Any]]:
    """Read two paginated collections concurrently, regardless of employee count."""

    async def directory() -> list[dict[str, Any]]:
        return [shape_employee(row) async for row in client.iterate("/employees", limit=100)]

    employees, shifts = await gather_reads(
        directory(), _read_shifts(client, window, active_only=active_only)
    )
    # Preserve directory order and the source order within each employee.
    # Retain shifts for archived employees absent from the current directory.
    grouped: dict[str | None, list[dict[str, Any]]] = {}
    for shift in shifts:
        grouped.setdefault(shift.get("employee_id"), []).append(shift)
    ordered = []
    for employee in employees:
        if not employee.get("id"):
            continue
        for shift in grouped.pop(employee["id"], []):
            if employee.get("name") and not shift.get("employee_name"):
                shift["employee_name"] = employee["name"]
            ordered.append(shift)
    for remaining in grouped.values():
        ordered.extend(remaining)
    return ordered


async def list_shifts(
    client: CloverClient,
    employee_id: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    """List shifts, optionally filtered by employee and/or a date window.

    Merchant-wide results include employee names from the directory.
    Date filtering uses the shift start time in UTC.

    Requires EMPLOYEES_R.
    """
    window = None
    if date_from is not None or date_to is not None:
        start, end = date_bounds(date_from, date_to)
        window = (date_to_ms(start), date_to_ms(end, end_of_day=True))

    if employee_id is not None:
        shifts = await _read_shifts(client, window, employee_id=employee_id)
    else:
        shifts = await _all_shifts(client, window)

    return {"shifts": shifts, "count": len(shifts)}


async def list_active_shifts(client: CloverClient) -> dict[str, Any]:
    """Return shifts that are currently open (clocked in, not yet clocked out).

    A shift is active when it has no `outTime`.

    Requires EMPLOYEES_R.
    """
    active = await _all_shifts(client, None, active_only=True)
    return {"shifts": active, "count": len(active)}
