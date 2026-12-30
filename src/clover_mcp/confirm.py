"""Layer 4 — mid-tool write confirmation via MCP elicitation.

Guarded-write tools call `confirm_write()` after validation and before the
mutating request. It asks the user to approve through the client's elicitation
UI (`ctx.elicit`). This is the MCP-native guardrail for writes — preferred over
relying only on `dry_run` and the client's own prompting.

The operator can require elicitation even when a caller supplies confirm=True.
Failure or refusal during a prompt never grants approval.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastmcp.server.elicitation import AcceptedElicitation

if TYPE_CHECKING:
    from fastmcp import Context

    from clover_mcp.client import CloverClient


async def confirm_write(
    client: CloverClient, ctx: Context | None, message: str, *, confirm: bool
) -> tuple[bool, str]:
    """Return (approved, how). `how` is one of: explicit_confirm, elicited_accept,
    elicited_declined, elicitation_unsupported, no_context.

    A literal boolean override is for trusted clients with their own approval UI."""
    if confirm is True and not client.require_elicitation:
        return True, "explicit_confirm"
    if ctx is None:
        return False, "no_context"
    try:
        # No response payload needed — a yes/no accept/decline is all we want.
        result = await ctx.elicit(message, response_type=None)
    except Exception:  # noqa: BLE001 — capability absent / transport error → fail closed
        return False, "elicitation_unsupported"
    if isinstance(result, AcceptedElicitation):
        # A long prompt can outlive a token or a merchant assignment. This
        # guards both post-approval duplicate checks and the mutation itself.
        client.check_grant(write=True)
        return True, "elicited_accept"
    return False, "elicited_declined"


def confirmation_required(how: str) -> dict[str, object]:
    """Standard refusal payload when a write was not confirmed."""
    return {
        "ok": False,
        "reason": "confirmation_required",
        "how": how,
        "message": (
            "Write not performed. Do not retry without fresh user approval. "
            "Use an MCP client with elicitation support to approve the change."
        ),
    }
