"""v2 remote/hosted plumbing: layer-1 OAuth (resource server), multi-merchant.

This is the glue around FastMCP's built-in auth. FastMCP acts as an OAuth 2.1
*resource server*: it validates bearer JWTs against an external Authorization
Server (the operator's IdP) and auto-serves Protected Resource Metadata
(RFC 9728). We never see user credentials and issue no tokens ourselves.

In multi-tenant mode each request is mapped to one Clover merchant by the
authenticated identity in its validated token (for a managed platform like
FastMCP Cloud / Horizon that's the user's email/subject, not a merchant id).
That identity keys a tenant map (env blob or file) holding the merchant's
credentials, from which we build a request-scoped client.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from clover_mcp.config import Config


def build_auth_provider(config: Config) -> Any | None:
    """Return a FastMCP auth provider for http mode, or None for stdio.

    Security gate: a network-reachable MCP server MUST authenticate. We act as an
    OAuth 2.1 *resource server* — validating JWTs against the operator's IdP and
    publishing Protected Resource Metadata (RFC 9728) so MCP clients can discover
    where to get a token. All three of jwks_uri (validation), issuer (the AS to
    advertise), and public_url (this server's resource identity) are required.
    """
    if config.transport != "http":
        return None

    if config.managed_auth or config.tenant_header:
        raise RuntimeError(
            "Self-hosted HTTP requires validated JWT claims. Use CLOVER_TENANT_CLAIM "
            "instead of a gateway identity header and disable CLOVER_MANAGED_AUTH."
        )

    required = {
        "CLOVER_AUTH_JWKS_URI": config.auth_jwks_uri,
        "CLOVER_AUTH_ISSUER": config.auth_issuer,
        "CLOVER_PUBLIC_URL": config.public_url,
    }
    missing = [name for name, val in required.items() if not val]
    if missing:
        raise RuntimeError(
            "CLOVER_TRANSPORT=http requires layer-1 OAuth (resource server). Missing: "
            + ", ".join(missing)
            + ". Refusing to serve an unauthenticated remote MCP server."
        )

    for name, url in required.items():
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or "*" in parts.netloc
            or "%" in parts.netloc
            or parts.username is not None
            or parts.fragment
            or parts.query
            or "\\" in url
            or any(part in (".", "..") for part in parts.path.split("/"))
            or any(ch.isspace() for ch in url)
        ):
            raise RuntimeError(
                f"{name} must be an HTTPS URL without credentials, query or fragment"
            )

    # Match the protected resource advertised by FastMCP, including its path.
    # An explicit IdP-specific audience always takes precedence.
    audience = config.auth_audience
    if not audience:
        audience = f"{config.public_url.rstrip('/')}/{config.http_path.lstrip('/')}"
        print(
            "CLOVER_AUTH_AUDIENCE unset. Requiring the public MCP endpoint URL as the audience.",
            file=sys.stderr,
        )

    # Imported lazily so stdio installs never pay for the auth stack.
    from fastmcp.server.auth import AccessToken, RemoteAuthProvider
    from fastmcp.server.auth.providers.jwt import JWTVerifier

    class AccessTokenVerifier(JWTVerifier):
        async def verify_token(self, token: str) -> AccessToken | None:
            # Keep validation of the signature, issuer, audience and scopes in
            # FastMCP. Its generic verifier permits tokens without an expiry.
            verified = await super().verify_token(token)
            if verified is None:
                return None
            claims = verified.claims
            now = time.time()
            expiry = claims.get("exp")
            if type(expiry) is not int or expiry <= now:
                return None
            if "nbf" in claims and (type(claims["nbf"]) is not int or claims["nbf"] > now):
                return None
            return verified

    scopes = list(config.auth_scopes) or None
    verifier = AccessTokenVerifier(
        jwks_uri=config.auth_jwks_uri,
        issuer=config.auth_issuer,
        audience=audience,
        required_scopes=scopes,
    )
    # Pydantic coerces the issuer str into AnyHttpUrl at runtime; a list[Any]
    # local keeps mypy happy without a type-ignore.
    authorization_servers: list[Any] = [config.auth_issuer]
    return RemoteAuthProvider(
        token_verifier=verifier,
        authorization_servers=authorization_servers,
        base_url=config.public_url,
        scopes_supported=list(dict.fromkeys((*config.auth_scopes, config.auth_write_scope))),
        resource_name="Clover POS MCP",
    )


# ── Multi-tenant (phase 2) ────────────────────────────────────────────────────
# A "tenant" is one authenticated principal mapped to one Clover merchant + its
# credentials. The tenant map is keyed by a value pulled from the request's
# validated token — for FastMCP Cloud / Horizon that's the *user* identity
# (email / subject), since the platform authenticates org users, not merchants.
#
# The map is loaded from (in increasing precedence):
#   1. CLOVER_MERCHANT_STORE — a JSON file (self-host, where disk persists)
#   2. CLOVER_TENANTS_JSON   — a JSON blob in an env var (Horizon: env survives
#      restarts even though the filesystem does not)
# Each entry: {"merchant_id", "access_token", "auth_mode"?, "refresh_token"?,
#              "region"?, "sandbox"?}. Use a permanent Clover API token
# (auth_mode "token", the default here) so no refresh-to-disk is needed.


def _tenant_map(raw: str, source: str) -> dict[str, Any]:
    """Reject ambiguous or malformed provisioning instead of silently choosing an entry."""

    def unique(entries: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in entries:
            if key in result:
                raise RuntimeError(f"{source} contains duplicate JSON keys")
            result[key] = value
        return result

    try:
        data = json.loads(raw, object_pairs_hook=unique)
    except ValueError:
        raise RuntimeError(f"{source} is not valid JSON") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"{source} must be a JSON object")
    return data


def load_tenants(config: Config) -> dict[str, Any]:
    """Load the tenant map (file store overlaid by the env blob)."""
    tenants: dict[str, Any] = {}

    try:
        raw = config.merchant_store.read_text(encoding="utf-8")
    except FileNotFoundError:
        pass  # An env-only deployment needs no file.
    except (OSError, UnicodeError):
        raise RuntimeError("Cannot read CLOVER_MERCHANT_STORE") from None
    else:
        tenants.update(_tenant_map(raw, "CLOVER_MERCHANT_STORE"))

    raw = os.getenv("CLOVER_TENANTS_JSON", "").strip()
    if raw:
        tenants.update(_tenant_map(raw, "CLOVER_TENANTS_JSON"))

    return tenants


def tenant_key(claims: dict[str, Any] | None, subject: str | None, claim_name: str) -> str:
    """The identity value that selects a tenant.

    Default to the validated subject. Never silently switch identity namespaces
    based on the presence or absence of a claim on an individual request.
    """
    claims = claims or {}
    claim = claim_name or "sub"
    if claim == "email" and claims.get("email_verified") is not True:
        raise PermissionError(
            "Email routing requires a verified email claim (email_verified=true)."
        )
    value = claims.get(claim, subject if claim == "sub" else None)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise PermissionError(
            f"Authenticated token carries no tenant identity ({claim!r}). "
            "Configure CLOVER_TENANT_CLAIM to a claim your IdP/platform actually sets."
        )
    return value


def _tenant_secret(entry: dict[str, Any], inline_key: str, env_key: str) -> str:
    """Resolve a tenant credential, preferring a per-tenant secret reference.

    SECURITY: an entry can carry the token inline ("access_token") OR name an env
    var that holds it ("access_token_env"). The env reference lets each merchant's
    token be injected as its own secret (k8s/Horizon secret, secret-manager mount)
    instead of aggregating every merchant's plaintext token in one CLOVER_TENANTS_JSON
    blob — per-tenant credential isolation. The env reference wins when both are set.
    """
    env_name = entry.get(env_key)
    if env_key in entry:
        if not isinstance(env_name, str) or not env_name.strip() or "\0" in env_name:
            raise PermissionError(f"Invalid {env_key} reference")
        val = os.getenv(env_name, "").strip()
        if not val:
            raise PermissionError(f"Tenant credential from {env_key} is unset/empty.")
    else:
        val = entry.get(inline_key, "")
    if (
        not isinstance(val, str)
        or not val.isascii()
        or any(c.isspace() or not c.isprintable() for c in val)
    ):
        raise PermissionError(f"Invalid tenant {inline_key}")
    return val


def tenant_config(base: Config, tenants: dict[str, Any], key: str) -> Config:
    """Build a request-scoped single-merchant Config from the tenant entry."""
    entry = tenants.get(key)
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("merchant_id"), str)
        or not entry["merchant_id"]
    ):
        raise PermissionError(
            "No Clover merchant provisioned for this identity. Check CLOVER_TENANTS_JSON."
        )
    auth_mode = entry.get("auth_mode", "token")
    if auth_mode not in ("token", "oauth_refresh"):
        raise PermissionError("Invalid tenant auth_mode. Expected 'token' or 'oauth_refresh'.")
    sandbox = entry.get("sandbox", base.sandbox)
    if not isinstance(sandbox, bool):
        raise PermissionError("Tenant sandbox must be a JSON boolean.")
    access_token = _tenant_secret(entry, "access_token", "access_token_env")
    refresh_token = _tenant_secret(entry, "refresh_token", "refresh_token_env")
    region = entry.get("region", base.region)
    oauth_client_id = entry.get("oauth_client_id", base.oauth_client_id)
    oauth_client_secret = entry.get("oauth_client_secret", base.oauth_client_secret)
    if not isinstance(region, str) or not region.strip():
        raise PermissionError("Invalid tenant region.")
    if not isinstance(oauth_client_id, str) or not isinstance(oauth_client_secret, str):
        raise PermissionError("Invalid tenant OAuth client credentials.")
    if auth_mode == "token" and not access_token:
        raise PermissionError("Tenant requires access_token in token auth mode.")
    missing_oauth = [
        name
        for name, value in (("refresh_token", refresh_token), ("oauth_client_id", oauth_client_id))
        if not value
    ]
    if auth_mode == "oauth_refresh" and missing_oauth:
        raise PermissionError(
            f"Tenant oauth_refresh configuration is missing: {', '.join(missing_oauth)}."
        )

    # Isolate each tenant's token store so oauth_refresh rotation can't clobber or
    # leak between tenants. A sanitized identity is not an identity: punctuation
    # and case can collide on both POSIX and Windows paths. Bind the filename to
    # the complete, case-sensitive tenant and merchant/environment tuple instead.
    store_identity = json.dumps(
        {
            "tenant": key,
            "merchant_id": str(entry["merchant_id"]),
            "region": region.lower(),
            "sandbox": sandbox,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    identity_digest = hashlib.sha256(store_identity).hexdigest()[:32]
    token_store = base.merchant_store.parent / f"tokens-v2-{identity_digest}.json"
    try:
        return dataclasses.replace(
            base,
            merchant_id=str(entry["merchant_id"]),
            access_token=access_token,
            auth_mode=auth_mode,
            refresh_token=refresh_token,
            oauth_client_id=oauth_client_id,
            oauth_client_secret=oauth_client_secret,
            region=region,
            sandbox=sandbox,
            token_store=token_store,
            multi_merchant=False,  # the per-tenant config is single-merchant
        )
    except ValueError:
        raise PermissionError(
            "Tenant configuration is invalid. Check merchant ID and region."
        ) from None


# HTTP headers a gateway commonly forwards the authenticated identity in. Used
# only to surface candidate values in `whoami`; the actual one is configured via
# CLOVER_TENANT_HEADER once you see which your platform sends.
_IDENTITY_HEADERS = frozenset(
    {
        "x-forwarded-user",
        "x-forwarded-email",
        "x-forwarded-preferred-username",
        "x-auth-request-user",
        "x-auth-request-email",
        "x-auth-request-preferred-username",
        "x-authenticated-user",
        "x-authenticated-userid",
        "x-user",
        "x-user-id",
        "x-user-email",
        "remote-user",
        "x-remote-user",
        "x-ms-client-principal-name",
        "x-goog-authenticated-user-email",
        # FastMCP Cloud / Horizon gateway-injected identity
        "horizon-user-email",
        "horizon-user-id",
        "horizon-actor-email",
        "fastmcp-cloud-user",
        "fastmcp-cloud-actor",
    }
)


def _request_token() -> Any:
    from fastmcp.server.dependencies import get_access_token

    return get_access_token()


def request_authorized(config: Config, *, write: bool = False) -> bool:
    """Recheck the current request, never a token cached on a merchant client."""
    if config.transport != "http":
        return True
    token = _request_token()
    scopes = getattr(token, "scopes", None)
    expires_at = getattr(token, "expires_at", None)
    return (
        type(expires_at) is int
        and expires_at > time.time()
        and isinstance(scopes, list)
        and all(scope in scopes for scope in config.auth_scopes)
        and (not write or config.auth_write_scope in scopes)
    )


def _request_headers() -> dict[str, str]:
    """Preserve ambiguity. A plain dict conversion silently picks a repeated value."""
    from fastmcp.server.dependencies import get_http_request

    try:
        request = get_http_request()
    except RuntimeError:  # No HTTP request under stdio
        return {}
    headers: dict[str, str] = {}
    for name, value in request.headers.items():
        name = name.lower()
        # Empty values can never select a tenant. Never choose first or last.
        headers[name] = "" if name in headers else value
    return headers


def request_tenant_key(config: Config) -> str:
    """Resolve the tenant identity for the current request.

    Two sources: an HTTP header (CLOVER_TENANT_HEADER — for gateway platforms like
    Horizon that authenticate at the edge and forward identity as a header), or a
    validated token claim (a custom IdP). Fails closed if neither yields anything.

    A server-validated token claim is cryptographically stronger than a forwarded
    header (which can be spoofed unless the gateway strips client copies). Header
    routing therefore requires the explicit CLOVER_TRUST_IDENTITY_HEADER opt-in.
    """
    if config.tenant_header:
        # SECURITY (defense in depth — also enforced at config load): never route by
        # a forwarded header unless the operator has opted in after verifying the
        # gateway strips client-supplied copies of it.
        if not config.trust_identity_header:
            raise PermissionError(
                f"Refusing to route by the {config.tenant_header!r} header: "
                "CLOVER_TRUST_IDENTITY_HEADER is not set. A forwarded header can be "
                "spoofed unless the gateway strips client copies (see docs/SECURITY.md)."
            )
        headers = _request_headers()
        value = headers.get(config.tenant_header.lower())
        if not value or value.strip() != value or "," in value:
            raise PermissionError(
                f"Request has no {config.tenant_header!r} header to identify the tenant."
            )
        return str(value)

    token = _request_token()
    if token is None:
        raise PermissionError(
            "No authenticated identity on request: no validated token, and "
            "CLOVER_TENANT_HEADER is not set. Run `whoami` to see what your platform forwards."
        )
    return tenant_key(
        getattr(token, "claims", None), getattr(token, "subject", None), config.tenant_claim
    )


def auth_context(config: Config, tenants: dict[str, Any]) -> dict[str, Any]:
    """Non-secret view of the current request's auth, for the `whoami` tool.

    Returns the authenticated identity, the *names* of available claims (never
    their values), scopes, and whether a tenant is provisioned for it. This is
    how you discover what identity the platform (e.g. Horizon) actually provides
    so you can key CLOVER_TENANTS_JSON correctly.
    """
    headers = _request_headers()
    # Header NAMES are safe to surface; show VALUES only for known identity headers
    # (never authorization/cookie). This reveals what a gateway forwards.
    identity_headers = {
        k: v
        for k, v in headers.items()
        if k.lower() in _IDENTITY_HEADERS
        and v
        and len(v) <= 320
        and v.isprintable()
        and not any(ch in v for ch in ",{}[]")
    }
    token = _request_token()

    # Preview the exact resolution a tool would do (header source or token claim).
    try:
        key: str | None = request_tenant_key(config)
    except PermissionError:
        key = None

    out: dict[str, Any] = {
        "authenticated": token is not None,
        "http_header_names": sorted(headers),
        "identity_headers": identity_headers,
        "tenant_key_source": config.tenant_header or config.tenant_claim or "sub",
        "resolved_tenant_key": key,
        "tenant_provisioned": bool(key and key in tenants),
    }

    # SECURITY: when routing by a forwarded header, surface whether it's trusted and
    # how to verify the gateway strips client-supplied copies (header-spoofing test).
    if config.tenant_header:
        out["header_identity_trusted"] = config.trust_identity_header
        out["spoofing_check"] = (
            f"Header routing on {config.tenant_header!r}. From an EXTERNAL client, connect "
            f"and send a forged '{config.tenant_header}: spoof@test.invalid' header, then call "
            "whoami. If the value in identity_headers comes back as 'spoof@test.invalid', the gateway is "
            "NOT stripping the header — do NOT set CLOVER_TRUST_IDENTITY_HEADER. See docs/SECURITY.md."
        )

    if config.transport == "http":
        out["write_scope"] = config.auth_write_scope
        out["write_scope_granted"] = request_authorized(config, write=True)
    out["read_only"] = config.read_only
    out["require_elicitation"] = config.require_elicitation
    if token is not None:
        claims = getattr(token, "claims", None) or {}
        subject = claims.get("sub", getattr(token, "subject", None))
        out["subject"] = subject if isinstance(subject, str) else None
        out["claim_keys"] = sorted(claims.keys())
        out["scopes"] = list(getattr(token, "scopes", None) or [])

    if key is None:
        out["note"] = (
            "No tenant identity resolved. Set CLOVER_TENANT_HEADER to the header that "
            "carries your identity (see identity_headers / http_header_names) — or "
            "CLOVER_TENANT_CLAIM if your platform forwards a validated token."
        )
    return out
