"""FastMCP entry points. See docs/DEPLOY.md.

Self-hosted HTTP uses server.py:create_server with a configured issuer.
A managed platform uses server.py:mcp with CLOVER_MANAGED_AUTH=true only
behind an authenticating gateway. The default stdio object denies HTTP.
"""

from clover_mcp.server import create_server, mcp

__all__ = ["create_server", "mcp"]
