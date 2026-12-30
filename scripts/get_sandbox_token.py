#!/usr/bin/env python3
"""Provision a new Clover sandbox token store via a single local OAuth callback.

Set CLOVER_OAUTH_CLIENT_ID and CLOVER_OAUTH_CLIENT_SECRET. Register the exact
redirect URI http://localhost:8080. Use a fresh CLOVER_TOKEN_STORE path when
re-provisioning. The helper will never replace an existing token store.
"""

from __future__ import annotations

import contextlib
import http.server
import os
import secrets
import time
import urllib.parse
import webbrowser

import httpx
from dotenv import load_dotenv

from clover_mcp.auth import TokenStore, token_pair
from clover_mcp.config import resolve_base_url, token_store_path
from clover_mcp.validation import validate_id

REDIRECT_URI = "http://localhost:8080"
TOKEN_URL = resolve_base_url("na", sandbox=True) + "/oauth/v2/token"


def _authorize_url(client_id: str, state: str) -> str:
    return "https://sandbox.dev.clover.com/oauth/v2/authorize?" + urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "state": state,
        }
    )


def _callback(path: str, state: str) -> tuple[str, str] | None:
    """Ignore unmatched or ambiguous callbacks without echoing any request data."""
    try:
        parsed = urllib.parse.urlsplit(path)
        params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        return None
    if parsed.path != "/" or parsed.netloc or parsed.scheme or params.get("state") != [state]:
        return None
    if "error" in params:
        raise RuntimeError("Clover authorization was declined or failed.")
    codes = params.get("code", [])
    merchants = params.get("merchant_id", [""])
    if len(codes) != 1 or not codes[0].strip() or len(merchants) != 1:
        return None
    if merchants[0]:
        validate_id(merchants[0], "merchant_id")
    return codes[0], merchants[0]


def _authorize(client_id: str) -> tuple[str, str]:
    state = secrets.token_urlsafe(32)
    url = _authorize_url(client_id, state)
    result: tuple[str, str] | None = None
    failed = False

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 5  # a partial local HTTP request must not stall the callback forever

        def do_GET(self) -> None:
            nonlocal result, failed
            try:
                result = _callback(self.path, state)
            except (RuntimeError, ValueError):
                failed = True
            self.send_response(200 if result else 400)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(
                b"Return to the terminal." if result else b"Authorization not accepted."
            )

        def log_message(self, *args: object) -> None:
            # BaseHTTPRequestHandler normally logs the request line, including the code.
            pass

    with http.server.HTTPServer(("127.0.0.1", 8080), Handler) as server:
        print("Approve the sandbox app in your browser within 10 minutes.")
        opened = False
        with contextlib.suppress(webbrowser.Error, OSError):
            opened = webbrowser.open(url)
        if not opened:
            print("Open the following one-time consent URL locally:", url)
        deadline = time.monotonic() + 600
        while not result and not failed:
            server.timeout = deadline - time.monotonic()
            if server.timeout <= 0:
                raise SystemExit("Sandbox authorization timed out.")
            server.handle_request()

    if not result:
        raise SystemExit("Clover authorization declined or invalid.")
    return result


def main() -> None:
    load_dotenv()
    client_id = os.getenv("CLOVER_OAUTH_CLIENT_ID", "").strip()
    secret = os.getenv("CLOVER_OAUTH_CLIENT_SECRET", "").strip()
    if not client_id or not secret:
        raise SystemExit("Set CLOVER_OAUTH_CLIENT_ID and CLOVER_OAUTH_CLIENT_SECRET.")
    path = token_store_path(sandbox=True)
    if path.exists() or path.is_symlink():
        raise SystemExit("Store already exists. Set CLOVER_TOKEN_STORE to a new sandbox path.")
    code, merchant = _authorize(client_id)
    try:
        response = httpx.post(
            TOKEN_URL,
            json={"client_id": client_id, "client_secret": secret, "code": code},
            timeout=15,
            follow_redirects=False,
        )
        if not response.is_success:
            raise SystemExit(f"Sandbox exchange failed (HTTP {response.status_code}).")
        pair = token_pair(response.json())
    except (httpx.HTTPError, ValueError, RuntimeError):
        raise SystemExit("Sandbox exchange failed. No credentials were written.") from None
    try:
        TokenStore(path).save(pair, overwrite=False)
    except OSError:
        raise SystemExit("Could not create the token store. Check path and permissions.") from None

    print("Saved sandbox credentials to", path)
    print("Use CLOVER_SANDBOX=true and CLOVER_AUTH_MODE=oauth_refresh with this store.")
    if merchant:
        print(f"CLOVER_MERCHANT_ID={merchant}")


if __name__ == "__main__":
    main()
