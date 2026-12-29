"""set_site_cookie."""

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import Field

from .. import instructions
from ..errors import ServiceError
from ..services import Services


def register(mcp: MCPServer, services: Services) -> None:
    @mcp.tool(
        "set_site_cookie",
        description=instructions.TOOLS["set_site_cookie"],
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True),
        structured_output=False,
    )
    async def set_site_cookie(
        site: Annotated[str, Field(min_length=1, description="Address of the site or of the release page")],
        cookie: Annotated[
            str, Field(max_length=8000, description="The line the person has sent, unchanged. Empty: forget the cookie")
        ],
    ) -> CallToolResult:
        try:
            address, saved = services.cookies.put(site, cookie)
        except ServiceError as error:
            return services.answer(error.payload(), is_error=True)
        kept = bool(services.cookies.header(address))
        # What a guest saw is not worth remembering any more.
        services.descriptions.forget(address)
        return services.answer(
            {
                "site": address,
                "state": "kept" if kept else "forgotten",
                "survives_a_restart": saved,
                "hint": "Call release_details again for the releases of this site" if kept else None,
            }
        )
