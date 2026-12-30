"""Exercise the installed CLI through MCP without provisioning any Clover credentials."""

import json
import shutil
import sys
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport


async def test_stdio_discovery_and_unmapped_identity(tmp_path: Path) -> None:
    cli = shutil.which("clover-mcp", path=str(Path(sys.executable).parent))
    assert cli, "Install the project before testing its console entry point"
    transport = StdioTransport(
        command=cli,
        args=[],
        cwd=tmp_path,
        env={
            "PYTHON_DOTENV_DISABLED": "1",
            "CLOVER_MULTI_MERCHANT": "true",
            "CLOVER_READ_ONLY": "true",
            "CLOVER_MERCHANT_STORE": str(tmp_path / "merchants.json"),
            "CLOVER_TENANTS_JSON": "{}",
        },
    )
    async with Client(transport, timeout=15) as client:
        tools = await client.list_tools()
        identity = await client.call_tool("whoami", {})
        assert identity.structured_content["tenant_provisioned"] is False
        assert identity.structured_content["read_only"] is True
        assert identity.structured_content["require_elicitation"] is True
        assert len(await client.list_prompts()) == 6
        resource = await client.read_resource("clover://capabilities")
        caps = json.loads(resource[0].text)
        assert set(caps["read_tools"] + caps["write_tools"]) == {t.name for t in tools}
        assert len(tools) == 56
        denied = await client.call_tool("get_merchant_info", {}, raise_on_error=False)
        assert denied.is_error
        assert "No authenticated identity" in denied.content[0].text
