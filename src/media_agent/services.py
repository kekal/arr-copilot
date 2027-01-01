"""Everything a tool needs, and the common way to run one."""

import base64
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, ImageContent, TextContent

from .clients.guides import Guides
from .clients.jackett import JackettClient
from .clients.qbittorrent import QbittorrentClient
from .clients.sonarr import SonarrClient
from .compact import Redactor
from .config import Config
from .cookies import Cookies
from .errors import ServiceError
from .jobs import Job, Jobs
from .journal import Journal
from .media import Media
from .orders import Orders
from .pages import Descriptions
from .plex import Plex
from .titles import Names
from .web import Web

log = logging.getLogger(__name__)
# JPEG pictures of a result; they follow the text of the answer and are not a part of it.
IMAGES = "_images"


@dataclass
class Services:
    config: Config
    redactor: Redactor
    sonarr: SonarrClient
    jackett: JackettClient
    qbittorrent: QbittorrentClient
    web: Web
    guides: Guides
    journal: Journal
    cookies: Cookies
    jobs: Jobs = field(default_factory=Jobs)
    descriptions: Descriptions = field(init=False)
    plex: Plex = field(init=False)
    media: Media = field(init=False)
    names: Names = field(init=False)
    orders: Orders = field(init=False)
    # Seconds of videos by path, size and time, see tools/order.py: a file is opened once.
    lengths: dict[tuple, float] = field(default_factory=dict)
    # Something the person has to know whatever they ask about, see gate.py.
    attention: str | None = None

    def __post_init__(self) -> None:
        self.descriptions = Descriptions(self.web.fetch)
        self.plex = Plex(self.web, self.config.plex_url)
        self.media = Media(self.config.media_folders)
        folder = self.config.state_folder
        self.orders = Orders(folder)
        self.names = Names(self.guides, Path(folder) / "titles.json" if folder else None)

    @classmethod
    def create(cls, config: Config) -> "Services":
        redactor = Redactor()
        redactor.add(config.mcp_token)
        # No answer is built from the password, and it may be a word that a path of a file has.
        redactor.add_for_logs(config.qbittorrent_password)
        cookies = Cookies(redactor, Path(config.state_folder) / "cookies.json" if config.state_folder else None)
        return cls(
            config=config,
            redactor=redactor,
            journal=Journal(redactor),
            cookies=cookies,
            sonarr=SonarrClient(config.sonarr_url, config.sonarr_api_key, redactor),
            jackett=JackettClient(config.jackett_url, config.jackett_api_key, redactor),
            qbittorrent=QbittorrentClient(
                config.qbittorrent_url, config.qbittorrent_username, config.qbittorrent_password
            ),
            guides=Guides(config.shikimori_url, config.wikidata_url, config.guide_pause),
            web=Web(
                config.jackett_url,
                (config.sonarr_url, config.jackett_url, config.jackett_url_for_sonarr, config.qbittorrent_url),
                config.flaresolverr_url,
                cookies,
                config.internal_sites,
            ),
        )

    async def close(self) -> None:
        await self.jackett.close()
        await self.web.close()
        await self.guides.close()

    async def check(self) -> None:
        """Write to the log which services answer; the server starts either way."""
        for name, probe in (
            ("Sonarr", self.sonarr.status),
            ("Jackett", self.jackett.trackers),
            ("qBittorrent", self.qbittorrent.version),
        ):
            try:
                answer = await probe()
                detail = {"Sonarr": lambda a: a["version"], "Jackett": lambda a: f"{len(a)} trackers"}.get(name, str)
                log.info("%s is available: %s", name, detail(answer))
            except ServiceError as error:
                log.warning("%s: %s. %s", name, error.reason, error.next_step)
            except Exception:
                log.exception("%s: check failed", name)

    def answer(self, value: Any, is_error: bool = False) -> CallToolResult:
        content: list = []
        # The result of a background job lies one level deeper.
        for holder in (value, value.get("result")) if isinstance(value, dict) else ():
            if isinstance(holder, dict) and IMAGES in holder:
                content += [
                    ImageContent(type="image", data=base64.b64encode(image).decode(), mime_type="image/jpeg")
                    for image in holder[IMAGES]
                ]
        if content:
            value = {k: without_images(v) for k, v in without_images(value).items()}
        return CallToolResult(content=[TextContent(type="text", text=self.redactor.dumps(value)), *content], is_error=is_error)

    async def run(
        self,
        ctx: Context,
        kind: str,
        work: Callable[[Job], Awaitable[Any]],
        key: Any = None,
        arguments: Any = None,
    ) -> CallToolResult:
        """Run a command; after 40 seconds it goes on in the background under a job_id.

        `key` is what two commands must not do at the same time, `arguments` everything else they were asked for.
        """
        try:
            job, _ = self.jobs.start(kind, work, key, arguments)
        except ServiceError as error:
            return self.answer(error.payload(), is_error=True)
        await self.jobs.wait(job, self.config.command_wait, reporter(ctx))
        if job.finished is None:
            job.shown = True
            return self.answer(
                {**job.progress(), "hint": "The command goes on, wait for the result through job_status"}
            )
        if not job.shown:
            self.jobs.discard(job)
        if job.error:
            return self.answer({**job.error.payload(), "warnings": job.warnings}, is_error=True)
        return self.answer(job.result)


def without_images(value: Any) -> Any:
    return {k: v for k, v in value.items() if k != IMAGES} if isinstance(value, dict) else value


def reporter(ctx: Context) -> Callable[[float, str], Awaitable[None]]:
    """Progress notifications; the library sends them only if the client passed a progressToken."""

    async def report(elapsed: float, message: str) -> None:
        await ctx.report_progress(elapsed, message=message)

    return report
