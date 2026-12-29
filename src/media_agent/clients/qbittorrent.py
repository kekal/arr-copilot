"""qBittorrent. There is deliberately no function that deletes a torrent."""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import qbittorrentapi

from ..errors import ServiceError

log = logging.getLogger(__name__)
NAME = "qBittorrent"
# A few refused logins ban the address for an hour, so after one the server does not even try for a while.
SILENCE = 15 * 60


# Old versions keep switched-off files in this subfolder and show it in the name.
UNWANTED = ".unwanted"


@dataclass(frozen=True)
class File:
    name: str
    size: int
    wanted: bool
    progress: float


class QbittorrentClient:
    def __init__(self, url: str, username: str, password: str):
        self._client = qbittorrentapi.Client(
            host=url, username=username, password=password, REQUESTS_ARGS={"timeout": (5, 30)}
        )
        # The library keeps one session, which is not made for parallel calls.
        self._lock = asyncio.Lock()
        self._refused: ServiceError | None = None
        self._silent_until = 0.0

    def _refuse(self, reason: str, next_step: str) -> ServiceError:
        step = f"{next_step}. The server does not log in again for {SILENCE // 60} minutes after this or until its restart"
        self._refused, self._silent_until = ServiceError(NAME, reason, step), time.monotonic() + SILENCE
        return self._refused

    async def _call(self, function: Callable[..., Any], **kwargs: Any) -> Any:
        async with self._lock:
            if self._refused and time.monotonic() < self._silent_until:
                raise ServiceError(NAME, self._refused.reason, self._refused.next_step)
            try:
                return await asyncio.to_thread(function, **kwargs)
            except qbittorrentapi.LoginFailed as error:
                raise self._refuse(
                    "did not accept the login",
                    "Check QBITTORRENT_USERNAME and QBITTORRENT_PASSWORD, and also the port in QBITTORRENT_URL: "
                    "it must be the port of the web interface from the settings of qBittorrent",
                ) from error
            except qbittorrentapi.Forbidden403Error as error:
                raise self._refuse(
                    "has banned the login for a while after failed attempts",
                    "Wait an hour or restart qBittorrent",
                ) from error
            except qbittorrentapi.NotFound404Error as error:
                raise ServiceError(NAME, "has no such torrent", "Check the list in downloads", status=404) from error
            except qbittorrentapi.UnsupportedMediaType415Error as error:
                raise ServiceError(NAME, "did not accept the .torrent file", "Choose another release") from error
            except qbittorrentapi.APIError as error:
                log.warning("qBittorrent request failed: %s", type(error).__name__)
                raise ServiceError(
                    NAME, "is unavailable or returned an error", "Check that qBittorrent is running"
                ) from error

    async def version(self) -> str:
        return await self._call(self._client.app_version)

    async def torrents(self, category: str | None = None, hashes: list[str] | None = None) -> list[dict]:
        kwargs: dict[str, Any] = {"SIMPLE_RESPONSES": True}
        if category is not None:
            kwargs["category"] = category
        if hashes is not None:
            kwargs["torrent_hashes"] = [value.lower() for value in hashes]
        return await self._call(self._client.torrents_info, **kwargs)

    async def find(self, torrent_hash: str) -> dict | None:
        found = await self.torrents(hashes=[torrent_hash])
        return found[0] if found else None

    async def files(self, torrent_hash: str) -> list[tuple[str, int]]:
        """Paths inside the torrent and sizes, without the files the owner did not select."""
        return [(f.name, f.size) for f in await self.all_files(torrent_hash) if f.wanted]

    async def all_files(self, torrent_hash: str) -> list[File]:
        """Every file in the order of the torrent; empty while a magnet link has not got its list."""
        found = await self._call(self._client.torrents_files, torrent_hash=torrent_hash.lower(), SIMPLE_RESPONSES=True)
        return [
            File(
                "/".join(part for part in f["name"].split("/") if part != UNWANTED),
                f["size"],
                f.get("priority") != 0,
                f.get("progress") or 0,
            )
            for f in found
        ]

    async def switch_files(self, torrent_hash: str, positions: set[int], wanted: bool) -> None:
        """Download these files or not. Nothing is deleted from the disk."""
        if not positions:
            return
        await self._call(
            self._client.torrents_file_priority,
            torrent_hash=torrent_hash.lower(),
            file_ids=sorted(positions),
            priority=1 if wanted else 0,
        )
        # The answer has no result, so look at the files themselves.
        for _ in range(10):
            files = await self.all_files(torrent_hash)
            if all(files[i].wanted == wanted for i in positions):
                return
            await asyncio.sleep(0.5)
        raise ServiceError(NAME, "did not switch the files", "Look at the log of qBittorrent and repeat")

    async def log_records(self) -> list[dict]:
        return await self._call(self._client.log_main, SIMPLE_RESPONSES=True)

    async def comment(self, torrent_hash: str) -> str:
        properties = await self._call(
            self._client.torrents_properties, torrent_hash=torrent_hash.lower(), SIMPLE_RESPONSES=True
        )
        return properties.get("comment") or ""

    async def add(self, source: bytes | str, torrent_hash: str, category: str) -> dict | None:
        """Add a .torrent or a magnet link and wait for it to appear; None if it never does.

        The text of the answer proves nothing: old versions send errors with code 200.
        """
        data = {"torrent_files": source} if isinstance(source, bytes) else {"urls": source}
        await self._call(self._client.torrents_add, category=category, **data)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if found := await self.find(torrent_hash):
                return found
            await asyncio.sleep(0.5)
        return None
