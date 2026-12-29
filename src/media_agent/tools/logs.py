"""logs."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult
from pydantic import Field

from .. import instructions
from ..compact import Redactor
from ..pages import cut
from ..services import Services
from .search import READ

Source = Literal["media-agent", "sonarr", "jackett", "qbittorrent"]
MESSAGE = 600
SCANNED = 1000
PROBLEMS = {"WARN", "WARNING", "ERROR", "FATAL", "CRITICAL"}
QBITTORRENT_LEVELS = {1: "INFO", 2: "INFO", 4: "WARNING", 8: "CRITICAL"}


def register(mcp: MCPServer, services: Services) -> None:
    @mcp.tool("logs", description=instructions.TOOLS["logs"], annotations=READ, structured_output=False)
    async def logs(
        ctx: Context,
        source: Annotated[Source, Field(description="Whose log. media-agent is this server itself")],
        lines: Annotated[int, Field(ge=1, le=200, description="How many of the last records to show")] = 50,
        problems_only: Annotated[bool, Field(description="Only warnings and errors")] = False,
        contains: Annotated[
            str | None, Field(description="Only records with this text, in any case of letters")
        ] = None,
    ) -> CallToolResult:
        return await services.run(ctx, "logs", lambda job: read(services, source, lines, problems_only, contains))


async def read(services: Services, source: Source, lines: int, problems_only: bool, contains: str | None) -> dict:
    records = await RECORDS[source](services)
    records.sort(key=lambda r: r["time"])
    found = [
        r
        for r in records
        if (not problems_only or r["level"].upper() in PROBLEMS)
        and (not contains or contains.casefold() in f"{r['from']} {r['message']}".casefold())
    ]
    return {
        "source": source,
        "scanned": len(records),
        "scanned_since": stamp(records[0]["time"]) if records else None,
        "found": len(found),
        "lines": [line(r, services.redactor) for r in found[-lines:]],
        "hint": "The time is in UTC, the newest records are at the bottom" if found else "No records fit",
    }


def line(record: dict, redactor: Redactor) -> str:
    # Hidden before the lines are joined: a cookie lasts to the end of its line, not of the whole record.
    text = " ".join(redactor.log_text(record["message"]).split())
    origin = f" {record['from']}:" if record["from"] else ""
    return f"{stamp(record['time'])} {record['level'].upper()}{origin} {cut(text, MESSAGE)}"


def stamp(time: datetime) -> str:
    return time.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


async def own(services: Services) -> list[dict]:
    return list(services.journal.records)


async def sonarr(services: Services) -> list[dict]:
    return [
        {
            "time": datetime.fromisoformat(r["time"]),
            "level": r.get("level") or "",
            "from": r.get("logger") or "",
            "message": " ".join(filter(None, (r.get("message"), r.get("exception")))),
        }
        for r in await services.sonarr.log_records(SCANNED)
    ]


async def jackett(services: Services) -> list[dict]:
    return [
        {
            "time": datetime.fromisoformat(r["When"]),
            "level": r.get("Level") or "",
            "from": "",
            "message": r.get("Message") or "",
        }
        for r in await services.jackett.log_records()
    ]


async def qbittorrent(services: Services) -> list[dict]:
    return [
        {
            "time": datetime.fromtimestamp(r["timestamp"] / (1000 if r["timestamp"] > 10**11 else 1), UTC),
            "level": QBITTORRENT_LEVELS.get(r["type"], "INFO"),
            "from": "",
            "message": r["message"],
        }
        for r in (await services.qbittorrent.log_records())[-SCANNED:]
    ]


RECORDS = {"media-agent": own, "sonarr": sonarr, "jackett": jackett, "qbittorrent": qbittorrent}
