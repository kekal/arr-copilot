"""Start of the server: access key, /health, MCP over Streamable HTTP."""

import asyncio
import contextlib
import hmac
import io
import json
import logging
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from importlib import resources
from typing import Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from . import gate, instructions
from .compact import RedactingFormatter, Redactor
from .config import Config, ConfigError, host_name, is_local
from .journal import Journal
from .pages import cut
from .services import Services
from .tools import copying, grab, imports, logs, order, rearranging, search, settings, sites

log = logging.getLogger(__name__)
SHUTDOWN_SECONDS = 5
# The extension holds no secrets: the access key is typed into the app.
EXTENSION = "/media-agent.mcpb"
OPEN_PATHS = {"/health", EXTENSION}
LOGGED = 1000


class Guard:
    """Only addresses of the local network, and `Authorization: Bearer <MCP_TOKEN>` for everything except OPEN_PATHS."""

    def __init__(self, app: ASGIApp, token: str, allowed_hosts: tuple[str, ...]):
        self._app = app
        self._allowed_hosts = allowed_hosts
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in OPEN_PATHS:
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
            if not is_local(host) and host_name(host) not in self._allowed_hosts:
                log.warning("Rejected a request to %s: not an address of the local network", one_line(repr(host)))
                await PlainTextResponse("Invalid Host header", 421)(scope, receive, send)
                return
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self._expected):
                sender = (scope.get("client") or ("unknown",))[0]
                log.warning("Rejected a request from %s: %s access key", sender, "wrong" if given else "no")
                response = PlainTextResponse("Unauthorized", 401, {"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        await self._app(scope, receive, send)


class LoggingServer(MCPServer):
    """Writes every command to the log: what was asked, how long it took, how the answer begins."""

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context | None = None) -> Any:
        started = time.monotonic()
        # Whatever the arguments are called: a cookie may come under a wrong name.
        hidden = arguments
        if name == "set_site_cookie":
            hidden = {key: value if key == "site" else "***" for key, value in arguments.items()}
        asked = one_line(json.dumps(hidden, ensure_ascii=False))
        try:
            result = await super().call_tool(name, arguments, context)
        except Exception as error:
            # The text of the error repeats the arguments.
            reason = type(error).__name__ if hidden is not arguments else one_line(str(error))
            log.warning("%s %s -> rejected: %s", name, asked, reason)
            raise
        text = "".join(getattr(part, "text", "") for part in getattr(result, "content", []))
        failed = getattr(result, "is_error", False)
        # The text of guide is always the same, and the log must not repeat itself.
        shown = f"{len(text)} characters" if name in ("guide", "logs") else one_line(text)
        log.log(
            logging.WARNING if failed else logging.INFO,
            "%s %s -> %s in %.1f s: %s", name, asked, "error" if failed else "ok", time.monotonic() - started, shown,
        )  # fmt: skip
        return result


def one_line(text: str) -> str:
    """Names of releases come from strangers and must not break the log into false records."""
    return cut(" ".join(text.split()), LOGGED)


def build_extension(url: str) -> bytes:
    """The installable extension for the Claude app: a zip with the manifest and the bridges."""
    folder = resources.files(__package__ or "media_agent") / "extension"
    manifest = json.loads((folder / "manifest.json").read_text("utf-8"))
    manifest["user_config"]["url"]["default"] = url
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=2))
        for name in ("bridge.ps1", "bridge.sh"):
            archive.writestr(name, (folder / name).read_bytes())
    return packed.getvalue()


def create_app(services: Services) -> ASGIApp:
    mcp = LoggingServer("media-agent", instructions=instructions.SERVER, log_level=None)
    for module in (search, grab, imports, copying, order, rearranging, settings, logs, sites):
        module.register(mcp, services)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    @mcp.custom_route(EXTENSION, methods=["GET"])
    async def extension(request: Request) -> Response:
        host = request.headers.get("host", "")
        if not is_local(host) and host_name(host) not in services.config.allowed_hosts:
            return PlainTextResponse("Invalid Host header", 421)
        # The address the person has just opened is the right one for the app too.
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
        scheme = "https" if scheme == "https" else "http"
        return Response(build_extension(f"{scheme}://{host}/mcp"), media_type="application/octet-stream")

    app = mcp.streamable_http_app(
        # No sessions: a restart of the container does not break the connection of the client.
        stateless_http=True,
        # Guard checks the host; the library still turns away requests from web pages by their Origin.
        transport_security=TransportSecuritySettings(validate_host=False),
    )
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(scope_app):
        # Long Sonarr searches hold a thread each; the default pool is small on a small machine.
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(32, "service"))
        check = asyncio.create_task(services.check())
        cut_short = asyncio.create_task(gate.look(services, strict=False))
        async with inner(scope_app) as state:
            yield state
        check.cancel()
        cut_short.cancel()
        await services.close()

    app.router.lifespan_context = lifespan
    return Guard(app, services.config.mcp_token, services.config.allowed_hosts)


def set_up_logging(level: str, redactor: Redactor, journal: Journal) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(RedactingFormatter(redactor))
    logging.basicConfig(level=level, handlers=[handler, journal], force=True)
    # These write every request address.
    for name in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(name).setLevel(max(logging.WARNING, logging.getLevelName(level)))


def main() -> None:
    try:
        config = Config.from_env()
    except ConfigError as error:
        sys.exit(f"The server has not started. {error}")
    services = Services.create(config)
    set_up_logging(config.log_level, services.redactor, services.journal)
    # One process: jobs live in its memory.
    uvicorn.run(
        create_app(services),
        host="0.0.0.0",
        port=config.port,
        log_config=None,
        access_log=False,
        timeout_graceful_shutdown=SHUTDOWN_SECONDS,
    )


if __name__ == "__main__":
    main()
