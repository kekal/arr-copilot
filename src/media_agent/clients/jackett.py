"""Jackett: two requests for search, one for downloads, one for categories."""

import asyncio
import logging
import re
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit
from xml.etree import ElementTree

import httpx

from ..compact import Redactor
from ..errors import ServiceError

log = logging.getLogger(__name__)
NAME = "Jackett"
# "Jackett.Common.IndexerException: Exception (site): Login failed: Selector ... didn't match"
EXCEPTION = re.compile(r"^(?:[\w.]*Exception(?: \([^)]*\))?: )+")
SELECTOR = re.compile(r":? *Selector \".*didn't match.*$")


class JackettClient:
    def __init__(self, url: str, api_key: str, redactor: Redactor):
        self._url = url
        self._key = api_key
        self._configured_key = bool(api_key)
        self._redactor = redactor
        self._redactor.add(api_key)
        self._lock = asyncio.Lock()
        self._client = httpx.AsyncClient(timeout=30)

    async def close(self) -> None:
        await self._client.aclose()

    async def api_key(self, rejected: str | None = None) -> str:
        """Without JACKETT_API_KEY take the key from the Jackett settings, open when no admin password is set."""
        async with self._lock:
            if self._key and self._key != rejected:
                return self._key
            response = await self._admin("/api/v2.0/server/config")
            try:
                self._key = response.json()["api_key"]
            except (ValueError, KeyError, TypeError):
                raise ServiceError(
                    NAME, "asks for a password and gave no API key", "Set JACKETT_API_KEY in the settings of the server"
                ) from None
            self._redactor.add(self._key)
            return self._key

    async def _admin(self, path: str) -> httpx.Response:
        """A page of the web interface: the key is not enough, but without an admin password anyone gets in."""
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            try:
                await client.get(f"{self._url}/UI/Login")  # Gives the session cookie.
                return await client.get(f"{self._url}{path}")
            except httpx.HTTPError as error:
                raise unavailable(error) from error

    async def log_records(self) -> list[dict]:
        """The last 200 records, Jackett keeps no more in memory."""
        try:
            return [dict(record) for record in (await self._admin("/api/v2.0/server/logs")).json()]
        except (ValueError, TypeError):
            raise ServiceError(
                NAME,
                "did not give its log: it is behind the admin password",
                "Look at the log in the web interface of Jackett",
            ) from None

    async def _get(self, path: str, timeout: float = 30, **params: Any) -> httpx.Response:
        """All requests are reads: a failed connection is repeated at most twice."""
        key = await self.api_key()
        for attempt in range(1, 4):
            try:
                response = await self._client.get(
                    f"{self._url}{path}", params={"apikey": key, **params}, timeout=timeout
                )
            except httpx.TimeoutException as error:
                raise unavailable(error) from error
            except httpx.HTTPError as error:
                if attempt == 3:
                    raise unavailable(error) from error
                await asyncio.sleep(0.5 * attempt)
                continue
            if response.status_code == 401:
                if self._configured_key or attempt == 3:
                    raise ServiceError(NAME, "did not accept the API key", "Check JACKETT_API_KEY", status=401)
                key = await self.api_key(rejected=key)
                continue
            if response.status_code >= 400:
                raise ServiceError(
                    NAME,
                    f"answered with code {response.status_code}",
                    "Check the tracker in Jackett",
                    status=response.status_code,
                )
            return response
        raise AssertionError("unreachable")

    async def trackers(self) -> list[dict]:
        response = await self._get("/api/v2.0/indexers/all/results/torznab/api", t="indexers", configured="true")
        return [
            {
                "id": node.get("id"),
                "name": node.findtext("title"),
                "type": node.findtext("type"),
                "language": node.findtext("language"),
            }
            for node in parse_xml(response).iter("indexer")
        ]

    async def categories(self, tracker: str) -> list[int]:
        """Every category and subcategory of the tracker."""
        response = await self._get(f"/api/v2.0/indexers/{quote(tracker, safe='')}/results/torznab/api", t="caps")
        root = parse_xml(response)
        return sorted({int(node.get("id", "0")) for tag in ("category", "subcat") for node in root.iter(tag)} - {0})

    async def search(self, tracker: str, query: str, timeout: float) -> tuple[list[dict], str | None]:
        """Releases of one tracker and the error it reported, if any."""
        response = await self._get(
            f"/api/v2.0/indexers/{quote(tracker, safe='')}/results", timeout=timeout, query=query
        )
        try:
            data = response.json()
            errors = [item["Error"].splitlines()[0] for item in data["Indexers"] if item.get("Error")]
            if errors:
                log.warning("Jackett, tracker %s: %s", tracker, errors[0])
            return data["Results"], short_error(errors[0]) if errors else None
        except (ValueError, KeyError, TypeError) as error:
            raise ServiceError(
                NAME, "returned an answer that makes no sense", "Check the tracker in Jackett"
            ) from error

    def local_link(self, url: str) -> str:
        """Sonarr may know Jackett by another address: keep the path, use ours."""
        parts = urlsplit(url)
        if "/dl/" in parts.path and "jackett_apikey" in parse_qs(parts.query):
            path = parts.path[parts.path.index("/dl/") :]
            return f"{self._url}{path}?{parts.query}"
        return url


def short_error(text: str) -> str:
    """The reason without the names of classes; the whole text is in the log."""
    text = SELECTOR.sub("", EXCEPTION.sub("", text)).strip() or text
    # This is how Jackett reports its own limit of 100 seconds.
    return "did not answer in time" if text == "A task was canceled." else text[:200]


def parse_xml(response: httpx.Response) -> ElementTree.Element:
    try:
        root = ElementTree.fromstring(response.content)
    except ElementTree.ParseError as error:
        raise ServiceError(NAME, "returned an answer that makes no sense", "Check the tracker in Jackett") from error
    if root.tag == "error":
        raise ServiceError(NAME, root.get("description", "error"), "Check the tracker in Jackett")
    return root


def unavailable(error: Exception) -> ServiceError:
    log.warning("Jackett request failed: %s", type(error).__name__)
    timed_out = isinstance(error, httpx.TimeoutException)
    return ServiceError(
        NAME, "did not answer in time" if timed_out else "is unavailable", "Check that Jackett is running and repeat"
    )
