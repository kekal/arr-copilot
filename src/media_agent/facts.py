"""Sonarr records in the short form shown to the agent."""

import asyncio
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from .errors import ServiceError
from .services import Services

GRABBED = "grabbed"
IMPORTED = "downloadFolderImported"
URL = re.compile(r"https?://[^\s\"'<>]+")


def quality_name(item: dict) -> str | None:
    return ((item.get("quality") or {}).get("quality") or {}).get("name")


def language_names(item: dict) -> list[str]:
    return [language["name"] for language in item.get("languages") or []]


def episode_fact(episode: dict) -> dict:
    return {
        "episode_id": episode["id"],
        "episode": episode["episodeNumber"],
        "absolute": episode.get("absoluteEpisodeNumber"),
        "title": episode.get("title"),
        "air_date": episode.get("airDate"),
        "has_file": episode.get("hasFile", False),
    }


def library_file(file: dict, episodes: list[dict]) -> dict:
    own = [e for e in episodes if e.get("episodeFileId") == file["id"]]
    return {
        "season": file.get("seasonNumber"),
        "episodes": [e["episodeNumber"] for e in own],
        "size_bytes": file.get("size"),
        "scene_name": file.get("sceneName") or file.get("relativePath"),
        "quality": quality_name(file),
        "languages": language_names(file),
        "audio_languages": (file.get("mediaInfo") or {}).get("audioLanguages"),
        "group": file.get("releaseGroup"),
    }


async def imported_sizes(services: Services, series_id: int) -> dict[int, int]:
    """The size every file had when it was imported: later a script may have put separate sound into the video."""
    sizes: dict[int, int] = {}
    for record in await services.sonarr.series_history(series_id):
        data = record.get("data") or {}
        if record["eventType"] == IMPORTED and str(data.get("fileId", "")).isdigit() and str(data.get("size", "")).isdigit():
            sizes[int(data["fileId"])] = int(data["size"])
    return sizes


def same_size(size: int | None, file: dict, imported: dict[int, int]) -> bool:
    """Whether a file of a release is the one in the library."""
    return bool(size) and size in (file.get("size"), imported.get(file["id"]))


def page_key(url: str) -> str:
    """One page can be written with http or https, www, a trailing slash, an anchor."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").removeprefix("www.")
        port = f":{parts.port}" if parts.port not in (None, 80, 443) else ""
    except ValueError:
        return url  # Strangers write anything into a comment; a broken address is equal only to itself.
    return f"{host}{port}{parts.path.rstrip('/')}?{urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))}"


async def comment_pages(services: Services, download_ids: list[str]) -> dict[str, str]:
    """Page addresses from the comments of torrents, where trackers usually write them."""
    pages = {}
    for download_id in download_ids:
        try:
            match = URL.search(await services.qbittorrent.comment(download_id))
        except ServiceError as error:
            if error.status == 404:
                continue  # The torrent is no longer in qBittorrent.
            # The history is useful without the pages, and repeated failed logins would get us banned.
            break
        if match:
            pages[download_id] = match[0]
    return pages


async def download_facts(services: Services, records: list[dict], episodes: list[dict], limit: int = 15) -> list[dict]:
    """History grouped by download: Sonarr writes one record per episode."""
    numbers = {e["id"]: (e["seasonNumber"], e["episodeNumber"]) for e in episodes}
    groups: dict[str, dict[str, Any]] = {}
    for record in sorted(records, key=lambda r: r["date"], reverse=True):
        if record["eventType"] not in (GRABBED, IMPORTED, "downloadIgnored", "downloadFailed"):
            continue
        data = record.get("data") or {}
        download_id = record.get("downloadId") or ""
        group = groups.setdefault(
            download_id or f"#{record['id']}",
            {"date": record["date"], "events": set(), "episodes": set(), "hash": download_id.lower() or None},
        )
        group["events"].add(
            {IMPORTED: "imported", "downloadIgnored": "ignored", "downloadFailed": "failed"}.get(
                record["eventType"], GRABBED
            )
        )
        if record.get("episodeId") in numbers:
            group["episodes"].add(numbers[record["episodeId"]])
        if record["eventType"] == GRABBED or "title" not in group:
            group["title"] = record.get("sourceTitle")
            group["group"] = data.get("releaseGroup")
        if record["eventType"] == GRABBED:
            group["tracker"] = data.get("indexer")
            group["page"] = data.get("nzbInfoUrl")
            # Interactive: somebody picked the release, so the episodes were named by the choice, not by a guess.
            group["chosen_by_human"] = data.get("releaseSource") == "InteractiveSearch"
    recent = list(groups.values())[:limit]
    pages = await comment_pages(services, [g["hash"] for g in recent if g["hash"] and not g.get("page")])
    for group in recent:
        group["page"] = group.get("page") or pages.get(group["hash"])
        seasons: dict[int, list[int]] = {}
        for season, number in sorted(group["episodes"]):
            seasons.setdefault(season, []).append(number)
        group["episodes"] = [{"season": season, "episodes": found} for season, found in seasons.items()]
        group["events"] = sorted(group["events"])
    return recent


async def previous_sources(services: Services, series_id: int) -> dict[str, set[int]]:
    """Pages and hashes of everything downloaded for the series before, with the seasons taken from there."""
    history, episodes = await asyncio.gather(
        services.sonarr.series_history(series_id), services.sonarr.episodes(series_id)
    )
    seasons = {e["id"]: e["seasonNumber"] for e in episodes}
    sources: dict[str, set[int]] = {}
    with_page: set[str] = set()
    by_download: dict[str, set[int]] = {}
    latest: dict[str, str] = {}
    for record in history:
        data = record.get("data") or {}
        download_id = (record.get("downloadId") or "").lower()
        season = {seasons[record["episodeId"]]} if record.get("episodeId") in seasons else set()
        if download_id:
            by_download.setdefault(download_id, set()).update(season)
            latest[download_id] = max(latest.get(download_id, ""), record.get("date") or "")
        for key in (download_id, (data.get("torrentInfoHash") or "").lower()):
            if key:
                sources.setdefault(key, set()).update(season)
        if data.get("nzbInfoUrl"):
            sources.setdefault(page_key(data["nzbInfoUrl"]), set()).update(season)
            with_page.add(download_id)
    # One request for each, so only the newest ones.
    recent = sorted(by_download.keys() - with_page, key=lambda i: latest[i], reverse=True)[:50]
    found = await comment_pages(services, recent)
    for download_id, page in found.items():
        sources.setdefault(page_key(page), set()).update(by_download[download_id])
    return sources
