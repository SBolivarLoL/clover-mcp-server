#!/usr/bin/env python
"""Seed / verify / clean up Clover SANDBOX data for the v1.1 read tools.

Throwaway helper to live-verify the endpoints behind list_employees, list_shifts,
list_categories, list_modifiers, list_taxes, list_devices, and get_top_items.

    python scripts/seed_sandbox.py            # create sandbox data, save IDs
    python scripts/seed_sandbox.py verify     # run the 8 v1.1 read tools live
    python scripts/seed_sandbox.py cleanup    # delete everything this script made

Requires a single sandbox merchant. A complete seed needs up to 12 mutations
within one write window. Preserve the private scripts/.seed_state.json file
between runs. Cleanup validates the saved merchant and removes only the recorded
parent resources in reverse creation order. Separate clients must not share the file.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from clover_mcp.client import CloverClient  # noqa: E402
from clover_mcp.config import Config, load_config  # noqa: E402
from clover_mcp.errors import CloverAPIError  # noqa: E402
from clover_mcp.validation import validate_id  # noqa: E402

STATE_FILE = Path(__file__).resolve().parent / ".seed_state.json"


_PARENTS = {"tax_rates", "categories", "modifier_groups", "employees", "items", "orders"}
_SEED_WRITES = 12


def _save_state(merchant_id: str, records: list[list[str]], *, create: bool = False) -> None:
    """Record each successful step before issuing the next mutation."""
    with tempfile.NamedTemporaryFile(
        mode="w", dir=STATE_FILE.parent, prefix=".seed-", delete=False
    ) as handle:
        pending = Path(handle.name)
        try:
            json.dump({"merchant_id": merchant_id, "created": records}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    try:
        if create:
            os.link(pending, STATE_FILE)
        else:
            os.replace(pending, STATE_FILE)
    finally:
        pending.unlink(missing_ok=True)


def _load_state(merchant_id: str) -> list[list[str]]:
    if STATE_FILE.is_symlink():
        raise SystemExit("Refusing to follow a linked seed record.")
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or state.get("merchant_id") != merchant_id:
        raise SystemExit(
            "Seed record belongs to another merchant or lacks a merchant ID. Check it manually."
        )
    records = state.get("created")
    if not isinstance(records, list):
        raise SystemExit("Invalid seed record.")
    for row in records:
        if (
            not isinstance(row, list)
            or len(row) != 2
            or not isinstance(row[0], str)
            or row[0] not in _PARENTS
        ):
            raise SystemExit("Invalid resource in seed record.")
        validate_id(row[1], "recorded resource ID")
    return records


def _require_sandbox(*, write: bool = False) -> Config:
    config = load_config()
    if not config.sandbox or config.multi_merchant:
        raise SystemExit("This script requires a single sandbox merchant.")
    if write and config.read_only:
        raise SystemExit("Read-only mode prevents sandbox mutations.")
    return config


async def seed() -> None:
    config = _require_sandbox(write=True)
    if STATE_FILE.exists() or STATE_FILE.is_symlink():
        raise SystemExit("Existing seed record. Verify or clean up that run before seeding again.")
    if 0 < config.write_limit_count < _SEED_WRITES:
        raise SystemExit(
            f"Seed needs up to {_SEED_WRITES} writes, above the configured window limit. No changes made."
        )
    records: list[list[str]] = []
    _save_state(config.merchant_id, records, create=True)
    async with CloverClient(config) as client:

        async def create(resource: str, **body: Any) -> str:
            result = await client.post("/" + resource, json=body)
            resource_id = result.get("id")
            if not isinstance(resource_id, str):
                raise RuntimeError(
                    "Creation accepted without an ID. Inspect the sandbox before continuing."
                )
            validate_id(resource_id, "created resource ID")
            records.append([resource, resource_id])
            _save_state(config.merchant_id, records)
            print(f"Created {resource} entry.")
            return resource_id

        await create("tax_rates", name="Seed Tax", rate=825000)
        await create("categories", name="Seed Drinks")
        group = await create("modifier_groups", name="Seed Size")
        await client.post(
            f"/modifier_groups/{group}/modifiers", json={"name": "Large", "price": 50}
        )
        employee = await create("employees", name="Seed Employee", role="EMPLOYEE")
        try:
            await client.post(f"/employees/{employee}/shifts", json={})
        except CloverAPIError as exc:
            if exc.status_code not in {403, 404, 405}:
                raise
            print("Optional sandbox clock-in unavailable.")
        latte = await create("items", name="Seed Latte", price=500)
        muffin = await create("items", name="Seed Muffin", price=300)
        order = await create("orders", state="open")
        for item_id in (latte, latte, muffin):
            await client.post(f"/orders/{order}/line_items", json={"item": {"id": item_id}})

    print(f"Saved created IDs to {STATE_FILE.name}. Run verify, then cleanup.")


async def verify() -> None:
    config = _require_sandbox()
    from clover_mcp.tools.employees import (
        list_active_shifts,
        list_employees,
        list_shifts,
    )
    from clover_mcp.tools.inventory import list_categories, list_modifiers, list_taxes
    from clover_mcp.tools.merchant import list_devices
    from clover_mcp.tools.reporting import get_top_items

    async def ok(coro: Any) -> bool:
        """True if the tool call returned a well-shaped result. The response is
        consumed here and never returned/stored — so no value derived from it
        (which may carry PII) can reach a log sink."""
        try:
            return isinstance(await coro, (dict, list))
        except Exception:  # noqa: BLE001 — any failure is a failed check
            return False

    print("Verifying v1.1 read tools against live sandbox:\n")
    async with CloverClient(config) as client:
        # Run each call, keeping only a (constant label, plain bool) pair. The
        # coroutine is never co-located with the label in a container, so its
        # taint can't flow to the print below.
        results: list[tuple[str, bool]] = [
            ("list_taxes", await ok(list_taxes(client))),
            ("list_categories", await ok(list_categories(client))),
            ("list_modifiers", await ok(list_modifiers(client))),
            ("list_employees", await ok(list_employees(client))),
            ("list_shifts", await ok(list_shifts(client))),
            ("list_active_shifts", await ok(list_active_shifts(client))),
            ("list_devices", await ok(list_devices(client))),
            ("get_top_items", await ok(get_top_items(client))),
        ]

    for label, passed in results:
        print(f"  {'✓' if passed else '✗'} {label}")
    n_pass = sum(1 for _, p in results if p)
    print(f"\n{n_pass}/{len(results)} v1.1 read tools returned a well-shaped result.")
    if n_pass != len(results):
        raise SystemExit("Sandbox verification failed.")


async def cleanup() -> None:
    config = _require_sandbox(write=True)
    if not STATE_FILE.exists():
        print("Nothing recorded.")
        return
    records = _load_state(config.merchant_id)
    async with CloverClient(config) as client:
        while records:
            resource, resource_id = records[-1]
            try:
                await client.delete(f"/{resource}/{resource_id}")
            except CloverAPIError as exc:
                if exc.status_code != 404:
                    raise  # leave the failed and outstanding IDs for recovery
            records.pop()
            _save_state(config.merchant_id, records)
    STATE_FILE.unlink()
    print("Completed sandbox cleanup.")


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "seed"
    fn = {"seed": seed, "verify": verify, "cleanup": cleanup}.get(mode)
    if fn is None:
        sys.exit(f"Unknown mode {mode!r}. Use: seed | verify | cleanup")
    asyncio.run(fn())


if __name__ == "__main__":
    main()
