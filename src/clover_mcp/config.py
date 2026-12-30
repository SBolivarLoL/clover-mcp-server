"""Configuration loading and region → base-URL resolution."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from clover_mcp.validation import validate_id

_REGION_PROD: dict[str, str] = {
    "na": "https://api.clover.com",
    "eu": "https://api.eu.clover.com",
    "la": "https://api.la.clover.com",
}
_SANDBOX_URL = "https://apisandbox.dev.clover.com"


def resolve_base_url(region: str, sandbox: bool) -> str:
    """Return the Clover REST base URL for the given region and environment.

    All non-US regions share the same sandbox URL — Clover provides one
    unified sandbox regardless of merchant's production region.
    """
    if sandbox:
        return _SANDBOX_URL
    try:
        return _REGION_PROD[region.lower()]
    except KeyError:
        valid = ", ".join(_REGION_PROD)
        raise ValueError(f"Unknown CLOVER_REGION {region!r}. Valid values: {valid}") from None


@dataclass(frozen=True)
class Config:
    merchant_id: str
    access_token: str = field(repr=False)
    region: str
    sandbox: bool
    auth_mode: str  # "token" | "oauth_refresh"
    # OAuth refresh fields (required only in oauth_refresh mode)
    refresh_token: str = field(repr=False)
    oauth_client_id: str
    oauth_client_secret: str = field(repr=False)
    token_store: Path
    # ── v2: remote/hosted transport + multi-merchant (all opt-in; defaults keep
    # the local stdio single-merchant behaviour unchanged) ──────────────────────
    transport: str = "stdio"  # "stdio" | "http"
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    http_path: str = "/mcp"
    multi_merchant: bool = False
    # Explicit opt-in when an upstream platform exclusively owns HTTP authentication.
    managed_auth: bool = False
    # Layer-1 OAuth (MCP authorization). We are a *resource server only* — these
    # point at an external Authorization Server / IdP. Required in http mode.
    auth_issuer: str = ""
    auth_jwks_uri: str = ""
    auth_audience: str = ""
    auth_scopes: tuple[str, ...] = ()
    auth_write_scope: str = "clover:write"
    public_url: str = ""  # this server's externally-reachable https URL (the OAuth resource)
    # Which validated-token claim carries the Clover merchant id (multi-merchant).
    merchant_claim: str = "clover_merchant_id"
    merchant_store: Path = Path("~/.config/clover-mcp/merchants.json")
    # Use the issuer's stable subject unless another claim is explicitly selected.
    tenant_claim: str = ""
    # Multi-tenant on a gateway platform (e.g. Horizon authenticates at the edge
    # and forwards an identity HTTP header, not a token). If set, the tenant key is
    # read from this request header instead of the token claim.
    tenant_header: str = ""
    # SECURITY: routing tenants by a forwarded header is only safe if the gateway
    # STRIPS any client-supplied copy of that header — otherwise a client can spoof
    # it and read another merchant's data. This must be set to true to opt in, after
    # verifying the gateway strips it (see docs/SECURITY.md). Fail-closed default.
    trust_identity_header: bool = False
    # Global kill switch: when true every write tool is refused before any HTTP
    # call. For cautious merchants, demos, and incident response. Enforced at the
    # tool boundary and again in client._send.
    read_only: bool = False
    # Interactive confirmation cannot be replaced by a tool argument in this mode.
    require_elicitation: bool = True
    # Write-velocity guard: at most `write_limit_count` write-tool calls per
    # `write_limit_window_s` seconds, per tenant. Stops an agent-gone-wrong from
    # doing 30 price changes in a minute. 0 disables the guard. Enforced at the
    # write choke point in client._send.
    write_limit_count: int = 10
    write_limit_window_s: int = 300
    base_url: str = field(init=False)

    def __post_init__(self) -> None:
        if self.merchant_id:
            validate_id(self.merchant_id, "CLOVER_MERCHANT_ID")
        object.__setattr__(self, "base_url", resolve_base_url(self.region, self.sandbox))

    @property
    def merchant_base(self) -> str:
        return f"{self.base_url}/v3/merchants/{self.merchant_id}"


def token_store_path(*, sandbox: bool) -> Path:
    """Keep sandbox and production credentials separate unless explicitly configured."""
    default = "sandbox-tokens.json" if sandbox else "tokens.json"
    value = os.getenv("CLOVER_TOKEN_STORE", "").strip()
    return Path(value or f"~/.config/clover-mcp/{default}").expanduser()


def load_config() -> Config:
    """Load and validate configuration from environment variables."""
    # Load .env here (not at import) so merely importing this module never pulls
    # a developer's real credentials into os.environ — tests import config freely.
    load_dotenv()

    errors: list[str] = []

    def require(name: str) -> str:
        val = os.getenv(name, "").strip()
        if not val:
            errors.append(f"  • {name} is required but not set")
        return val

    def optional(name: str, default: str = "") -> str:
        return os.getenv(name, default).strip()

    def truthy(name: str, default: str = "false") -> bool:
        value = optional(name, default).lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value not in ("0", "false", "no", "off"):
            errors.append(f"  • {name} must be a boolean (true or false)")
        return False

    def integer(name: str, default: int, *, minimum: int, maximum: int | None = None) -> int:
        raw = optional(name, str(default)) or str(default)
        try:
            value = int(raw)
        except ValueError:
            errors.append(f"  • {name} must be an integer, got {raw!r}")
            return default
        if value < minimum and maximum is not None:
            errors.append(f"  • {name} must be between {minimum} and {maximum}, got {value}")
            return default
        if value < minimum:
            qualifier = "zero or greater" if minimum == 0 else "greater than zero"
            errors.append(f"  • {name} must be {qualifier}, got {value}")
            return default
        if maximum is not None and value > maximum:
            errors.append(f"  • {name} must be between {minimum} and {maximum}, got {value}")
            return default
        return value

    transport = optional("CLOVER_TRANSPORT", "stdio").lower()
    multi_merchant = truthy("CLOVER_MULTI_MERCHANT")
    managed_auth = truthy("CLOVER_MANAGED_AUTH")
    if managed_auth and transport == "http":
        errors.append("  • CLOVER_MANAGED_AUTH cannot be combined with CLOVER_TRANSPORT=http")
    http_path = optional("CLOVER_HTTP_PATH", "/mcp")
    if (
        not http_path.startswith("/")
        or any(part in ("", ".", "..") for part in http_path[1:].split("/"))
        or any(not (ch.isascii() and (ch.isalnum() or ch in "/_.-~")) for ch in http_path)
    ):
        errors.append("  • CLOVER_HTTP_PATH must be an absolute endpoint path such as /mcp")
    tenant_header = optional("CLOVER_TENANT_HEADER")
    trust_identity_header = truthy("CLOVER_TRUST_IDENTITY_HEADER")
    read_only = truthy("CLOVER_READ_ONLY")
    require_elicitation = truthy("CLOVER_REQUIRE_ELICITATION", "true")
    write_scope = optional("CLOVER_AUTH_WRITE_SCOPE", "clover:write")
    if (
        not write_scope
        or not write_scope.isascii()
        or not write_scope.isprintable()
        or any(ch in write_scope for ch in (" ", '"', "\\", ","))
    ):
        errors.append("  • CLOVER_AUTH_WRITE_SCOPE must be a single, nonempty scope")
    http_port = integer("CLOVER_HTTP_PORT", 8000, minimum=1, maximum=65535)
    write_limit_count = integer("CLOVER_WRITE_LIMIT_COUNT", 10, minimum=0)
    write_limit_window_s = integer("CLOVER_WRITE_LIMIT_WINDOW_S", 300, minimum=1)

    if not multi_merchant and (
        tenant_header or optional("CLOVER_TENANT_CLAIM") or trust_identity_header
    ):
        errors.append("  • Tenant routing requires CLOVER_MULTI_MERCHANT=true")
    if trust_identity_header and not tenant_header:
        errors.append("  • CLOVER_TRUST_IDENTITY_HEADER requires CLOVER_TENANT_HEADER")
    if tenant_header.lower() in {"authorization", "proxy-authorization", "cookie", "x-api-key"}:
        errors.append("  • CLOVER_TENANT_HEADER must not be a credential header")
    if tenant_header and optional("CLOVER_TENANT_CLAIM"):
        errors.append("  • Choose only one of CLOVER_TENANT_HEADER and CLOVER_TENANT_CLAIM")
    if transport not in ("stdio", "http"):
        errors.append(f"  • CLOVER_TRANSPORT must be 'stdio' or 'http', got {transport!r}")

    # SECURITY: routing tenants by a forwarded HTTP header is a spoofing risk unless
    # the gateway strips client-supplied copies. This is NOT a hard startup error —
    # the server must still boot so the `whoami` diagnostic works (it's the tool you
    # run for the header-spoofing test in docs/SECURITY.md). The actual fail-closed
    # enforcement is at request time in remote.request_tenant_key, which refuses
    # every DATA path unless CLOVER_TRUST_IDENTITY_HEADER=true. A startup WARNING is
    # emitted in server._check_permissions (consistent with the permission self-check).
    # multi_merchant routes by the authenticated request's identity, so it needs an
    # auth layer — either ours (CLOVER_TRANSPORT=http + IdP) or a managed platform
    # like FastMCP Cloud / Horizon (which provides auth even with transport unset).
    # If no token reaches the server it fails closed per request (no tenant → no
    # data), so it's safe on any transport; we don't gate it here.

    # In multi-merchant mode the merchant id and Clover token come from the
    # validated request token + per-merchant store, not from these env vars.
    merchant_id = (
        optional("CLOVER_MERCHANT_ID") if multi_merchant else require("CLOVER_MERCHANT_ID")
    )
    if merchant_id:
        try:
            validate_id(merchant_id, "CLOVER_MERCHANT_ID")
        except ValueError as exc:
            errors.append(f"  • {exc}")
    access_token = optional("CLOVER_ACCESS_TOKEN")
    region = optional("CLOVER_REGION", "na")
    sandbox = truthy("CLOVER_SANDBOX")
    auth_mode = optional("CLOVER_AUTH_MODE", "token").lower()

    if auth_mode not in ("token", "oauth_refresh"):
        errors.append(f"  • CLOVER_AUTH_MODE must be 'token' or 'oauth_refresh', got {auth_mode!r}")

    refresh_token = optional("CLOVER_REFRESH_TOKEN")
    oauth_client_id = optional("CLOVER_OAUTH_CLIENT_ID")
    oauth_client_secret = optional("CLOVER_OAUTH_CLIENT_SECRET")
    token_store = token_store_path(sandbox=sandbox)
    for credential, value in (("ACCESS_TOKEN", access_token), ("REFRESH_TOKEN", refresh_token)):
        if value and (
            not value.isascii() or not value.isprintable() or any(c.isspace() for c in value)
        ):
            errors.append(f"  • CLOVER_{credential} must contain a single token")

    if multi_merchant:
        # Per-merchant Clover creds live in the merchant store, keyed by the id
        # resolved from each request's validated token — nothing to validate here.
        pass
    elif auth_mode == "token":
        if not access_token:
            errors.append("  • CLOVER_ACCESS_TOKEN is required when CLOVER_AUTH_MODE=token")
    elif auth_mode == "oauth_refresh":
        # Tokens may live in the 0600 token store (written by
        # scripts/get_sandbox_token.py) rather than env — so they never need to be
        # printed or pasted. Only require what the store can't supply.
        from clover_mcp.auth import TokenStore  # local import avoids any import cycle

        stored = TokenStore(token_store).load()
        if not access_token and not stored.get("access_token"):
            errors.append(
                "  • CLOVER_ACCESS_TOKEN is required (or run scripts/get_sandbox_token.py "
                "to populate the token store)"
            )
        if not refresh_token and not stored.get("refresh_token"):
            errors.append("  • CLOVER_REFRESH_TOKEN is required (or populate the token store)")
        if not oauth_client_id:
            errors.append(
                "  • CLOVER_OAUTH_CLIENT_ID is required when CLOVER_AUTH_MODE=oauth_refresh"
            )
        # CLOVER_OAUTH_CLIENT_SECRET is optional: Clover's v2 refresh accepts
        # client_id + refresh_token alone (confirmed on a live sandbox). It's sent
        # in the refresh body only when provided (auth.py), so an operator whose
        # app requires it can set it — but no one is forced to handle a secret the
        # refresh doesn't use.

    # validate region (triggers ValueError we convert to config error)
    try:
        resolve_base_url(region, sandbox)
    except ValueError as exc:
        errors.append(f"  • {exc}")

    if errors:
        msg = "clover-mcp configuration errors:\n" + "\n".join(errors)
        raise RuntimeError(msg)

    scopes_raw = optional("CLOVER_AUTH_SCOPES").replace(",", " ").split()
    merchant_store = Path(
        optional("CLOVER_MERCHANT_STORE", "~/.config/clover-mcp/merchants.json")
    ).expanduser()

    return Config(
        merchant_id=merchant_id,
        access_token=access_token,
        region=region,
        sandbox=sandbox,
        auth_mode=auth_mode,
        refresh_token=refresh_token,
        oauth_client_id=oauth_client_id,
        oauth_client_secret=oauth_client_secret,
        token_store=token_store,
        transport=transport,
        http_host=optional("CLOVER_HTTP_HOST", "127.0.0.1"),
        http_port=http_port,
        http_path=http_path,
        managed_auth=managed_auth,
        multi_merchant=multi_merchant,
        auth_issuer=optional("CLOVER_AUTH_ISSUER"),
        auth_jwks_uri=optional("CLOVER_AUTH_JWKS_URI"),
        auth_audience=optional("CLOVER_AUTH_AUDIENCE"),
        auth_scopes=tuple(scopes_raw),
        auth_write_scope=write_scope,
        public_url=optional("CLOVER_PUBLIC_URL"),
        merchant_claim=optional("CLOVER_MERCHANT_CLAIM", "clover_merchant_id"),
        merchant_store=merchant_store,
        tenant_claim=optional("CLOVER_TENANT_CLAIM"),
        tenant_header=tenant_header,
        trust_identity_header=trust_identity_header,
        read_only=read_only,
        require_elicitation=require_elicitation,
        write_limit_count=write_limit_count,
        write_limit_window_s=write_limit_window_s,
    )
