"""One fixed look for a series in every answer: the row of a table with ready texts."""

import asyncio
from datetime import UTC, datetime, timedelta

from .services import Services

PARALLEL = 6
# Sonarr compares the numbers of the files with those of TheTVDB, so for such a series its gaps are made up.
NOT_COUNTED = "not known, the files have the numbers of Plex"


def ranges(numbers: list[int]) -> str:
    """1, 2, 3, 5 as "1-3, 5"."""
    parts: list[list[int]] = []
    for number in sorted(numbers):
        if parts and number == parts[-1][1] + 1:
            parts[-1][1] = number
        else:
            parts.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in parts)


def is_aired(series: dict, episode: dict, now: datetime) -> bool:
    """The same rule as in the section Wanted: the episode has not only begun but also ended."""
    start = episode.get("airDateUtc")
    return bool(start) and datetime.fromisoformat(start) + timedelta(minutes=series.get("runtime") or 0) <= now


def newest(episodes: list[dict]) -> str | None:
    """The last episode by number and its date: "S1E7, 15.11.2026"."""
    if not episodes:
        return None
    # Special episodes have numbers of their own and say nothing about the progress of the series.
    last = max(episodes, key=lambda e: (e["seasonNumber"] > 0, e["seasonNumber"], e["episodeNumber"]))
    date = ".".join(reversed((last.get("airDate") or "").split("-")))
    return f"S{last['seasonNumber']}E{last['episodeNumber']}" + (f", {date}" if date else ", date unknown")


def by_season(episodes: list[dict]) -> str:
    """ "S1: 8-12; S2: 1"."""
    seasons: dict[int, list[int]] = {}
    for episode in episodes:
        seasons.setdefault(episode["seasonNumber"], []).append(episode["episodeNumber"])
    return "; ".join(f"S{season}: {ranges(numbers)}" for season, numbers in sorted(seasons.items()))


def card(series: dict, episodes: list[dict], wanted: list[dict], now: datetime | None = None, by_plex: bool = False) -> dict[str, str]:
    """`wanted` is the section Wanted of Sonarr: only Sonarr decides what is missing, nothing is worked out here."""
    now = now or datetime.now(UTC)
    # Sonarr does not know the date of some episodes, but the one with a file has certainly come out.
    aired = [e for e in episodes if e.get("hasFile") or is_aired(series, e, now)]
    title, year = series["title"], series.get("year")
    return {
        "Series": title if not year or title.endswith(f"({year})") else f"{title} ({year})",
        "Have": newest([e for e in episodes if e.get("hasFile")]) or "nothing",
        "Aired": newest(aired) or "nothing",
        "Missing": NOT_COUNTED if by_plex else by_season([e for e in wanted if e["seriesId"] == series["id"]]) or "nothing",
    }


async def cards(services: Services, library: list[dict], wanted: list[dict] | None = None) -> list[dict]:
    """Rows in the order of the given series."""
    if not library:
        return []
    missing = await services.sonarr.wanted() if wanted is None else wanted
    marked = await asyncio.to_thread(services.orders.by_plex)
    gate = asyncio.Semaphore(PARALLEL)

    async def one(series: dict) -> dict:
        async with gate:
            episodes = await services.sonarr.episodes(series["id"])
            return {"series_id": series["id"], "card": card(series, episodes, missing, by_plex=series.get("tvdbId") in marked)}

    return list(await asyncio.gather(*(one(series) for series in library)))
