"""One fixed look for a series in every answer: the row of a table with ready texts."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .errors import ServiceError
from .library import Shelf
from .services import Services

PARALLEL = 6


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
    """`wanted` is the section Wanted of Sonarr: only Sonarr decides what is missing, nothing is worked out here.

    Sonarr compares the numbers of the files with those of TheTVDB, so for a series with the order of Plex its gaps would be made
    up: the row has no Missing, and the agent works it out, see WORK_OUT in instructions.py."""
    now = now or datetime.now(UTC)
    # Sonarr does not know the date of some episodes, but the one with a file has certainly come out.
    aired = [e for e in episodes if (e.get("hasFile") and not by_plex) or is_aired(series, e, now)]
    title, year = series["title"], series.get("year")
    row = {
        "Series": title if not year or title.endswith(f"({year})") else f"{title} ({year})",
        "Have": newest([e for e in episodes if e.get("hasFile")]) or "nothing",
        "Aired": newest(aired) or "nothing",
    }
    if by_plex:
        # Sonarr does not know the files with numbers that TheTVDB does not have.
        return {"Series": row["Series"], "Aired": f"{row['Aired']}, number of Sonarr"}
    return row | {"Missing": by_season([e for e in wanted if e["seriesId"] == series["id"]]) or "nothing"}


def last_on_disk(services: Services, series: dict) -> str | None:
    """The last number in the names of the files; None when the server does not see them or cannot read the numbers."""
    try:
        home = Path(series["path"])
        services.media.folder(home.parent)
        shelf = Shelf(home, series["title"])
    except (ServiceError, OSError):
        return None
    if not shelf.known:
        return None if shelf.videos else "nothing"
    season, number = max((n.season > 0, n.season, n.last) for n in shelf.known.values())[1:]
    return f"S{season}E{number}"


async def full_card(services: Services, series: dict, episodes: list[dict], wanted: list[dict], by_plex: bool) -> dict[str, str]:
    row = card(series, episodes, wanted, by_plex=by_plex)
    if by_plex and (last := await asyncio.to_thread(last_on_disk, services, series)):
        row = {"Series": row["Series"], "Have": last, "Aired": row["Aired"]}
    return row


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
            row = await full_card(services, series, episodes, missing, series.get("tvdbId") in marked)
            return {"series_id": series["id"], "card": row}

    return list(await asyncio.gather(*(one(series) for series in library)))
