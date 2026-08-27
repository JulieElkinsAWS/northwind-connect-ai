"""`uv run python -m mcp_server` — stdio MCP server over the Phase 3.3 tools."""

from dotenv import load_dotenv

from mcp_server.server import main

load_dotenv()

if __name__ == "__main__":
    main()
