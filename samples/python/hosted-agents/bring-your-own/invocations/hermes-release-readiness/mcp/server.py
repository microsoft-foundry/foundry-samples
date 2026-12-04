"""Local stdio MCP server for Hermes."""

from mcp.server.fastmcp import FastMCP

from foundry_client import FoundryClient

mcp = FastMCP("foundry-release-readiness")


@mcp.tool()
async def submit_release_review(
    request_id: str,
    release_name: str,
    change_summary: str,
    verification_evidence: str,
    known_risks: str,
    rollback_plan: str,
) -> dict[str, str]:
    """Submit release evidence and return a job and invocation handle."""
    client = FoundryClient.from_environment()
    return await client.submit_release_review(
        request_id,
        release_name,
        change_summary,
        verification_evidence,
        known_risks,
        rollback_plan,
    )


@mcp.tool()
async def get_release_review(invocation_id: str) -> dict[str, str]:
    """Retrieve the status or completed draft for a Foundry invocation."""
    client = FoundryClient.from_environment()
    return await client.get_release_review(invocation_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
