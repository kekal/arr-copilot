"""One fixed look for the queue of Sonarr: a row of the table for every release, with facts instead of its messages."""

import asyncio
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from . import facts
from .cards import by_season
from .compact import human_size, plural
from .errors import ServiceError
from .rows import UNKNOWN, main_files, numbers_of, without_empty
from .services import Services
from .torrent import VIDEO

PARALLEL = 4
WAITING = {"importPending", "importBlocked"}
NOTHING = "nothing"


def find_episodes(
    files: list[dict], episodes: list[dict], imported: dict[str, list[int]], season: int | None
) -> tuple[dict[str, list[dict]], int]:
    """The episodes of every file, and how many files were not recognised.

    What was imported from this very release is certain. For the rest there are only the numbers in the names.
    """
    by_id = {e["id"]: e for e in episodes}
    numbers = numbers_of(files)
    if season is None:
        seasons = {e["seasonNumber"] for e in episodes if e["seasonNumber"] > 0}
        season = next(iter(seasons)) if len(seasons) == 1 else None
    found: dict[str, list[dict]] = {}
    unknown = 0
    for file in files:
        name = file["name"]
        own = [by_id[i] for path, ids in imported.items() if path.endswith(f"/{name}") for i in ids if i in by_id]
        if not own and name in numbers:
            named, number = numbers[name]
            wanted = season if named is None else named
            own = [e for e in episodes if e["seasonNumber"] == wanted and e["episodeNumber"] == number]
            # Anime is often numbered through all seasons.
            if not own and named is None:
                own = [e for e in episodes if e.get("absoluteEpisodeNumber") == number and e["seasonNumber"] == season]
        if own:
            found[name] = own
        elif name in numbers or (not numbers and file in main_files(files)):
            unknown += 1
    return found, unknown


def cells(
    files: list[dict],
    episodes: list[dict],
    library: list[dict],
    sizes: dict[int, int],
    imported: dict[str, list[int]],
    season: int | None,
    expected: list[int],
) -> dict[str, str]:
    """`files` are those of the torrent, `expected` the numbers Sonarr supposes, for a list of files nobody knows."""
    found, unknown = find_episodes(files, episodes, imported, season)
    own_files = {f["id"]: f for f in library}
    in_release = {e["id"]: e for own in found.values() for e in own}
    supposed = not in_release and not files
    if supposed:
        in_release = {e["id"]: e for e in episodes if e["seasonNumber"] == season and e["episodeNumber"] in expected}
    listed = by_season(list(in_release.values()))
    if supposed and listed:
        listed += ", not verified"
    if unknown:
        listed = "; ".join(filter(None, [listed, f"not recognised: {plural(unknown, 'file')}"]))

    have = {i for i, e in in_release.items() if e.get("episodeFileId") in own_files}
    same = {
        e["id"]
        for file in files
        for e in found.get(file["name"], [])
        if e["id"] in have and facts.same_size(file["size_bytes"], own_files[e["episodeFileId"]], sizes)
    }
    if supposed:
        # Without the list of files a new episode would be a guess, only the history of imports is certain.
        past = [e for ids in imported.values() for e in episodes if e["id"] in ids]
        return {
            "In release": listed or UNKNOWN,
            "In library": by_season([e for e in episodes if e.get("episodeFileId") in own_files and e["seasonNumber"] == season])
            or (NOTHING if season is not None else UNKNOWN),
            "New": UNKNOWN,
            "Overwrites": UNKNOWN,
            "Imported": f"yes, {by_season(past)}" if past else "no",
        }
    taken = {i for ids in imported.values() for i in ids if i in in_release}

    def of(ids: set[int]) -> str:
        return by_season([in_release[i] for i in ids])

    seasons = {e["seasonNumber"] for e in in_release.values()} or ({season} if season is not None else set())
    if not in_release:
        overwrites = new = done = UNKNOWN
    else:
        new = of(set(in_release) - have) or NOTHING
        parts = [("the library has the same files", same), ("the library has different files", have - same)]
        overwrites = "; ".join(f"{of(ids)}, {text}" for text, ids in parts if ids) or NOTHING
        done = "no" if not taken else "yes" if taken == set(in_release) and not unknown else f"partly, {of(taken)}"
        # What was imported from here and is not in the library any more.
        gone = taken - same
        for ids, text in ((gone & have, "later replaced by another release"), (gone - have, "later deleted from the library")):
            if ids:
                done += f", but {text}" if ids == taken else f", but {of(ids)} {text}"
    return {
        "In release": listed or UNKNOWN,
        "In library": by_season([e for e in episodes if e.get("episodeFileId") in own_files and e["seasonNumber"] in seasons])
        or (NOTHING if seasons else UNKNOWN),
        "New": new,
        "Overwrites": overwrites,
        "Imported": done,
    }


def state(records: list[dict]) -> str:
    if any(r.get("trackedDownloadState") in WAITING and r.get("status") == "completed" for r in records):
        return "waits for an import"
    size, left = records[0].get("size") or 0, records[0].get("sizeleft") or 0
    if records[0].get("trackedDownloadState") == "importing":
        return "importing"
    if records[0].get("trackedDownloadState") in ("failed", "failedPending"):
        return "failed"
    return f"downloading, {int((size - left) * 100 / size)}%" if size else "downloading"


async def table(services: Services, queue: list[dict]) -> tuple[list[dict], str | None]:
    """The rows, and what is wrong if the files of the releases could not be read."""
    sonarr = services.sonarr
    groups: dict[str, list[dict]] = {}
    for record in queue:
        if record.get("downloadId"):
            groups.setdefault(record["downloadId"], []).append(record)
    gate = asyncio.Semaphore(PARALLEL)
    lists: dict[str, list] = {}
    problem = None
    for download_id in groups:
        try:
            lists[download_id] = [f for f in await services.qbittorrent.all_files(download_id) if f.wanted]
        except ServiceError as error:
            if error.status == 404:
                continue  # Deleted from qBittorrent; the rest of the row is still useful.
            # One failure is enough: more failed logins would only make a ban longer.
            problem = (
                f"qBittorrent {error.reason}. The files of the releases are not known, so nobody can tell which episodes "
                f"are new and what an import would overwrite. {error.next_step}"
            )
            break

    async def release(download_id: str) -> dict[str, Any]:
        async with gate:
            files = lists.get(download_id) or []
            history = await sonarr.download_history(download_id)
        grabbed = [r for r in history if r["eventType"] == facts.GRABBED]
        data = [r.get("data") or {} for r in grabbed]
        imported: dict[str, list[int]] = {}
        for record in history:
            path = (record.get("data") or {}).get("droppedPath")
            if record["eventType"] == facts.IMPORTED and path and record.get("episodeId"):
                imported.setdefault(path, []).append(record["episodeId"])
        ids = [r.get("seriesId") for r in [*grabbed, *groups[download_id]] if r.get("seriesId")]
        return {
            "id": download_id,
            "files": [
                {"name": f.name, "size_bytes": f.size} for f in files if PurePosixPath(f.name).suffix.lower() in VIDEO
            ],
            "imported": imported,
            "grabbed": {r["episodeId"] for r in grabbed if r.get("episodeId")},
            "titles": [r["sourceTitle"] for r in history if r.get("sourceTitle")],
            "series_id": next(iter(ids), None),
            "tracker": next((d["indexer"] for d in data if d.get("indexer")), None),
            "page": next((d["nzbInfoUrl"] for d in data if d.get("nzbInfoUrl")), None),
        }

    releases = await asyncio.gather(*(release(i) for i in groups))
    pages = {} if problem else await facts.comment_pages(services, [r["id"] for r in releases if not r["page"]])

    async def about(series_id: int) -> tuple:
        async with gate:
            return await asyncio.gather(
                sonarr.series_by_id(series_id),
                sonarr.episodes(series_id),
                sonarr.episode_files(series_id),
                facts.imported_sizes(services, series_id),
            )

    known = list(dict.fromkeys(r["series_id"] for r in releases if r["series_id"]))
    series = dict(zip(known, await asyncio.gather(*(about(i) for i in known)), strict=True))
    titles = {i: [t for r in releases if r["series_id"] == i for t in r["titles"]] for i in known}
    russian = await services.names.russian([(series[i][0], titles[i]) for i in known])

    rows = []
    for item in releases:
        records = groups[item["id"]]
        guess = sorted({r["episode"]["episodeNumber"] for r in records if r.get("episode")})
        season = next((r["episode"]["seasonNumber"] for r in records if r.get("episode")), None)
        page = item["page"] or pages.get(item["id"])
        size = human_size(sum(f["size_bytes"] for f in item["files"]) or records[0].get("size"))
        columns = {"Series": records[0].get("title") or UNKNOWN, "Russian title": UNKNOWN}
        facts_of = dict.fromkeys(("In release", "In library", "New", "Overwrites", "Imported"), UNKNOWN)
        if item["series_id"] in series:
            about_series, episodes, library, sizes = series[item["series_id"]]
            # The season named at the grab is worth more than the one Sonarr reads in the title.
            seasons = {e["seasonNumber"] for e in episodes if e["id"] in item["grabbed"]}
            season = seasons.pop() if len(seasons) == 1 else season
            columns = {"Series": about_series["title"], "Russian title": russian.get(about_series["id"]) or UNKNOWN}
            facts_of = cells(item["files"], episodes, library, sizes, item["imported"], season, guess)
        else:
            columns["Series"] += " (not recognised by Sonarr)"
        columns = {k: v.replace("|", "/") for k, v in columns.items()}
        columns["Release"] = ", ".join(filter(None, [link(item["tracker"], page), size])) or UNKNOWN
        rows.append(
            {
                "download_id": item["id"],
                "series_id": item["series_id"],
                "columns": columns | {"State": state(records)} | facts_of,
                "waiting": state(records) == "waits for an import",
            }
        )
    # What needs a decision goes first, releases of one series stay together, those with new episodes above the others.
    rows.sort(
        key=lambda r: (not r["waiting"], r["columns"]["Series"].casefold(), r["columns"]["New"] in (NOTHING, UNKNOWN))
    )
    if all(r["waiting"] for r in rows):
        for r in rows:
            del r["columns"]["State"]
    shown = without_empty([r["columns"] for r in rows])
    return [
        {"download_id": r["download_id"], "series_id": r["series_id"], "columns": columns}
        for r, columns in zip(rows, shown, strict=True)
    ], problem


def link(tracker: str | None, page: str | None) -> str | None:
    good = page if page and page.startswith(("http://", "https://")) and not set(page) & set(" ()<>|") else None
    name = (tracker or (urlsplit(good).hostname or "").removeprefix("www.") if good or tracker else "").replace("|", "/")
    return f"[{name}]({good})" if good else name or None
