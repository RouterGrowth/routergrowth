"""The server's front page. The open-source router serves the API (/v1), MCP (/mcp) and
OAuth (/oauth); the hosted website at routergrowth.com is not part of it."""

from fastapi import APIRouter

router = APIRouter()


@router.get("/", include_in_schema=False)
def index() -> dict:
    return {
        "name": "RouterGrowth router",
        "api": "/v1",
        "mcp": "/mcp",
        "api_reference": "/api-reference",
        "health": "/healthz",
        "source": "https://github.com/RouterGrowth/routergrowth",
    }
