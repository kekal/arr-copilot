"""The order of episodes on the public pages of watch.plex.tv. No login and no key: only what everybody sees."""

import asyncio
import json
import re
import time
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser

from .errors import ServiceError
from .web import Web

NAME = "Plex"
# With a dot between the parts: "PAW Patrol - Season 1 . Episode 7 - Pups Save the Circus", "PAW Patrol . Specials . Mighty Pups".
NUMBERED = re.compile(r"^.*? - [^\u2022]*? \d+ \u2022 [^\u2022]*? \d+ - (.+)$", re.DOTALL)
SPECIAL = re.compile(r"^.*? \u2022 [^\u2022]+ \u2022 (.+)$", re.DOTALL)
# The page carries the data of its scripts in pieces: self.__next_f.push([1,"..."]). Only there is the length of an episode.
PIECE = re.compile(r'self\.__next_f\.push\(\[1,("[^"\\]*(?:\\.[^"\\]*)*")\]\)')
LENGTH = re.compile(r"(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?")
REMEMBERED = 6 * 60 * 60
PAUSE = 2.0
TIMEOUT = 30


def episodes_of(html: str, slug: str, season: int) -> dict[int, str]:
    """The titles by the numbers; an empty title when the page writes it in an unfamiliar way."""
    address = re.compile(rf"/show/{re.escape(slug)}/season/{season}/episode/(\d+)/?(?:[?#].*)?$")
    found: dict[int, str] = {}
    for link in LexborHTMLParser(html).css("a[href*='/episode/']"):
        match = address.search(link.attributes.get("href") or "")
        label = (link.attributes.get("aria-label") or "").strip()
        if match:
            title = NUMBERED.match(label) or (SPECIAL.match(label) if season == 0 else None)
            # There are several links to one episode, and some have no text.
            found[int(match[1])] = title[1].strip() if title else found.get(int(match[1]), "")
    return dict(sorted(found.items()))


def minutes_of(html: str, slug: str, season: int) -> dict[int, int]:
    """The length of every episode in minutes, as far as the page states it: "11m", "1h 35m"."""
    data = ""
    for piece in PIECE.findall(html):
        try:
            data += json.loads(piece)
        except ValueError:
            continue
    marks = re.compile(
        rf'"url":"(?:/[\w-]+)?/show/{re.escape(slug)}/season/{season}/episode/(\d+)"|"id":"duration","content":"([^"]*)"|"url":"[^"]*/episode/'
    )
    found: dict[int, int] = {}
    episode = None
    for mark in marks.finditer(data):
        if mark[2] is None:
            # The length stands after the address of its episode; another show on the page has nothing to do with ours.
            episode = int(mark[1]) if mark[1] else None
        elif episode is not None and (length := LENGTH.fullmatch(mark[2].strip())) and any(length.groups()):
            found.setdefault(episode, int(length[1] or 0) * 60 + int(length[2] or 0))
            episode = None
    return found


def seasons_of(html: str, slug: str) -> list[int]:
    return sorted({int(n) for n in re.findall(rf"/show/{re.escape(slug)}/season/(\d+)", html)})


class Plex:
    """Pages are read one by one with a pause and remembered for some hours."""

    def __init__(self, web: Web, url: str):
        self._web = web
        self._url = url.rstrip("/")
        self._lock = asyncio.Lock()
        self._known: dict[str, tuple[float, str]] = {}
        self._free_at = 0.0

    def slug(self, address: str) -> str:
        """The name of the show in its address, with a language, a season or an episode after it or without."""
        try:
            parts, own = urlsplit(address.strip()), urlsplit(self._url)
            match = re.match(r"^(?:/[a-z]{2}(?:-[A-Za-z]{2,4})?)?/show/([\w-]+)", parts.path)
        except ValueError:
            match = None
        if not match or parts.netloc != own.netloc:
            raise ServiceError(
                NAME,
                "this is not an address of a show",
                f"Pass the address of the page like {self._url}/show/paw-patrol. Find it with a search on the web or ask the person",
            )
        return match[1]

    async def _page(self, path: str) -> str:
        async with self._lock:
            until, text = self._known.get(path, (0.0, ""))
            if time.monotonic() < until:
                return text
            await asyncio.sleep(max(0.0, self._free_at - time.monotonic()))
            try:
                # The language is fixed: the titles are compared with those of Sonarr, which are in English.
                answer = await self._web.fetch(f"{self._url}/en-GB/show/{path}", TIMEOUT)
            except ServiceError as error:
                raise ServiceError(NAME, error.reason, "Repeat later") from error
            finally:
                self._free_at = time.monotonic() + PAUSE
            if isinstance(answer, str) or answer.status != 200:
                code = "a redirect" if isinstance(answer, str) else f"code {answer.status}"
                raise ServiceError(
                    NAME,
                    f"answered with {code} to the page {path}",
                    "Check the address of the show" if code == "code 404" else "Repeat later",
                    status=None if isinstance(answer, str) else answer.status,
                )
            text = answer.content.decode("utf-8", "replace")
            if len(self._known) >= 60:
                self._known.clear()
            self._known[path] = (time.monotonic() + REMEMBERED, text)
            return text

    async def seasons(self, slug: str) -> list[int]:
        found = seasons_of(await self._page(slug), slug)
        if not found:
            raise changed(f"the page of {slug} names no seasons")
        return found

    async def episodes(self, slug: str, season: int) -> dict[int, str]:
        found = episodes_of(await self._page(f"{slug}/season/{season}"), slug, season)
        if not found:
            raise changed(f"the page of season {season} has no list of episodes")
        return found

    async def minutes(self, slug: str, season: int) -> dict[int, int]:
        """From the same page as the titles, which is remembered; empty when the site has changed this part of it."""
        return await asyncio.to_thread(minutes_of, await self._page(f"{slug}/season/{season}"), slug, season)


def changed(reason: str) -> ServiceError:
    return ServiceError(
        NAME, f"{reason}, the site may have changed", "Tell the person that the order could not be read, do not make it up"
    )
