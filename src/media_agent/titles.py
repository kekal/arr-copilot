"""Which titles to search for. Translators invent freely, so the original title leads and a translation only helps."""

import asyncio
import json
import logging
import re
from pathlib import Path

from .clients.guides import Guides

log = logging.getLogger(__name__)
MAX_NAMES = 5
# The guides answer with pauses; what they have not said by then comes with the next answer.
GUIDES_WAIT = 20
CYRILLIC = re.compile(r"[\u0400-\u04ff]")
# "II", "2nd Season", "S2", "TV-2" at the end: trackers write the number of a season in their own way.
SEASON_SUFFIX = re.compile(r"(?i)[\s:,-]+(s\d+|season \d+|\d+(st|nd|rd|th) season|part \d+|tv-?\d*|i{2,3}|iv|\d)$")
LEADING_TAGS = re.compile(r"^(\s*\[[^\]]*\])+")
# The Japanese particle that everyone writes in their own way: "wo", "o", "o (wo)".
PARTICLE = re.compile(r"(?i)\s+(?:wo|o)(?=\s)(?:\s*\((?:wo|o)\))?\s+")
# Jackett may cut Cyrillic letters out of titles, and of a title in Russian only this is left: " E1-12 - 2026 DUB".
NAMELESS = re.compile(r"(?i)^[\W_]*(s\d+|e\d+|(19|20)\d\d)\b|^[\W_]*s\d+e\d+")
PARENTHESES = re.compile(r"\([^)]*\)")


def simple(title: str) -> str:
    # Russian titles are written with or without the dots over this letter.
    return re.sub(r"[\W_]+", " ", title.casefold().replace("\u0451", "\u0435")).strip()


def base(title: str) -> str:
    """The title without the number of the season."""
    while (shorter := SEASON_SUFFIX.sub("", title.strip())) != title.strip() and shorter:
        title = shorter
    return title.strip()


def covers(short: str, long: str) -> bool:
    """Trackers look for all words of a query, so a shorter title also finds everything the longer one does."""
    words = simple(short).split()
    return bool(words) and set(words) <= set(simple(long).split())


def common_part(title: str) -> str:
    """The longest piece of the title without the particle: one other letter in a query hides a release."""
    part = max(PARTICLE.split(title), key=len).strip()
    # A single word is found in too many other titles.
    return part if len(part.split()) > 1 else title


def looks_like(title: str, known: list[str]) -> bool:
    """Whether a release seems to be of a series with one of these titles. Another series may have the same words."""
    # A tracker finds a release by its name, so one that came without it was found by our query.
    if NAMELESS.match(title):
        return True
    words = f" {simple(title)} "
    return any(part and f" {part} " in words for part in (simple(common_part(base(name))) for name in known))


def known_titles(series: dict) -> list[str]:
    return [series["title"], *(t["title"] for t in series.get("alternateTitles") or [])]


def originals(series: dict) -> list[str]:
    """The English title and the other titles of Sonarr, without repeats and without numbers of seasons."""
    year = re.compile(r"\s*\(\d{4}\)$")
    found: list[str] = []
    for title in known_titles(series):
        title = base(year.sub("", title))
        if title and not any(simple(title) == simple(other) for other in found):
            found.append(title)
    return found


def search_names(asked: tuple[str, ...], series: dict) -> list[str]:
    """What to ask the trackers: the titles of the agent and always the original ones."""
    names: list[str] = []
    for name in map(common_part, [*asked, *originals(series)[:3]]):
        if any(covers(other, name) for other in names):
            continue
        names = [other for other in names if not covers(name, other)] + [name]
    return names[:MAX_NAMES]


def from_releases(titles: list[str], known: list[str]) -> list[str]:
    """Translated titles that trackers write next to a title we know: "Translated / Original [1-12]"."""
    wanted = {simple(base(title)) for title in known if not CYRILLIC.search(title)} - {""}
    found: dict[str, str] = {}
    for title in titles:
        # "[group] Names of the series [everything technical": only the names are needed.
        names = PARENTHESES.sub(" ", LEADING_TAGS.sub("", title).split("[")[0])
        parts = [base(re.sub(r"\s+", " ", part)) for part in re.split(r"\s/\s|\|", names)]
        if not any(simple(part) in wanted for part in parts):
            continue
        for part in parts:
            if CYRILLIC.search(part) and simple(part):
                found.setdefault(simple(part), part)
    return list(found.values())[:6]


async def from_guides(guides: Guides, series: dict) -> list[str]:
    """Russian titles of a series of the library. Anime is accepted only when its original title is the same."""
    known = {simple(base(title)) for title in known_titles(series)}
    anime = series.get("seriesType") == "anime" or (series.get("originalLanguage") or {}).get("name") == "Japanese"
    # One question is enough: the first title that is not the English one.
    queries = (originals(series)[1:2] or [series["title"]]) if anime else []
    by_id, *lists = await asyncio.gather(
        guides.by_tvdb_id(series["tvdbId"]) if series.get("tvdbId") else _nothing(), *(guides.anime(q) for q in queries)
    )
    found = [item["translated"] for items in lists for item in items if simple(base(item["original"])) in known]
    unique: dict[str, str] = {}
    for title in [*by_id, *found]:
        unique.setdefault(simple(base(title)), base(title))
    return list(unique.values())[:4]


class Names:
    """Russian titles of the series of the library. A title does not change, so it is asked for once and kept."""

    def __init__(self, guides: Guides, path: Path | None = None):
        self._guides = guides
        self._path = path
        self._known: dict[str, str] = {}
        self._asking: dict[str, asyncio.Task] = {}
        try:
            if path and path.exists():
                self._known = {str(k): str(v) for k, v in json.loads(path.read_text("utf-8")).items()}
        except (OSError, ValueError, AttributeError) as error:
            log.warning("The kept titles could not be read: %s", type(error).__name__)

    async def russian(self, wanted: list[tuple[dict, list[str]]]) -> dict[int, str]:
        """For every series and the titles of its releases, which often name both: the title by the id of the series."""
        for series, releases in wanted:
            key = str(series.get("tvdbId") or series["title"])
            if key in self._known or key in self._asking:
                continue
            own = [t for t in known_titles(series) if CYRILLIC.search(t)] or from_releases(releases, known_titles(series))
            if own:
                self._keep(key, own[0])
            else:
                self._asking[key] = asyncio.create_task(self._ask(key, series))
        if self._asking:
            await asyncio.wait(list(self._asking.values()), timeout=GUIDES_WAIT)
        found = {s["id"]: self._known.get(str(s.get("tvdbId") or s["title"])) for s, _ in wanted}
        return {series_id: title for series_id, title in found.items() if title}

    async def _ask(self, key: str, series: dict) -> None:
        try:
            if found := await from_guides(self._guides, series):
                self._keep(key, found[0])
        finally:
            self._asking.pop(key, None)

    def _keep(self, key: str, title: str) -> None:
        self._known[key] = title
        if not self._path:
            return
        fresh = self._path.with_suffix(".new")
        try:
            fresh.write_text(json.dumps(self._known, ensure_ascii=False), "utf-8")
            fresh.replace(self._path)
        except OSError as error:
            log.warning("The titles could not be kept: %s", type(error).__name__)


async def _nothing() -> list:
    return []
