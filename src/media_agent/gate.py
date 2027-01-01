"""The order of work in the library: one work at a time, and none before its turn.

    import -> copy what is missing -> join the sound -> the order of Plex

Sonarr writes over files by its own numbers, and join-audio.sh writes over videos. After the numbers have become those of
Plex both would take one episode for another, so the last step closes the door behind it until it is undone.
"""

import asyncio
import logging
from pathlib import Path

from .errors import ServiceError
from .library import script_at_work
from .orders import finished, in_place
from .pending import WAITING
from .services import Services

log = logging.getLogger(__name__)
# Commands of Sonarr that put files into the library, move them or start join-audio.sh: Sonarr waits for the end of a script.
IN_LIBRARY = {
    "ManualImport", "ProcessMonitoredDownloads", "DownloadedEpisodesScan", "RenameFiles", "RenameSeries", "MoveSeries", "BulkMoveSeries",
}  # fmt: skip
# Once a minute Sonarr looks at finished downloads, mostly for a moment.
PATIENCE = 20


async def enter(services: Services, series: dict) -> dict:
    """Refuses while an earlier rearrangement is cut short or anybody else is at work. Returns what is remembered of the series."""
    if cut := await look(services):
        raise ServiceError(
            "Server",
            f"a rearrangement of {cut[0]} was cut short and some of its episodes may have hidden names, nothing was done",
            "Tell the person, then put them back: rearrange_episodes with series_id of that series and undo=true. If Sonarr does not have "
            "the series any more, add it again with the same folder first",
            series=cut,
        )
    await alone(services, Path(series["path"]))
    return await asyncio.to_thread(services.orders.get, series)


async def remembered(services: Services, series: dict) -> dict:
    """The same for commands that only read: a memory that cannot be read is told through `attention` and stops nothing."""
    try:
        return await asyncio.to_thread(services.orders.get, series)
    except ServiceError as error:
        log.warning("%s: %s", series["title"], error)
        return {"by_plex": False, "work": None}


async def by_plex(services: Services) -> list[str]:
    try:
        return [r["series"] for r in await asyncio.to_thread(services.orders.every) if r["by_plex"]]
    except ServiceError:
        return []


async def alone(services: Services, home: Path) -> None:
    """The works of this server are kept apart by jobs.py, here come Sonarr and the script that joins the sound."""
    for attempt in range(PATIENCE):
        now = sorted({c["name"] for c in await services.sonarr.commands() if c["status"] == "started" and c["name"] in IN_LIBRARY})
        if not now:
            break
        if attempt < PATIENCE - 1:
            await asyncio.sleep(1)
    if now:
        raise ServiceError(
            "Sonarr", f"is working with files of the library now ({', '.join(now)}), nothing was done",
            "Works in the library never run together. Repeat when this one has ended, in some minutes",
        )  # fmt: skip
    if await asyncio.to_thread(script_at_work, home):
        raise ServiceError(
            "Server", "the sound is being joined in this series now, nothing was done",
            "Works in the library never run together. Repeat when this one has ended, in some minutes",
        )  # fmt: skip


def before_plex(record: dict, command: str) -> None:
    """import_files and join_audio have no place after the rearrangement, however long ago it was."""
    if record["by_plex"]:
        raise ServiceError(
            "Server",
            f"the episodes of {record['series']} already have the order of Plex, so {command} is closed for this series, nothing was done",
            "Sonarr and its script know only the numbers of TheTVDB and would take one episode for another. New files come in through "
            "copy_episodes, with the hash of their torrent from grab_release or download_id of pending_imports, under their numbers of "
            "Plex from plex_order. If the import or the join is really needed, tell the "
            "person: first rearrange_episodes with undo=true, then this command, then the rearrangement again. If a person has "
            "rearranged the series by hand, there is no undo: they put the old names back, then mark_plex_order with by_plex=false",
        )


async def nothing_waits(services: Services, series_id: int, command: str) -> None:
    """The import is the first step for the whole series, so the later ones wait until nothing of it is left."""
    waiting = [r for r in await services.sonarr.queue() if r.get("seriesId") == series_id and is_waiting(r)]
    if waiting:
        raise ServiceError(
            "Server",
            f"a download of this series still waits for an import, and the import comes before {command}, nothing was done",
            "If the person has not asked for the import, tell them that it comes first and ask. Then import_files, or remove_from_queue if "
            "the person does not need it or nothing of it can be imported; if the record "
            "stays there, repeat with nothing_to_import=true. Then copy_episodes for what is still missing",
            downloads=sorted({r.get("title") or r["downloadId"] for r in waiting}),
        )


async def unknown_downloads(services: Services) -> list[str]:
    return sorted({r.get("title") or r["downloadId"] for r in await services.sonarr.queue() if not r.get("seriesId") and is_waiting(r)})


def same_download(record: dict, download_id: str) -> bool:
    return (record.get("downloadId") or "").upper() == download_id.upper()


def is_waiting(record: dict) -> bool:
    return record.get("status") == "completed" and record.get("trackedDownloadState") in WAITING


async def look(services: Services, strict: bool = True) -> list[str]:
    """Series whose rearrangement was cut short; the other commands tell about them too."""
    try:
        found = await asyncio.to_thread(cut_short, services)
    except (ServiceError, OSError) as error:
        services.attention = f"The memory of rearrange_episodes cannot be read, some episodes may have hidden names: {error}. Tell the person"
        log.warning(services.attention)
        if strict and isinstance(error, OSError):
            raise ServiceError(
                "Server", f"cannot use its memory: {error.strerror or error}, nothing was done", "The person looks at the volume /state"
            ) from error
        if strict:
            raise
        return []
    services.attention = (
        f"A rearrangement of {found[0]} was cut short, some episodes may have hidden names. Tell the person, then call "
        "rearrange_episodes with series_id of this series and undo=true"
        if found
        else None
    )
    if services.attention:
        log.warning(services.attention)
    return found


def cut_short(services: Services) -> list[str]:
    """One that has only missed the last line of its record is finished here."""
    left = []
    for record in services.orders.every():
        work = record["work"]
        if not work or work["state"] == "done":
            continue
        if work["state"] == "started" and in_place(work):
            services.orders.put(finished(record))
            continue
        left.append(record["series"])
    return left
