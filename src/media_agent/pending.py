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
WAITS = "waits for an import"
NOTHING = "nothing"
BY_PLEX = "order of Plex"
# After every value that rests on a season Sonarr has only supposed, or on numbers that can be read in two ways.
GUESS = ", not verified"


def by_bare_numbers(
    numbers: set[int], episodes: list[dict], season: int | None, certain: bool
) -> tuple[dict[int, dict], bool]:
    """Episodes for numbers without a season, and whether there is only one way to read them.

    They are read all together: either within the season or, as anime often is, through all seasons. When the season is
    certain, a reading that leads to another one is wrong.
    """
    within = {e["episodeNumber"]: e for e in episodes if e["seasonNumber"] == season}
    through = {
        e["absoluteEpisodeNumber"]: e
        for e in episodes
        if e.get("absoluteEpisodeNumber") and (e["seasonNumber"] == season if certain else e["seasonNumber"] > 0)
    }
    ways = [{way[n]["id"] for n in numbers} for way in (within, through) if numbers <= way.keys()]
    if not ways:
        # Not everything fits: show what the season has, the rest is not recognised.
        return {n: within[n] for n in numbers & within.keys()}, False
    chosen = within if numbers <= within.keys() else through
    return {n: chosen[n] for n in numbers}, all(way == ways[0] for way in ways)


def find_episodes(
    files: list[dict], episodes: list[dict], imported: dict[str, list[int]], season: int | None, certain: bool = True
) -> tuple[dict[str, list[dict]], int, bool]:
    """The episodes of every file, how many files were not recognised, and whether the episodes are more than a guess.

    What was imported from this very release is certain. For the rest there are only the numbers in the names, and
    `certain` tells whether the season was named by somebody or only supposed by Sonarr.
    """
    by_id = {e["id"]: e for e in episodes}
    numbers = numbers_of(files)
    if season is None:
        seasons = {e["seasonNumber"] for e in episodes if e["seasonNumber"] > 0}
        season = next(iter(seasons)) if len(seasons) == 1 else None
        certain = season is not None
    found: dict[str, list[dict]] = {}
    for file in files:
        own = [by_id[i] for path, ids in imported.items() if path.endswith(f"/{file['name']}") for i in ids if i in by_id]
        if own:
            found[file["name"]] = own
    left = {name: read for name, read in numbers.items() if name not in found}
    bare = {n for named, read in left.values() if named is None for n in read}
    known, one_way = by_bare_numbers(bare, episodes, season, certain) if bare else ({}, True)
    for name, (named, read) in left.items():
        if named is None:
            own = [known[n] for n in read if n in known]
        else:
            own = [e for e in episodes if e["seasonNumber"] == named and e["episodeNumber"] in read]
        if own:
            found[name] = own
    unknown = sum(f["name"] not in found for f in main_files(files))
    return found, unknown, not known or (certain and one_way)


def season_by_size(files: list[dict], episodes: list[dict], library: list[dict], sizes: dict[int, int]) -> int | None:
    """The season of the library files that the release has too: worth more than any guess."""
    same = {f["id"] for f in library for file in files if facts.same_size(file["size_bytes"], f, sizes)}
    seasons = {e["seasonNumber"] for e in episodes if e.get("episodeFileId") in same}
    return seasons.pop() if len(seasons) == 1 else None


def cells(
    files: list[dict],
    episodes: list[dict],
    library: list[dict],
    sizes: dict[int, int],
    imported: dict[str, list[int]],
    season: int | None,
    expected: list[int],
    certain: bool = True,
) -> dict[str, str]:
    """`files` are those of the torrent, `expected` the numbers Sonarr supposes, for a list of files nobody knows.

    `certain` is false when the season is only a guess of Sonarr.
    """
    if not certain and (proved := season_by_size(files, episodes, library, sizes)) is not None:
        # A pack of several seasons has the files of one of them too: then its numbers do not all fit there.
        bare = {n for named, read in numbers_of(files).values() if named is None for n in read}
        season, certain = proved, len(by_bare_numbers(bare, episodes, proved, True)[0]) == len(bare)
    found, unknown, sure = find_episodes(files, episodes, imported, season, certain)
    own_files = {f["id"]: f for f in library}
    in_release = {e["id"]: e for own in found.values() for e in own}
    supposed = not in_release and not files
    if supposed:
        in_release = {e["id"]: e for e in episodes if e["seasonNumber"] == season and e["episodeNumber"] in expected}
    listed = by_season(list(in_release.values()))
    if (supposed or not sure) and listed:
        listed += GUESS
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
            "In library": (
                by_season([e for e in episodes if e.get("episodeFileId") in own_files and e["seasonNumber"] == season])
                or (f"S{season}: {NOTHING}" if season is not None else UNKNOWN)
            )
            + ("" if certain or season is None else GUESS),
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
        if not sure:
            new, overwrites = new + GUESS, overwrites + GUESS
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
        return WAITS
    status, trouble = records[0].get("status"), records[0].get("errorMessage")
    size, left = records[0].get("size") or 0, records[0].get("sizeleft") or 0
    done = f", {int((size - left) * 100 / size)}%" if size else ""
    if records[0].get("trackedDownloadState") == "importing":
        return "importing"
    if records[0].get("trackedDownloadState") in ("failed", "failedPending"):
        return "failed"
    if status in ("paused", "queued"):
        return status + done
    if status not in (None, "downloading", "completed"):
        # Sonarr also says "warning" about an ordinary download without seeders, so its words are shown.
        return f"does not move{done}" + (f": {trouble}" if trouble else "")
    return "downloading" + done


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

    marked = await asyncio.to_thread(services.orders.by_plex)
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
            certain = len(seasons) == 1
            season = seasons.pop() if certain else season
            columns = {"Series": about_series["title"], "Russian title": russian.get(about_series["id"]) or UNKNOWN}
            facts_of = cells(item["files"], episodes, library, sizes, item["imported"], season, guess, certain)
            if about_series.get("tvdbId") in marked:
                # Counted by the numbers of Sonarr, which these files do not have.
                facts_of |= dict.fromkeys(("In library", "New", "Overwrites", "Imported"), BY_PLEX)
        else:
            columns["Series"] += " (not recognised by Sonarr)"
        columns = {k: v.replace("|", "/") for k, v in columns.items()}
        columns["Release"] = ", ".join(filter(None, [link(item["tracker"], page), size])) or UNKNOWN
        now = state(records).replace("|", "/")
        rows.append(
            {
                "download_id": item["id"],
                "series_id": item["series_id"],
                "columns": columns | {"State": now} | facts_of,
                "waiting": now == WAITS,
            }
        )
    # What needs a decision goes first, releases of one series stay together, those with new episodes above the others.
    rows.sort(
        key=lambda r: (not r["waiting"], r["columns"]["Series"].casefold(), r["columns"]["New"].removesuffix(GUESS) in (NOTHING, UNKNOWN))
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
