"""Downloads of tracker pages and .torrent files, with limits on size and redirects."""

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from .errors import ServiceError

MAX_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 5
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible)", "Accept-Language": "ru,en;q=0.8"}


@dataclass(frozen=True)
class Page:
    status: int
    content: bytes
    content_type: str


def origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port or {"http": 80, "https": 443}.get(parts.scheme)


async def is_internal(host: str) -> bool:
    """Whether the name leads to anything but a public address."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False  # The request itself will report the unknown host.
    return any(not ipaddress.ip_address(item[4][0].split("%")[0]).is_global for item in found)


class Web:
    def __init__(self, trusted: str, service_urls: tuple[str, ...]):
        """`trusted` is the Jackett address: the only internal target allowed for a redirect."""
        self._trusted = origin(trusted)
        self._service_hosts = {origin(url)[1] for url in service_urls}
        self._client = httpx.AsyncClient(follow_redirects=False, headers=HEADERS)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(self, url: str, timeout: float) -> Page | str:
        """The final page, or a magnet link if a redirect leads to one."""
        try:
            async with asyncio.timeout(timeout):
                return await self._fetch(url)
        except TimeoutError:
            raise ServiceError("Tracker", f"did not answer in {timeout:.0f} s", "Repeat later") from None
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise ServiceError(
                "Tracker", f"the page is unavailable ({type(error).__name__})", "Repeat later"
            ) from error

    async def _fetch(self, url: str) -> Page | str:
        for hop in range(MAX_REDIRECTS + 1):
            if url.lower().startswith("magnet:"):
                return url
            scheme, host, _ = target = origin(url)
            if scheme not in ("http", "https") or not host:
                raise ServiceError("Tracker", "the address is neither http nor https", "Choose another release")
            # The first address comes from the search itself and may be on a service host.
            allowed = target == self._trusted or (hop == 0 and host in self._service_hosts)
            if not allowed and await is_internal(host):
                raise ServiceError(
                    "Tracker",
                    "the address leads into the internal network, the request was refused",
                    "Choose another release",
                )
            async with self._client.stream("GET", url, timeout=None) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ServiceError("Tracker", "the answer is larger than 10 MB", "Choose another release")
                    chunks.append(chunk)
                return Page(response.status_code, b"".join(chunks), response.headers.get("content-type", ""))
        raise ServiceError("Tracker", "too many redirects", "Choose another release")
