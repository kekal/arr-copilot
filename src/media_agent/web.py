"""Downloads of tracker pages and .torrent files, with limits on size and redirects."""

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from .cookies import Cookies
from .errors import ServiceError

log = logging.getLogger(__name__)

MAX_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 5
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible)", "Accept-Language": "ru,en;q=0.8"}
FLARESOLVERR_TIMEOUT = 120000  # milliseconds, maxTimeout of FlareSolverr
CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "cf-challenge",
    "cf-turnstile",
    "g-recaptcha",
    "h-captcha",
)

# FlareSolverr has one browser and handles one request at a time: serialise the calls,
# otherwise parallel details pile up in its queue and time out.
_flaresolverr_lock = asyncio.Lock()

import time

# cf_clearance lives 30 minutes by default; keep a 5 minute margin.
CLEARANCE_TTL = 25 * 60
# One clearance per host: cookie + the user agent that solved it.
_clearance: dict[str, tuple[str, str, float]] = {}  # host -> (cookie_header, user_agent, expires_at)


@dataclass(frozen=True)
class Page:
    status: int
    content: bytes
    content_type: str


def looks_like_challenge(content: bytes) -> bool:
    """Whether the content looks like a challenge page of Cloudflare."""
    text = content[:4096].decode("utf-8", "ignore").lower()
    return any(marker in text for marker in CHALLENGE_MARKERS)

def _cached_clearance(host: str) -> tuple[str, str] | None:
    """Return (cookie_header, user_agent) if a fresh clearance for `host` is cached."""
    entry = _clearance.get(host)
    if not entry:
        return None
    cookie, agent, expires = entry
    if time.monotonic() >= expires:
        _clearance.pop(host, None)
        return None
    return cookie, agent


def _store_clearance(host: str, cookie: str, agent: str) -> None:
    _clearance[host] = (cookie, agent, time.monotonic() + CLEARANCE_TTL)
    log.info("FlareSolverr: cached clearance for %s (ua=%s...)", host, agent[:40])


def _drop_clearance(host: str) -> None:
    if _clearance.pop(host, None):
        log.info("FlareSolverr: dropped stale clearance for %s", host)


async def flaresolverr_fetch(service: str, url: str) -> "Page | str":
    """Send the request to FlareSolverr at `service` and return the finished page or a magnet link.

    The HTML is what the browser got after the challenge. Repeating the request with its cookies is useless:
    cf_clearance is bound to the TLS fingerprint and the User-Agent of the browser, not to httpx.
    """
    endpoint = f"{service}/v1"
    payload = {"cmd": "request.get", "url": url, "maxTimeout": FLARESOLVERR_TIMEOUT}
    log.info("FlareSolverr: asking %s for %s", endpoint, shown(url))
    try:
        # httpx has its own 5 s timeout by default and it fires before the outer asyncio.timeout.
        http_timeout = FLARESOLVERR_TIMEOUT / 1000 + 15
        async with asyncio.timeout(FLARESOLVERR_TIMEOUT / 1000 + 20):
            async with _flaresolverr_lock:
                async with httpx.AsyncClient(timeout=http_timeout) as client:
                    response = await client.post(
                        endpoint, json=payload, headers={"Content-Type": "application/json"}
                    )
    except (httpx.HTTPError, TimeoutError) as error:
        log.warning("FlareSolverr request failed: %s: %s", type(error).__name__, error)
        raise ServiceError(
            "Tracker",
            f"FlareSolverr is unavailable ({type(error).__name__})",
            "Check that FlareSolverr is running and FLARESOLVERR_URL is right",
        ) from error

    if response.status_code != 200:
        log.warning("FlareSolverr answered with code %d: %r", response.status_code, response.text[:200])
        raise ServiceError(
            "Tracker",
            f"FlareSolverr answered with code {response.status_code}",
            "Repeat later or choose another release",
        )

    try:
        data = response.json()
    except ValueError as error:
        log.warning("FlareSolverr returned no JSON: %r", response.text[:200])
        raise ServiceError(
            "Tracker", "FlareSolverr did not return JSON", "Check the version of FlareSolverr"
        ) from error

    if data.get("status") != "ok":
        log.warning(
            "FlareSolverr did not solve the challenge for %s: %s", shown(url), data.get("message", "unknown")
        )
        raise ServiceError(
            "Tracker",
            f"FlareSolverr did not solve the challenge: {data.get('message', 'unknown')}",
            "Repeat later or choose another release",
        )

    solution = data.get("solution") or {}
    final_url = solution.get("url") or ""
    if final_url.lower().startswith("magnet:"):
        log.info("FlareSolverr: %s led to a magnet link", shown(url))
        return final_url
    # The browser follows redirects by itself, so its last address is checked like any other.
    if final_url and origin(final_url) != origin(url) and await is_internal(origin(final_url)[1]):
        raise refused(final_url)

    page = Page(
        status=solution.get("status", 200),
        content=(solution.get("response") or "").encode("utf-8"),
        # The text comes as UTF-8 whatever the page says about itself.
        content_type="text/html; charset=utf-8",
    )
    if len(page.content) > MAX_BYTES:
        raise ServiceError("Tracker", "the answer is larger than 10 MB", "Choose another release")
    log.info("FlareSolverr: %s solved, status %d, %d bytes", shown(url), page.status, len(page.content))

    # Cache the clearance for this host: cf_clearance + the user agent that solved it.
    host = origin(url)[1]
    cookies = solution.get("cookies") or []
    cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name") and c.get("value"))
    agent = solution.get("userAgent") or ""
    if cookie_header and agent:
        _store_clearance(host, cookie_header, agent)
    else:
        log.warning("FlareSolverr: no cookies or user agent for %s, cannot cache", shown(url))

    return page


def origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port or {"http": 80, "https": 443}.get(parts.scheme)


def shown(url: str) -> str:
    """The address for the log. Links to .torrent files carry personal keys, so of the query only page numbers stay."""
    parts = urlsplit(url)
    path = re.sub(r"(?<=/)[0-9a-fA-F]{32}(?=/|$)", "***", parts.path)
    numbers = re.findall(r"(?:^|&)((?:t|id)=\d+)(?=&|$)", parts.query)
    return f"{parts.hostname}{path}{'?' + '&'.join(numbers) if numbers else ''}"


def refused(url: str) -> ServiceError:
    log.warning("Refused to open %s: it leads into the internal network", shown(url))
    return ServiceError(
        "Tracker", "the address leads into the internal network, the request was refused", "Choose another release"
    )


def reached_internal(response: httpx.Response) -> bool:
    """Whether the connection has really gone to an internal address: a name may answer differently the second time."""
    stream = response.extensions.get("network_stream")
    address = stream.get_extra_info("server_addr") if stream else None
    return bool(address) and not ipaddress.ip_address(address[0].split("%")[0]).is_global


async def is_internal(host: str) -> bool:
    """Whether the name leads to anything but a public address."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False  # The request itself will report the unknown host.
    return any(not ipaddress.ip_address(item[4][0].split("%")[0]).is_global for item in found)


class Web:
    def __init__(self, trusted: str, service_urls: tuple[str, ...], flaresolverr: str = "",
                 cookies: Cookies | None = None, internal_sites: tuple[str, ...] = ()):
        """`trusted` is the Jackett address: the only internal target allowed for a redirect of a download."""
        self._flaresolverr = flaresolverr
        self._cookies = cookies
        self._trusted = origin(trusted)
        self._services = {origin(url) for url in service_urls}
        self._internal_sites = {origin(url) for url in internal_sites}
        self._client = httpx.AsyncClient(follow_redirects=False, headers=HEADERS)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(self, url: str, timeout: float, download: bool = False) -> Page | str:
        """The final page, or a magnet link if a redirect leads to one.

        Only a `download` may go to our own services, for a .torrent file through Jackett. The address of a page is
        written by strangers, and what the page says is shown to the agent.
        """
        try:
            async with asyncio.timeout(timeout):
                return await self._fetch(url, download)
        except TimeoutError:
            log.warning("%s did not answer in %.0f s", shown(url), timeout)
            raise ServiceError("Tracker", f"did not answer in {timeout:.0f} s", "Repeat later") from None
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            log.warning("%s is unavailable: %s", shown(url), type(error).__name__)
            raise ServiceError(
                "Tracker", f"the page is unavailable ({type(error).__name__})", "Repeat later"
            ) from error
        except ValueError as error:
            # A broken address, here or in a redirect.
            log.warning("An address that cannot be opened: %s", type(error).__name__)
            raise ServiceError("Tracker", "the address of the page is broken", "Rely on the title") from error

    async def _fetch(self, url: str, download: bool) -> Page | str:
        # What a site sets on the way to the page is forgotten after it: otherwise a session would outlive the cookie
        # that the person has taken back.
        session = httpx.Cookies()
        for hop in range(MAX_REDIRECTS + 1):
            if url.lower().startswith("magnet:"):
                return url
            scheme, host, _ = target = origin(url)
            if scheme not in ("http", "https") or not host:
                raise ServiceError("Tracker", "the address is neither http nor https", "Choose another release")
            own = download and (target == self._trusted or (hop == 0 and target in self._services))
            allowed = own or target in self._internal_sites
            if not allowed and await is_internal(host):
                raise refused(url)
            # Chosen anew after every redirect: a cookie never goes to another site.
            login = self._cookies.header(url) if self._cookies else {}
            if not login:
                request = httpx.Request("GET", url)
                session.set_cookie_header(request)
                login = {"Cookie": request.headers["cookie"]} if "cookie" in request.headers else {}
            self._client.cookies.clear()
            async with self._client.stream("GET", url, timeout=None, headers=login) as response:
                if not allowed and reached_internal(response):
                    raise refused(url)
                session.extract_cookies(response)
                if response.has_redirect_location:
                    url = urljoin(url, response.headers["location"])
                    continue
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ServiceError("Tracker", "the answer is larger than 10 MB", "Choose another release")
                    chunks.append(chunk)
                content = b"".join(chunks)
                content_type = response.headers.get("content-type", "")

                # Cloudflare challenge: try cached clearance first, then FlareSolverr.
                if response.status_code in (403, 503) and looks_like_challenge(content):
                    if not self._flaresolverr:
                        log.warning("Cloudflare challenge for %s, but flaresolverr is not configured", shown(url))
                        return Page(response.status_code, content, content_type)

                    host = origin(url)[1]
                    cached = _cached_clearance(host)
                    if cached:
                        cookie, agent = cached
                        log.info("Cloudflare challenge for %s, retrying with cached clearance", shown(url))
                        # One retry with the cached cookie and the user agent that solved it.
                        async with self._client.stream(
                            "GET", url, timeout=None,
                            headers={**HEADERS, "User-Agent": agent, "Cookie": cookie},
                        ) as retry:
                            if retry.is_redirect:
                                url = urljoin(url, retry.headers["location"])
                                continue
                            chunks2, size2 = [], 0
                            async for chunk in retry.aiter_bytes():
                                size2 += len(chunk)
                                if size2 > MAX_BYTES:
                                    raise ServiceError("Tracker", "the answer is larger than 10 MB", "Choose another release")
                                chunks2.append(chunk)
                            content2 = b"".join(chunks2)
                            if retry.status_code not in (403, 503) or not looks_like_challenge(content2):
                                log.info("FlareSolverr: cached clearance worked for %s", shown(url))
                                return Page(retry.status_code, content2, retry.headers.get("content-type", ""))
                        # The clearance was rejected: drop it and solve again.
                        _drop_clearance(host)
                        log.info("FlareSolverr: cached clearance rejected for %s, re-solving", shown(url))

                    log.info("Cloudflare challenge for %s, sending to FlareSolverr", shown(url))
                    return await flaresolverr_fetch(self._flaresolverr, url)

                if response.status_code >= 400:
                    log.warning("%s answered with code %d", shown(url), response.status_code)
                return Page(response.status_code, content, content_type)
        raise ServiceError("Tracker", "too many redirects", "Choose another release")
