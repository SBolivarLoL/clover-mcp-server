"""Clover credentials, HTTP pools and startup checks for one FastMCP lifespan."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from clover_mcp.client import CloverClient, gather_reads
from clover_mcp.config import Config
from clover_mcp.errors import CloverAPIError
from clover_mcp.remote import load_tenants, request_tenant_key, tenant_config

_PROBE_TIMEOUT = 10


class Runtime:
    """Own all merchant clients for this running server, never a process-global cache."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._clients: dict[tuple[str | None, Config], CloverClient] = {}
        self._tenants: dict[str, Any] | None = None
        self._store_revision: tuple[int, ...] | None = None

    @property
    def tenants(self) -> dict[str, Any]:
        """Recheck the file for every tool call, including previously cached identities."""
        if not self.config.multi_merchant:
            return {}
        try:
            info = self.config.merchant_store.stat()
        except FileNotFoundError:
            revision = None
        except OSError:
            raise PermissionError("Cannot verify CLOVER_MERCHANT_STORE.") from None
        else:
            revision = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if self._tenants is None or revision != self._store_revision:
            # Never fall back to a stale mapping after a failed reload.
            self._tenants = load_tenants(self.config)
            self._store_revision = revision
        return self._tenants

    def client(self) -> CloverClient:
        if not self.config.multi_merchant:
            key = (None, self.config)
            if key not in self._clients:
                self._clients[key] = CloverClient(self.config)
            return self._clients[key]

        tenant = request_tenant_key(self.config)
        scoped = tenant_config(self.config, self.tenants, tenant)
        # A replacement credential or merchant gets its own pool and cache.
        # Leave in-flight clients intact until shutdown, but never select them
        # solely on the identity of a newly provisioned caller.
        pool_key = (tenant, scoped)
        if pool_key not in self._clients:

            def check_grant() -> None:
                if request_tenant_key(self.config) != tenant:
                    raise PermissionError("Request identity does not match merchant client.")
                if tenant_config(self.config, self.tenants, tenant) != scoped:
                    raise PermissionError("Merchant mapping changed. Request fresh approval.")

            self._clients[pool_key] = CloverClient(scoped, tenant=tenant, check_grant=check_grant)
        return self._clients[pool_key]

    async def close(self) -> None:
        clients, self._clients = self._clients, {}
        for client in clients.values():
            await client.close()


async def check_permissions(runtime: Runtime) -> None:
    """Warn on permission problems. Bound startup work even if Clover is unavailable."""
    config = runtime.config
    if config.read_only:
        print(
            "clover-mcp is in READ-ONLY mode (CLOVER_READ_ONLY=true) — all write "
            "tools will refuse before any Clover API call.",
            file=sys.stderr,
        )

    if config.write_limit_count > 0:
        print(
            f"Write-velocity guard active: max {config.write_limit_count} writes per "
            f"{config.write_limit_window_s}s per tenant (CLOVER_WRITE_LIMIT_COUNT).",
            file=sys.stderr,
        )

    # Multi-merchant has no single startup merchant — credentials and scopes are
    # resolved (and surfaced as 403s) per request instead.
    if config.multi_merchant:
        print(
            "Starting in multi-merchant mode. Per-merchant permission checks happen on first use.",
            file=sys.stderr,
        )
        # SECURITY warning (non-fatal): forwarded-header routing without the trust
        # opt-in. The server still boots so `whoami` can run the header-spoofing
        # test, but every DATA call fails closed in request_tenant_key until the
        # gateway is verified and CLOVER_TRUST_IDENTITY_HEADER=true is set.
        if config.tenant_header and not config.trust_identity_header:
            print(
                f"WARNING: CLOVER_TENANT_HEADER={config.tenant_header!r} routes tenants by a "
                "forwarded header, but CLOVER_TRUST_IDENTITY_HEADER is not set. All data tools "
                "will FAIL CLOSED until you run the header-spoofing test (docs/SECURITY.md) and "
                "opt in. `whoami` still works so you can run that test.",
                file=sys.stderr,
            )
        return

    # Startup has no request identity. Never contact Clover with an HTTP
    # merchant's credentials until a verified client actually requests data.
    if config.transport == "http":
        return

    client = runtime.client()
    missing: list[str] = []

    async def probe(scope: str, path: str = "") -> bool:
        try:
            if path:
                await client.get(path, limit=1)
            else:
                await client.get_merchant_info()  # prime the shared currency/timezone cache
        except CloverAPIError as exc:
            if exc.status_code == 401:
                print(
                    "WARNING: Invalid or expired Clover access token. Check Clover credentials.",
                    file=sys.stderr,
                )
                return False
            if exc.status_code == 403:
                if scope == "EMPLOYEES_R":
                    print(
                        "WARNING: EMPLOYEES_R not granted. Employee tools are optional.",
                        file=sys.stderr,
                    )
                else:
                    missing.append(scope)
            else:
                print(
                    f"WARNING: permission probe for {scope} returned HTTP {exc.status_code}.",
                    file=sys.stderr,
                )
        except Exception:
            # Probes are advisory. Never print exception strings containing request details.
            print(f"WARNING: permission probe for {scope} skipped.", file=sys.stderr)
        return True

    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            if await probe("MERCHANT_R"):
                await gather_reads(
                    probe("PAYMENTS_R", "/payments"),
                    probe("ORDERS_R", "/orders"),
                    probe("INVENTORY_R", "/items"),
                    probe("CUSTOMERS_R", "/customers"),
                    probe("EMPLOYEES_R", "/employees"),
                )
    except TimeoutError:
        print(
            "WARNING: Clover permission checks timed out. Remaining scopes unverified.",
            file=sys.stderr,
        )

    if missing:
        print(
            "WARNING: Missing required Clover permissions: "
            + ", ".join(sorted(missing))
            + ". Grant them in the Clover Developer Dashboard and reinstall the app.",
            file=sys.stderr,
        )
