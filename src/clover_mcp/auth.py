"""Token management: file-backed store and OAuth refresh-on-401.

For CLOVER_AUTH_MODE=oauth_refresh, the server automatically refreshes the
access token when Clover returns 401, persisting the new pair to a JSON file
owned by the operator (0600 permissions).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

import httpx

from clover_mcp.errors import raise_for_status

try:
    import fcntl  # POSIX advisory file locking
except ImportError:  # pragma: no cover - Windows has no fcntl
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from clover_mcp.config import Config

# Waiters on the same store share a lock. A slow merchant must not block
# unrelated merchants. Unused locks leave the map automatically.
_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


@contextlib.asynccontextmanager
async def _refresh_file_lock(store_path: Path) -> AsyncIterator[None]:
    """Cross-process exclusive lock held across a token refresh.

    Clover refresh tokens are single-use, so two processes (two replicas, or a
    server plus a cron script) sharing one token store must not both spend the
    same refresh token. A POSIX flock on a sibling ``.lock`` file serializes them;
    non-blocking acquisition lets a cancelled waiter close its descriptor safely.

    Windows has no fcntl — there we fall back to the in-process asyncio lock only
    (single-instance deployments are unaffected).
    """
    if fcntl is None:  # pragma: no cover - Windows
        yield
        return
    store_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = store_path.parent / (store_path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        yield
    finally:
        os.close(fd)  # closing releases an acquired flock


def _refresh_url(config: Config) -> str:
    """Clover OAuth v2 refresh endpoint — same host as the REST API.

    base_url already resolves sandbox vs region (na/eu/la), so the refresh
    endpoint follows automatically.
    """
    return f"{config.base_url}/oauth/v2/refresh"


def _valid_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value.isascii()
        and all(c.isprintable() and not c.isspace() for c in value)
    )


def token_pair(body: object) -> dict[str, str]:
    """The v2 endpoint must return a complete pair. Never reuse a spent refresh token."""
    if not isinstance(body, dict) or not all(
        _valid_token(body.get(k)) for k in ("access_token", "refresh_token")
    ):
        raise RuntimeError("Clover did not return a valid OAuth token pair. Check the grant.")
    return {"access_token": body["access_token"], "refresh_token": body["refresh_token"]}


class TokenStore:
    """File-backed token store for the oauth_refresh auth mode."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def load(self) -> dict[str, str]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise RuntimeError(
                "Cannot read the Clover token store. Check its permissions and JSON."
            ) from None
        if (
            not isinstance(data, dict)
            or not data
            or any(
                not _valid_token(data[k]) for k in ("access_token", "refresh_token") if k in data
            )
            or not ("access_token" in data or "refresh_token" in data)
        ):
            raise RuntimeError("Invalid credentials in the Clover token store.")
        return data

    def save(self, tokens: dict[str, str], *, overwrite: bool = True) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # mkstemp creates a private file. Publish only after the full pair is flushed.
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".tokens-")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(tokens, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            if overwrite:
                os.replace(tmp, self._path)
            else:
                os.link(tmp, self._path)  # atomic create, never replace a competing writer
                os.unlink(tmp)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


async def refresh_access_token(
    config: Config, failed_token: str, *, check_grant: Callable[[], None] | None = None
) -> str:
    """Exchange the current refresh token for a new access token (Clover OAuth v2).

    Task-safe: only one refresh per store runs at a time via an asyncio.Lock. Persists the
    new (access_token, refresh_token) pair to the token store and returns the new
    access token.

    Clover refresh tokens are SINGLE-USE — each refresh invalidates the old
    refresh token and issues a new one, so we always read the latest refresh
    token from the store and write the new pair back.

    `failed_token` is the access token that just received a 401. If the store
    already holds a different (newer) access token, another coroutine refreshed
    while we waited for the lock — we reuse it rather than spending the
    single-use refresh token a second time.
    """
    async with _locks.setdefault(config.token_store, asyncio.Lock()):
        store = TokenStore(config.token_store)

        # In-process fast path: another coroutine here already refreshed.
        current = await asyncio.to_thread(store.load)
        stored_access = current.get("access_token")
        if stored_access and stored_access != failed_token:
            return stored_access

        async with _refresh_file_lock(config.token_store):
            # Re-read under the cross-process lock: another PROCESS may have
            # refreshed while we waited for the file lock. Same dedup check as
            # above, now covering replicas that share this token store.
            current = await asyncio.to_thread(store.load)
            stored_access = current.get("access_token")
            if stored_access and stored_access != failed_token:
                return stored_access

            # Latest refresh token wins (store, then env seed for the first refresh)
            refresh_token = current.get("refresh_token") or config.refresh_token

            # Once the grant exchange begins, finish persisting a valid rotation
            # even if the originating read is cancelled or times out.
            exchange = asyncio.create_task(
                _exchange_and_save(config, store, refresh_token, check_grant)
            )
            try:
                return await asyncio.shield(exchange)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await exchange
                raise


async def _exchange_and_save(
    config: Config, store: TokenStore, refresh_token: str, check_grant: Callable[[], None] | None
) -> str:
    payload = {"client_id": config.oauth_client_id, "refresh_token": refresh_token}
    if config.oauth_client_secret:
        payload["client_secret"] = config.oauth_client_secret
    async with httpx.AsyncClient(timeout=15) as http:
        if check_grant is not None:
            check_grant()
        try:
            resp = await http.post(
                _refresh_url(config), json=payload, headers={"Accept": "application/json"}
            )
        except httpx.RequestError:
            raise RuntimeError(
                "Clover token refresh failed. Check the grant before retrying."
            ) from None
        raise_for_status(resp, context="OAuth token refresh", auth_mode="oauth_refresh")
        try:
            pair = token_pair(resp.json())
        except ValueError:
            raise RuntimeError("Invalid Clover OAuth response. Check the grant.") from None
    await asyncio.to_thread(store.save, pair)
    return pair["access_token"]
