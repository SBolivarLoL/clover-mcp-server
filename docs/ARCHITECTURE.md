# Architecture

clover-mcp is a FastMCP server with strict separation of concerns: each module
does one job (see [CLAUDE.md](../CLAUDE.md)). Tools are thin orchestrators —
**validate → call the client → shape the response** — and each tool returns only its allowed fields. Authorized responses can still contain personal data.

## System diagram

```mermaid
flowchart TB
    Client["MCP client<br/>(Claude · Cursor · ChatGPT)"]

    subgraph Transport
        direction LR
        Stdio["stdio<br/>local · single merchant"]
        Http["Streamable HTTP<br/>remote · single/multi-tenant"]
    end
    Client --> Stdio
    Client --> Http

    Http -->|"bearer JWT / gateway header"| Auth["remote.py — OAuth 2.1 resource server<br/>JWKS · issuer · audience (RFC 8707)<br/>RFC 9728 PRM · fail-closed tenant routing"]

    subgraph Server["FastMCP server (server.py) — 4 capability layers"]
        direction LR
        Tools["Tools<br/>38 reads · 13 guarded writes"]
        AI["AI tools<br/>5 · ctx.sample"]
        Prompts["Prompts<br/>6 workflows"]
        Res["Resource<br/>clover://capabilities"]
    end
    Stdio --> Server
    Auth --> Server

    Tools --> Orch
    AI --> Orch
    subgraph Orch["Tool orchestrators — tools/*.py (thin)"]
        direction LR
        Merchant[merchant] --- Inventory[inventory] --- Orders[orders]
        Reporting[reporting] --- Customers[customers] --- Employees[employees]
    end

    Orch --> Shaping["shaping.py — allowlist projection<br/>strips card · PIN · bank · href"]
    Orch --> CClient["client.py — CloverClient<br/>retries · pagination · 401→refresh"]
    Shaping --> CClient
    CClient --> Obs["observability.py<br/>audit · OTel spans · latency"]
    CClient -->|HTTPS| Clover[("Clover REST API<br/>region / sandbox")]

    Config["config.py — env · ranges · region→URL"] -. configures .-> Server
    AuthLife["auth.py — token lifecycle<br/>atomic 0600 store · off-loop I/O"] -. tokens .-> CClient
    Confirm["confirm.py — elicitation guard"] -. gates writes .-> Tools
    Window["windowing.py · formatting.py"] -. dates · money .-> Reporting
```

## Request flow (a guarded write)

```mermaid
sequenceDiagram
    participant C as MCP client
    participant S as server.py (tool)
    participant G as confirm.py
    participant K as client.py
    participant O as observability.py
    participant API as Clover API

    C->>S: set_item_price_cents(item, new, expected)
    S->>S: validate bounds and check write permissions
    S->>G: confirm_write(...)
    G-->>C: request approval (interactive by default)
    C-->>G: accept
    G->>K: recheck the current identity and write grant
    S->>K: acquire the client write lock and GET the current price
    K->>API: GET /items/{id}
    API-->>K: current price
    S->>S: refuse if the expected price differs
    S->>K: PUT /items/{id}
    K->>K: recheck authority and the write budget
    K->>API: PUT once
    API-->>K: status and response
    K->>O: audit method, path and status
    K-->>S: shaped item
    S-->>C: {ok, item}
```

## Modules (one job each)

| Module | Concern | Must not |
|---|---|---|
| `config.py` | env, numeric/range validation, region→URL | make HTTP calls |
| `auth.py` | token lifecycle, refresh, atomic 0600 store (file I/O off-loop) | business logic |
| `remote.py` | OAuth resource server, validated fail-closed tenant routing | know about resources |
| `client.py` | HTTP transport, read retries, pagination, write limits | implement business logic |
| `runtime.py` | manage client lifetimes, recheck grants, probe permissions | register tools |
| `validation.py` | check resource IDs and page bounds | make network calls |
| `shaping.py` | allowlist projection, PII removal | know tools or auth |
| `windowing.py` | date chunking, ms conversion | know HTTP |
| `formatting.py` | money & time display | know the API |
| `observability.py` | audit, OTel spans, latency | swallow errors |
| `confirm.py` | write confirmation (elicitation) | perform I/O |
| `tools/*.py` | orchestrate one user action | duplicate HTTP/shaping |
| `server.py` | register tools/prompts/resources, run | business logic |

## Key design choices

- **Response allowlists.** Shapers keep only named fields, so a new sensitive
  Clover field can't leak by default — enforced by a contract test and re-checked
  on live data by the [eval](eval.md).
- **Writes are a privilege.** Every write has `dry_run`, input validation, and
  confirmation. Price, stock and name changes check the expected value, and
  creates add duplicate/parent checks where applicable. Only reads can be
  retried automatically. A write can have an unknown outcome after a disconnect.
  Self-hosted HTTP requires a live token on every Clover request. The server
  rechecks write scope after approval and before dispatch. It checks the grant
  again after waiting on a token-store lock. Once a single-use exchange has
  started, cancellation still allows its result to be saved.
- **Tenant selection.** In multi-tenant mode the merchant
  is derived from the validated identity, never a client-supplied value; header
  routing is fail-closed until verified (see [SECURITY.md](SECURITY.md)).
- **Tenant configuration is validated at resolution time.** Tenant auth mode,
  required credentials, region, and the JSON boolean `sandbox` value are checked
  before a scoped Clover client is cached, preventing malformed tenant records
  from silently changing environments or sending empty credentials.
- **OAuth refresh does not block request scheduling on disk.** Cross-process
  `flock` serializes single-use refresh-token rotation, while token-store reads
  and atomic writes during refresh run in worker threads. Guards are per token store.
- **Audit logging** is enabled by default. Latency events and OpenTelemetry export are optional.
