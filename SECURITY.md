# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| 0.x (pre-release) | Yes |

## What the server trusts

- **Local stdio** trusts the process launching the server. The default entry point denies HTTP tool access. A managed gateway deployment requires explicit opt-in and a private backend.
- **Self-hosted HTTP** validates signed, expiring access tokens against the configured issuer, audience and scopes. A writer needs an additional scope. Configure identity routing and verify gateway isolation using the [deployment guide](docs/DEPLOY.md).
- **Clover credentials** belong in a secret manager or private environment. Keep each rotating token store private and backed by persistent storage. The server calls Clover and, for self-hosted HTTP, the configured identity provider for verification keys.
- **Merchant information** can include names, contact details, notes and sales. Tool responses use explicit field allowlists to omit card details, employee PINs and banking fields. Free text can still contain sensitive data or instructions. Sampling tools send selected information to the connected client's model.
- **Changes to merchant data** require approval by default. Read-only mode disables mutations. The server exposes no payment capture, charge creation, refunds, voids or record deletion. Concurrent edits from other processes or devices remain possible.
- **Logging and integrations** require operator controls. Protect audit logs, tracing collectors, MCP clients and model-provider records. See [operational safeguards and limitations](docs/SECURITY.md).

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Report privately to: **mikeldev62@gmail.com**

Include:
- Description of the vulnerability
- Steps to reproduce
- Impact assessment
- Suggested fix (optional)

You will receive an acknowledgement within 72 hours. We aim to patch and release within 14 days for critical issues.
