"""Clover REST API HTTP client.

Wraps httpx.AsyncClient with:
  - Automatic Authorization / User-Agent / Accept headers
  - /v3/merchants/{mId} path prefix for relative paths
  - 401 → token refresh (oauth_refresh mode), only reads replay
  - 429 on reads → single auto-retry if Retry-After ≤ 5s
  - 5xx → single retry on reads; NO retry on writes
  - Pagination helper: iterate()
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import suppress
from functools import partial
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx

from clover_mcp import __version__
from clover_mcp.auth import TokenStore, refresh_access_token
from clover_mcp.config import Config
from clover_mcp.errors import (
    CloverAPIError,
    ReadOnlyError,
    WriteVelocityError,
    raise_for_status,
    retry_after_seconds,
)
from clover_mcp.observability import audit, note, traced
from clover_mcp.remote import request_authorized
from clover_mcp.validation import validate_id

_USER_AGENT = f"clover-mcp/{__version__} (+https://github.com/SBolivarLoL/clover-mcp-server)"

# Clover permits ~5 concurrent requests per access token. One client exists per
# token (per tenant in multi-merchant mode), so a per-client semaphore keeps an
# eager agent — parallel read tools, 90-day fan-outs — from tripping 429s.
MAX_CONCURRENT_REQUESTS = 5

# Safety ceiling for iterate(): a backstop against an unbounded page walk (a
# runaway aggregation, or an API that never returns a short final page). At the
# common limit=100 this is 100k rows per call — far above any real window; when
# it fires we refuse to return an incomplete aggregate.
_MAX_PAGES = 1000


_T = TypeVar("_T")


async def gather_reads(*reads: Coroutine[Any, Any, _T]) -> list[_T]:
    """Run an ordered, bounded batch. Drain siblings on failure before returning."""
    tasks = [asyncio.create_task(read) for read in reads]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def page_elements(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Missing or malformed data is not evidence of an empty page."""
    elements = body.get("elements")
    if not isinstance(elements, list) or any(not isinstance(row, dict) for row in elements):
        raise ValueError("Clover returned an invalid list response. Cannot verify completeness.")
    return elements


def _object_response(response: httpx.Response, *, write: bool = False) -> dict[str, Any]:
    if write and not response.content:
        return {}
    try:
        value = response.json()
    except ValueError:
        value = None
    if not isinstance(value, dict):
        if write:
            raise ValueError(
                "Clover accepted the write but returned an invalid response. "
                "Check the record before attempting another write."
            )
        raise ValueError("Clover returned an invalid response. Expected a JSON object.")
    return value


class CloverClient:
    """Async HTTP client for the Clover REST API."""

    def __init__(
        self,
        config: Config,
        tenant: str | None = None,
        *,
        check_grant: Callable[[], None] | None = None,
    ) -> None:
        validate_id(config.merchant_id, "CLOVER_MERCHANT_ID")
        self._config = config
        self._check_grant = check_grant
        # A tenant key can be an email. Record a stable, pseudonymous identifier.
        self._tenant_tag = hashlib.sha256(tenant.encode()).hexdigest()[:24] if tenant else None
        self._access_token = self._load_initial_token()
        self._sem = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        # Keep local read/compare/write sequences together. Never hold this
        # lock while waiting for the operator to answer an elicitation.
        self.write_lock = asyncio.Lock()
        self._merchant_lock = asyncio.Lock()
        self._merchant_cache: dict[str, Any] | None = None
        # Monotonic timestamps of recent successful write starts, for the
        # write-velocity guard. Per-client == per-tenant (one client per token).
        # ponytail: in-memory per-process window; a shared store is only needed
        # if you run >1 worker and want the cap enforced across them.
        self._write_times: deque[float] = deque()
        self._http = httpx.AsyncClient(
            base_url=config.base_url,
            timeout=30,
            headers={
                "User-Agent": _USER_AGENT,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )

    def _load_initial_token(self) -> str:
        """Load token from store (oauth_refresh) or config (token mode)."""
        if self._config.auth_mode == "oauth_refresh":
            stored = TokenStore(self._config.token_store).load()
            if stored.get("access_token"):
                return stored["access_token"]
        return self._config.access_token

    def _url(self, path: str) -> str:
        """Expand and validate a request path within this merchant boundary."""
        if (
            not path
            or "%" in path
            or "?" in path
            or "#" in path
            or "\\" in path
            or any(char.isspace() or ord(char) < 32 for char in path)
        ):
            raise ValueError(
                "Request path must not contain encoded, query, fragment, whitespace, or backslash delimiters"
            )

        if any(segment in {".", ".."} for segment in path.split("/")):
            raise ValueError("Request path contains a traversal segment")

        merchant_prefix = f"/v3/merchants/{self._config.merchant_id}"
        parsed = urlsplit(path)
        if parsed.scheme or parsed.netloc:
            base = urlsplit(self._config.base_url)
            if parsed.scheme != base.scheme or parsed.netloc != base.netloc:
                raise ValueError("Request URL must use the configured Clover host")
            path = parsed.path
        if path.startswith("/v3/merchants/"):
            if not (path == merchant_prefix or path.startswith(f"{merchant_prefix}/")):
                raise ValueError("Request URL must stay within the configured merchant")
            return path
        if path.startswith("/v3"):
            raise ValueError("Request URL must use the configured merchant path")
        if not path.startswith("/"):
            raise ValueError("Request path must be absolute or start with '/'")
        return f"{merchant_prefix}{path}"

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._access_token}"}

    def _audit_write(self, event: str, method: str, path: str, **fields: Any) -> None:
        """Emit write metadata without allowing logging failures to alter a write."""
        metadata: dict[str, Any] = {
            "method": method,
            "path": path,
            "merchant": self._config.merchant_id,
        }
        if self._tenant_tag is not None:
            metadata["tenant_hash"] = self._tenant_tag
        metadata.update(fields)
        with suppress(Exception):
            audit(event, **metadata)

    @property
    def require_elicitation(self) -> bool:
        return self._config.require_elicitation

    def check_grant(self, *, write: bool = False) -> None:
        """Check the live identity and mapping after any wait for another party."""
        if not request_authorized(self._config, write=write):
            if write:
                raise PermissionError(
                    f"Write requires a current token with the {self._config.auth_write_scope} scope."
                )
            raise PermissionError("A current access token with the required scopes is needed.")
        if self._check_grant is not None:
            self._check_grant()

    async def _refresh(self, failed_token: str, *, write: bool) -> None:
        # Check now and again just before exchange, after any wait on store locks.
        guard = partial(self.check_grant, write=write)
        guard()
        self._access_token = await refresh_access_token(
            self._config, failed_token, check_grant=guard
        )

    def check_write_allowed(self, method: str, path: str, *, dry_run: bool = False) -> None:
        """Refuse before pre-checks and prompts, and again at the HTTP boundary."""
        if dry_run:
            return
        if self._config.read_only:
            self._audit_write("write_refused", method, path, reason="read_only")
            raise ReadOnlyError(
                f"Server is in read-only mode (CLOVER_READ_ONLY=true). Refused {method} {path}. "
                "No data was modified."
            )

        try:
            self.check_grant(write=True)
        except PermissionError:
            self._audit_write("write_refused", method, path, reason="unauthorized")
            raise

    def _check_write_velocity(self, method: str, path: str) -> None:
        """Sliding-window cap on write-tool calls per tenant. Refuses (before any
        HTTP) once `write_limit_count` writes have started within the window, and
        records this attempt. Disabled when the count is 0."""
        cap = self._config.write_limit_count
        if cap <= 0:
            return
        window = self._config.write_limit_window_s
        now = time.monotonic()
        cutoff = now - window
        while self._write_times and self._write_times[0] < cutoff:
            self._write_times.popleft()
        if len(self._write_times) >= cap:
            self._audit_write("write_refused", method, path, reason="write_velocity")
            raise WriteVelocityError(
                f"Write refused: {cap} writes already in the last {window}s "
                f"(CLOVER_WRITE_LIMIT_COUNT). No data was modified. Stop writing and have "
                "the operator review the audit log before continuing."
            )
        self._write_times.append(now)

    async def _send(
        self,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> httpx.Response:
        url = self._url(path)
        context = f"{method} {path}"

        is_write = method != "GET"
        if is_write:
            self.check_write_allowed(method, path)

        # oauth_refresh may start with no access token (e.g. a tenant configured
        # with only a refresh token, or an ephemeral host with an empty store).
        # Bootstrap one first — an empty `Bearer ` header is rejected before it's
        # even sent, so the 401→refresh path below would never get a chance.
        if not self._access_token and self._config.auth_mode == "oauth_refresh":
            await self._refresh("", write=is_write)

        # Trace the whole request (incl. retries) — a real OTel span if the operator
        # configured an exporter, otherwise a no-op with an optional latency line.
        # The semaphore bounds in-flight requests per token (incl. retry waits).
        dispatched = False
        try:
            async with self._sem, traced("clover.http", method=method, path=path):
                # A prompt, a refresh or another operation may have taken time.
                # Check a still-current grant at the last synchronous boundary.
                if is_write:
                    self.check_write_allowed(method, path)
                    self._check_write_velocity(method, path)
                else:
                    self.check_grant()
                request_token = self._access_token
                dispatched = True
                resp = await self._http.request(
                    method, url, headers={"Authorization": f"Bearer {request_token}"}, **kwargs
                )

                # One replay at most for GET, even if the second error differs.
                # A write must never be silently resent, even after an auth failure.
                if not is_write:
                    wait: int | None = None
                    if resp.status_code == 401 and self._config.auth_mode == "oauth_refresh":
                        await self._refresh(request_token, write=is_write)
                        wait = 0
                    elif resp.status_code == 429:
                        wait = retry_after_seconds(resp)
                    elif resp.status_code >= 500:
                        wait = 1
                    if wait is not None and wait <= 5:
                        if wait:
                            await asyncio.sleep(wait)
                        self.check_grant()
                        resp = await self._http.request(
                            method, url, headers=self._auth_headers(), **kwargs
                        )
        except httpx.RequestError as exc:
            message = "Clover request failed. Check the connection."
            if is_write:
                self._audit_write("write_uncertain", method, path, outcome="uncertain")
                message = "Write outcome unknown. Check the record before attempting another write."
            # Transport errors can include query strings or invalid header values.
            raise type(exc)(message) from None
        except BaseException:
            if is_write and dispatched:
                self._audit_write("write_uncertain", method, path, outcome="uncertain")
            raise

        # Audit every mutation attempt — including failures — with the final status.
        # No request bodies or secrets; path may carry resource ids (not sensitive).
        if is_write:
            self._audit_write("write", method, path, status=resp.status_code)
            if resp.status_code == 401 and self._config.auth_mode == "oauth_refresh":
                await self._refresh(request_token, write=is_write)
                raise CloverAPIError(
                    401,
                    "Clover rejected the write. Token refreshed. "
                    "The write was not replayed. Check the record before retrying.",
                )

        raise_for_status(resp, context=context, auth_mode=self._config.auth_mode, write=is_write)
        if not is_write:
            # Discard read results if authority ended while Clover was replying.
            # A completed mutation must still report its actual outcome.
            self.check_grant()
        return resp

    async def get(self, path: str, **params: Any) -> dict[str, Any]:
        resp = await self._send("GET", path, params=params)
        return _object_response(resp)

    async def post(self, path: str, json: Any = None, **params: Any) -> dict[str, Any]:
        resp = await self._send("POST", path, json=json, params=params)
        return _object_response(resp, write=True)

    async def put(self, path: str, json: Any = None, **params: Any) -> dict[str, Any]:
        resp = await self._send("PUT", path, json=json, params=params)
        return _object_response(resp, write=True)

    async def delete(self, path: str, **params: Any) -> None:
        await self._send("DELETE", path, params=params)

    async def iterate(
        self, path: str, *, limit: int = 100, max_pages: int = _MAX_PAGES, **params: Any
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield every element across paginated Clover list responses.

        Refuse an unverified total when the final allowed page is full.
        """
        if limit <= 0 or max_pages <= 0:
            raise ValueError("limit and max_pages must be positive")
        offset = 0
        for _page in range(max_pages):
            body = await self.get(path, limit=limit, offset=offset, **params)
            elements = page_elements(body)
            for el in elements:
                yield el
            if len(elements) < limit:
                return
            offset += limit
        note("pagination_capped", path=path, max_pages=max_pages, rows=offset)
        raise ValueError(
            "Clover pagination limit reached. Narrow the request to avoid incomplete data."
        )

    async def close(self) -> None:
        await self._http.aclose()

    # Context manager support
    async def __aenter__(self) -> CloverClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    # ── Merchant info cache ───────────────────────────────────────────────────

    async def get_merchant_info(self) -> dict[str, Any]:
        """Fetch and cache merchant info (currency, timezone, country)."""
        async with self._merchant_lock:
            if self._merchant_cache is None:
                self._merchant_cache = await self.get(f"/v3/merchants/{self._config.merchant_id}")
            else:
                self.check_grant()
            return self._merchant_cache

    async def merchant_currency(self) -> str:
        info = await self.get_merchant_info()
        currency = info.get("defaultCurrency") or info.get("currency")
        if not isinstance(currency, str) or not currency.strip():
            raise ValueError(
                f"Merchant {self._config.merchant_id} response is missing currency metadata; "
                "cannot safely label monetary amounts."
            )
        return currency

    async def merchant_timezone(self) -> str:
        info = await self.get_merchant_info()
        timezone = info.get("timezone")
        return timezone if isinstance(timezone, str) and timezone else "UTC"
