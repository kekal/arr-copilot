"""pending_imports, import_files, remove_from_queue."""

import asyncio
import time
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, Field

from .. import facts, gate, instructions
from ..cards import cards, full_card
from ..clients.qbittorrent import File
from ..errors import ServiceError
from ..gate import is_waiting, same_download
from ..jobs import Job
from ..library import numbers, separate_sound
from ..pending import state, table
from ..rows import season_and_episodes
from ..selection import belongs
from ..services import Services
from ..torrent import AUDIO, SUBTITLES, Torrent
from .grab import check_episodes, language_objects, quality_object
from .search import READ, page_description

ACTIVE = {"downloading", "importing"}
REFRESH_SECONDS = 10
IMPORT_TIMEOUT = 2 * 60 * 60
# The script that joins sound with the video, see sonarr/join-audio.sh. A long series takes a while.
SCRIPT = "join-audio.sh"
JOIN_TIMEOUT = 2 * 60 * 60
RESCAN_SECONDS = 120

DownloadId = Annotated[str, Field(min_length=1, description="download_id from pending_imports")]


class ImportItem(BaseModel):
    path: str = Field(description="Path of the file from pending_imports, unchanged")
    episode_ids: list[int] = Field(min_length=1, description="episode_id of the episodes in the file")
    quality: str | None = Field(None, description="If Sonarr got it wrong, for example DVD, WEBRip-720p, WEBDL-1080p")
    languages: list[str] | None = Field(
        None,
        description="Language of the sound inside the video file, for example Russian. Sonarr often puts the original language. "
        "Do not include sound from separate files",
    )
    release_group: str | None = Field(None, description="If Sonarr got it wrong")


def register(mcp: MCPServer, services: Services) -> None:
    def tool(name: str, annotations: ToolAnnotations):
        return mcp.tool(name, description=instructions.TOOLS[name], annotations=annotations, structured_output=False)

    @tool("pending_imports", READ)
    async def pending_imports(
        ctx: Context,
        download_id: Annotated[str | None, Field(description="Show everything needed for the decision")] = None,
        series_id: Annotated[
            int | None, Field(description="Show the library of this series instead of the guess")
        ] = None,
        season: Annotated[int | None, Field(ge=0, description="Show the library of this season")] = None,
        description: Annotated[
            bool, Field(description="Read the description from the page of the release: translation, language, quality")
        ] = False,
    ) -> CallToolResult:
        if download_id:
            return await services.run(
                ctx, "pending_imports", lambda job: pending_one(services, download_id, series_id, season, description)
            )
        return await services.run(ctx, "pending_imports", lambda job: pending_list(services))

    @tool("import_files", ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False))
    async def import_files(
        ctx: Context,
        download_id: DownloadId,
        series_id: Annotated[int, Field(description="Id of the series from series_overview")],
        items: Annotated[list[ImportItem], Field(min_length=1, description="Files to import and the episodes in them")],
        allow_replace: Annotated[
            bool,
            Field(description="Only after the person has agreed: Sonarr deletes the files of another size that these episodes have now"),
        ] = False,
        doubts_settled: Annotated[
            bool,
            Field(description="Only after a refusal with the field doubts, when the person has answered about every one of them"),
        ] = False,
        skip_paths: Annotated[
            list[str] | None,
            Field(
                description="Files that are not imported now: those the person does not want, and episodes that TheTVDB does not have, "
                "which copy_episodes takes afterwards. Files that match by size need not be listed"
            ),
        ] = None,
        remove_from_queue: Annotated[
            bool, Field(description="Remove the record from the queue after the import")
        ] = True,
    ) -> CallToolResult:
        return await services.run(
            ctx,
            "import_files",
            lambda job: run_import(
                services, job, download_id, series_id, items, allow_replace, remove_from_queue, skip_paths or [], doubts_settled
            ),
            key=download_id.upper(),
            arguments=(
                series_id, [i.model_dump() for i in items], allow_replace, remove_from_queue, skip_paths, doubts_settled,
            ),
        )

    @tool("join_audio", ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def join_audio(
        ctx: Context,
        series_id: Annotated[int, Field(description="Id of the series from series_overview")],
        nothing_to_import: Annotated[
            bool,
            Field(description="Only after a refusal because a download waits for an import, when Sonarr can import nothing more of it"),
        ] = False,
    ) -> CallToolResult:
        return await services.run(
            ctx, "join_audio", lambda job: join(services, job, series_id, nothing_to_import), series_id, nothing_to_import
        )

    @tool("remove_from_queue", ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def remove_from_queue(
        ctx: Context, download_ids: Annotated[list[str], Field(min_length=1, description="download_id from pending_imports")]
    ) -> CallToolResult:
        return await services.run(ctx, "remove_from_queue", lambda job: remove(services, download_ids))


def reasons(records: Iterable[dict]) -> list[str]:
    """Why Sonarr did not import, without repeats between the records of one download."""
    found: dict[str, None] = {}
    for record in records:
        for message in record.get("statusMessages") or []:
            texts = message.get("messages") or []
            title = message.get("title") or ""
            for text in texts or [title]:
                found[f"{title}: {text}" if texts and title and title != record.get("title") else text] = None
        if record.get("errorMessage"):
            found[record["errorMessage"]] = None
    return list(found)


def queue_guess(records: list[dict]) -> dict:
    """What Sonarr thinks; the name says that it is not a fact."""
    return {
        "series_id": next((r["seriesId"] for r in records if r.get("seriesId")), None),
        "series": next((r["series"]["title"] for r in records if r.get("series")), None),
        "season": next((r["episode"]["seasonNumber"] for r in records if r.get("episode")), None),
        "episodes": sorted({r["episode"]["episodeNumber"] for r in records if r.get("episode")}),
    }


async def fresh_queue(services: Services) -> list[dict]:
    """Sonarr looks at qBittorrent once a minute; without this a finished download seems unfinished."""
    try:
        command = await services.sonarr.send_command({"name": "RefreshMonitoredDownloads"})
        for _ in range(REFRESH_SECONDS):
            if command["status"] not in ("queued", "started"):
                break
            await asyncio.sleep(1)
            command = await services.sonarr.command(command["id"])
    except ServiceError:
        pass  # The queue itself will report a real problem.
    for _ in range(REFRESH_SECONDS):
        queue = await services.sonarr.queue()
        # Right after the refresh Sonarr tries every finished download again and marks it as importing for a moment.
        if not any(r.get("trackedDownloadState") == "importing" for r in queue):
            break
        await asyncio.sleep(1)
    return queue


async def pending_list(services: Services) -> dict:
    queue = await fresh_queue(services)
    unfinished = len({r.get("downloadId") for r in queue if r.get("trackedDownloadState") in ACTIVE})
    waiting = len({r.get("downloadId") for r in queue if is_waiting(r) and r.get("downloadId")})
    rows, problem = await table(services, queue)
    return {
        "total": waiting,
        "problem": problem,
        "table": rows,
        "not_ready": unfinished,
        "hint": (f"Still downloading or importing: {unfinished}. " if unfinished else "")
        + ("Show table as it is. Details of a release: pending_imports with download_id" if waiting else "Nothing waits for an import"),
    }


async def pending_one(
    services: Services, download_id: str, series_id: int | None, season: int | None, description: bool
) -> dict:
    sonarr = services.sonarr
    items, queue, history = await asyncio.gather(
        sonarr.manual_import(download_id), sonarr.queue(), sonarr.download_history(download_id)
    )
    records = [r for r in queue if same_download(r, download_id)]
    guess = queue_guess(records)
    # The page recorded at the grab is certain, a comment may hold any address.
    page = next((r["data"]["nzbInfoUrl"] for r in history if (r.get("data") or {}).get("nzbInfoUrl")), None)
    if page is None:
        page = (await facts.comment_pages(services, [download_id])).get(download_id)
    result: dict[str, Any] = {
        "download_id": download_id.upper(),
        "attention": services.attention,
        "title": records[0].get("title") if records else None,
        "page": page,
        "reasons": reasons(records)[:10],
        "sonarr_guess": guess,
        "to_import": [import_fact(item) for item in sorted(items, key=lambda i: i["path"])],
    }
    try:
        files = await torrent_files(services, download_id)
        tracks = Torrent("", tuple((f.name, f.size) for f in files or [] if f.wanted), None).summary()["separate_tracks"]
        result["separate_tracks"] = tracks
    except ServiceError as error:
        result["problem"] = (
            f"qBittorrent {error.reason}. Whether the files are complete and which separate tracks there are is not known, "
            f"so nothing can be imported now. {error.next_step}"
        )
    if description:
        result |= await page_description(services, page, full_text=True)
    if not items:
        result["problem"] = await why_empty(services, download_id, records)
    guessed_series = [i["series"]["id"] for i in items if i.get("series")]
    # What was named at the grab is worth more than what Sonarr reads in the titles.
    grabbed = [r for r in history if r["eventType"] == facts.GRABBED]
    from_history = next((r["seriesId"] for r in grabbed if r.get("seriesId")), None)
    series_id = series_id or from_history or guess["series_id"] or next(iter(guessed_series), None)
    season_given = season is not None
    if season is None:
        guessed_seasons = [i["seasonNumber"] for i in items if i.get("seasonNumber") is not None]
        season = guess["season"] if guess["season"] is not None else next(iter(guessed_seasons), None)
    if series_id is None:
        result["history"] = await facts.download_facts(services, history, [])
        result["hint"] = "Sonarr did not find out the series, give series_id and season to see the library"
        return result
    series, episodes, files, wanted, sizes = await asyncio.gather(
        sonarr.series_by_id(series_id),
        sonarr.episodes(series_id),
        sonarr.episode_files(series_id),
        sonarr.wanted(),
        facts.imported_sizes(services, series_id),
    )
    if not season_given and series_id == from_history:
        grabbed_ids = {r.get("episodeId") for r in grabbed}
        season = next((e["seasonNumber"] for e in episodes if e["id"] in grabbed_ids), season)
    shown = [e for e in episodes if e["seasonNumber"] == season]
    by_plex = (await gate.remembered(services, series))["by_plex"]
    result["series"] = {"series_id": series_id, "season": season, "card": await full_card(services, series, episodes, wanted, by_plex)}
    if by_plex:
        result["order"] = (
            "The files of this series have the numbers of Plex, so import_files is closed for it. Find out which episode of Plex every "
            "file is, plex_order with series_id and the titles in the names, and bring them in with copy_episodes, hash is the "
            "download_id. has_file and library here are by the numbers of Sonarr and do not tell what is there"
        )
    result["episodes"] = [facts.episode_fact(e) for e in shown]
    result["library"] = [facts.library_file(f, episodes) for f in files if f.get("seasonNumber") == season]
    # Compared with the whole series: a match in another season shows that the guess is wrong.
    matches = [
        {"path": item["path"], "size_bytes": item["size"], "season": own["season"], "episodes": own["episodes"]}
        for item in items
        for file in files
        if facts.same_size(item.get("size"), file, sizes)
        for own in [facts.library_file(file, episodes)]
    ]
    result["size_matches"] = matches
    result["history"] = await facts.download_facts(services, history, episodes)
    matched = len({m["path"] for m in matches})
    if matches:
        result["hint"] = f"Files that match by size: {matched} of {len(items)}. New files: {len(items) - matched}"
    elif season is None:
        result["hint"] = "The season is unknown, give season to see the episodes and the files"
    elif items:
        result["hint"] = "No matches by size. The season here is only a guess, ask for another one through season"
    return result


async def torrent_files(services: Services, download_id: str) -> list[File] | None:
    """Every file of the download; None when it is not in qBittorrent any more. Other failures are not silent."""
    try:
        return await services.qbittorrent.all_files(download_id)
    except ServiceError as error:
        if error.status == 404:
            return None
        raise


def file_of(path: str, files: list[File]) -> File | None:
    """The file of the torrent behind a path of Sonarr, which may see the folder under another address."""
    path = path.replace("\\", "/")
    return max((f for f in files if path == f.name or path.endswith(f"/{f.name}")), key=lambda f: len(f.name), default=None)


async def track_plan(services: Services, files: list[File], paths: list[str], inner: bool = True) -> dict | None:
    """Which separate tracks Sonarr is to copy next to the imported video; None when the release has none.

    Sonarr copies a track when its name begins with the name of the video or states the same season and episode. It looks in
    the folder of the video and, with `inner`, in the folders inside it, and does not report the result.
    """
    tracks = [
        path for f in files if f.wanted and (path := PurePosixPath(f.name)).suffix.lower() in AUDIO | SUBTITLES
    ]
    if not tracks:
        return None
    settings = await services.sonarr.media_management()
    allowed = {f".{e.strip(' .').lower()}" for e in (settings.get("extraFileExtensions") or "").split(",")}
    if not settings.get("importExtraFiles"):
        allowed = set()
    copied, crowded, foreign = [], False, {}
    for path in paths:
        video = PurePosixPath(path.replace("\\", "/")).stem.lower()
        stated = season_and_episodes(video)
        fits = {t for t in tracks if belongs(t.name.lower(), video) or (stated and season_and_episodes(t.stem) == stated)}
        source = file_of(path, files)
        folder = PurePosixPath(source.name).parent if source else None
        # For Sonarr "10.mka" also begins with "1".
        taken = [
            t
            for t in tracks
            if t.suffix.lower() in allowed
            and (t in fits or t.name.lower().startswith(video))
            and folder is not None
            and (t.is_relative_to(folder) if inner else t.parent == folder)
        ]
        own = [t for t in taken if t in fits]
        if len(own) < len(taken):
            foreign[path] = [str(t) for t in taken if t not in own]
        copied += own
        kinds = [t.suffix.lower() for t in own if t.suffix.lower() in AUDIO]
        crowded |= len(set(kinds)) < len(kinds)
    left = len(set(tracks) - set(copied))
    hints = []
    if copied:
        hints.append(
            "Sonarr puts the tracks for_library next to the video under the name of the episode. Advise the person to check the sound of one "
            "episode: not every player picks up a track in a separate file, unless Sonarr is set up to join it with the video"
        )
    if crowded:
        hints.append(
            "An episode has several sound tracks with the same extension: only one of them will stay in the library"
        )
    if left and not allowed:
        hints.append("The import of extra files is off in Sonarr, the tracks stayed only in the folder of the release")
    elif left:
        hints.append(
            "The rest do not fit the imported videos by name or extension and stayed in the folder of the release. A track whose name "
            "begins with the name of its video can be put beside it: copy_episodes with only_tracks=true and only the missing tracks "
            "named in tracks, then join_audio. About others tell the person"
        )
    return {
        "for_library": [t.name for t in copied],
        "left_in_download": left,
        "hint": ". ".join(hints),
        "foreign": foreign,
    }


def import_fact(item: dict) -> dict:
    return {
        "path": item["path"],
        "size_bytes": item.get("size"),
        "quality": facts.quality_name(item),
        "languages": facts.language_names(item),
        "group": item.get("releaseGroup"),
        "rejections": [r.get("reason") for r in item.get("rejections") or []],
        "sonarr_guess": {
            "series": (item.get("series") or {}).get("title"),
            "season": item.get("seasonNumber"),
            "episodes": [e["episodeNumber"] for e in item.get("episodes") or []],
        },
    }


async def why_empty(services: Services, download_id: str, records: list[dict]) -> str:
    """Sonarr answers with an empty list both for an unknown download and for a folder it cannot see."""
    if not records:
        return "Sonarr does not track this torrent: it is already imported, removed from the queue or was added without its category"
    if not any(is_waiting(r) for r in records):
        return f"The torrent is not ready for an import yet, state: {records[0].get('trackedDownloadState')}"
    path = next((r["outputPath"] for r in records if r.get("outputPath")), None)
    return f"Sonarr does not see the folder of the torrent or a video in it: {path or 'unknown path'}"


async def run_import(
    services: Services,
    job: Job,
    download_id: str,
    series_id: int,
    items: list[ImportItem],
    allow_replace: bool,
    remove_after: bool,
    skip_paths: list[str],
    doubts_settled: bool,
) -> dict:
    """Everything is decided before the first file is sent. What is not clear is refused with the names of the files."""
    sonarr = services.sonarr
    series = await sonarr.series_by_id(series_id)
    gate.before_plex(await gate.enter(services, series), "import_files")
    download_id = download_id.upper()
    offered = {i["path"]: i for i in await sonarr.manual_import(download_id)}
    if not offered:
        records = [r for r in await sonarr.queue() if same_download(r, download_id)]
        raise ServiceError("Sonarr", await why_empty(services, download_id, records), "Check pending_imports")
    unknown = [path for path in [*(i.path for i in items), *skip_paths] if path not in offered]
    if unknown:
        raise ServiceError(
            "Server", "the release has no such files", "Copy path from pending_imports unchanged", paths=unknown
        )
    paths = [i.path for i in items]
    if both := sorted({*paths} & {*skip_paths}):
        raise ServiceError(
            "Server",
            "the same files are in items and in skip_paths, nothing was imported",
            "Ask the person whether to import them, then name every file once",
            paths=both,
        )
    wanted = [e for i in items for e in dict.fromkeys(i.episode_ids)]
    if len(set(paths)) < len(paths) or len(set(wanted)) < len(wanted):
        raise ServiceError("Server", "a file or an episode is named twice", "Each episode needs exactly one file")
    try:
        torrent = await torrent_files(services, download_id)
    except ServiceError as error:
        raise ServiceError(
            error.service,
            f"{error.reason}. Nobody can tell whether the files are complete, nothing was imported",
            error.next_step,
        ) from error
    partial = [p for p in paths if (f := file_of(p, torrent or [])) and (f.progress < 1 or not f.wanted)]
    if partial:
        raise ServiceError(
            "Server",
            "these files are not downloaded completely, nothing was imported",
            "Look at the progress in downloads with hash and import them later",
            paths=partial,
        )
    every = await sonarr.episodes(series_id)
    episodes = {e["id"]: e for e in await check_episodes(services, series_id, wanted)}
    library = {f["id"]: f for f in await sonarr.episode_files(series_id)}
    sizes = await facts.imported_sizes(services, series_id)
    known_sizes = {f.get("size") for f in library.values()} | {sizes[i] for i in library if i in sizes}
    undecided = [p for p, f in offered.items() if p not in {*paths, *skip_paths} and f.get("size") not in known_sizes]
    if undecided:
        # After a partial import Sonarr may drop the record, and nobody would remember the rest.
        raise ServiceError(
            "Server",
            "some files of the release are undecided, nothing was imported",
            "Add them to items, or ask the person and pass the rejected ones in skip_paths. An episode that TheTVDB does not have goes to "
            "skip_paths too, after the import copy_episodes brings it to the library",
            undecided=sorted(undecided),
        )

    def held(file: dict) -> list[dict]:
        return [e for e in every if e.get("episodeFileId") == file["id"]]

    to_send, same, conflicts, replaced = [], [], [], []
    doubts = [
        doubt(p, "the torrent in qBittorrent has no such file, so nobody can tell where it is from and whether it is complete")
        for p in paths
        if torrent is not None and file_of(p, torrent) is None
    ]
    for item in items:
        size = offered[item.path].get("size")
        old = [library[f] for f in {episodes[e].get("episodeFileId") for e in item.episode_ids} if f in library]
        numbers = [episode_number(episodes[e]) for e in item.episode_ids]
        equal = (
            len(old) == 1
            and facts.same_size(size, old[0], sizes)
            and all(episodes[e].get("episodeFileId") for e in item.episode_ids)
        )
        if equal and not allow_replace:
            same.append(item.path)
            continue
        about = [
            {"file": f.get("relativePath"), "size_bytes": f.get("size"), "episodes": [episode_number(e) for e in held(f)]}
            for f in old
        ]
        if old and not allow_replace:
            conflicts.append({"path": item.path, "size_bytes": size, "episodes": numbers, "library": about})
            continue
        to_send.append(item)
        replaced += [{**old_file, "replaced_by": item.path} for old_file in about]
        if equal:
            doubts.append(
                doubt(
                    item.path,
                    f"the library already has this very file as {', '.join(numbers)}. An import puts it there anew, without "
                    "the sound that was joined later. If that is not wanted, leave the file out of items",
                )
            )
        lost = [episode_number(e) for f in old for e in held(f) if e["id"] not in wanted]
        if lost:
            doubts.append(
                doubt(item.path, f"the file it replaces also holds {', '.join(lost)}: they will be left without a file")
            )
        twins = [
            episode_number(e)
            for f in library.values()
            if f not in old and facts.same_size(size, f, sizes)
            for e in held(f)
        ]
        if twins:
            doubts.append(
                doubt(item.path, f"named as {', '.join(numbers)}, but the library has a file of this very size as {', '.join(twins)}")
            )
    if conflicts:
        raise ServiceError(
            "Server",
            "these episodes already have another file, nothing was imported",
            "Ask the person. With allow_replace=true Sonarr will delete the old files",
            conflicts=conflicts,
        )
    plan = await track_plan(services, torrent or [], [i.path for i in to_send]) if to_send else None
    foreign = plan.pop("foreign") if plan else {}
    for path, tracks in foreign.items():
        doubts.append(
            doubt(
                path,
                f"Sonarr takes tracks for this video by the beginning of the name, so it would also take {', '.join(tracks)}, "
                "which belong to other episodes, and the sound of another episode may get into the library. With "
                "doubts_settled=true the release is imported without the tracks from its inner folders; those that lie "
                "right beside the video will still be mixed up",
            )
        )
    if doubts and not doubts_settled:
        raise ServiceError(
            "Server",
            "not everything is clear, nothing was imported",
            "Tell the person about every one of doubts and ask what to do. After the answer correct items, or repeat with "
            "doubts_settled=true if the person agrees with all of them",
            doubts=doubts,
        )
    if foreign and (plan := await track_plan(services, torrent or [], [i.path for i in to_send], inner=False)):
        # The person has agreed to go without the inner folders.
        plan.pop("foreign")

    imported: list[ImportItem] = []
    failed: list[str] = []
    if to_send:
        files = [await file_body(services, offered[i.path], i, series_id, download_id) for i in to_send]
        if foreign:
            # With a name that it can read Sonarr would look into the inner folders all the same.
            for body in files:
                body["folderName"] = None
        elif plan:
            # Sonarr looks for tracks in the inner folders, like "RUS Sound [Studio]", only when it can read the name
            # of the release. A whole season is named, because the name of one episode would be saved as the scene name.
            for item, body in zip(to_send, files, strict=True):
                body["folderName"] = f"Series S{episodes[item.episode_ids[0]]['seasonNumber']:02d}"
        job.update("importing")
        # The clock of Sonarr itself: ours may differ.
        since = await send_import(services, files)
        done = {
            (r.get("data") or {}).get("droppedPath")
            for r in await sonarr.download_history(download_id)
            if r["eventType"] == facts.IMPORTED and r["date"] >= since
        }
        imported = [i for i in to_send if i.path in done]
        failed = [i.path for i in to_send if i.path not in done]
    result: dict[str, Any] = {
        "imported": [
            {"path": i.path, "episodes": [episode_number(episodes[e]) for e in i.episode_ids]} for i in imported
        ],
        "already_in_library": sorted([*same, *(set(offered) - {*paths, *skip_paths})]),
        "not_imported": failed,
        "replaced_files": [f for f in replaced if f["replaced_by"] not in failed],
        "separate_tracks": plan if imported else None,
        "skipped": sorted(set(skip_paths)),
        # The state after the import: what is there now and what is still missing.
        "series": (await cards(services, [await sonarr.series_by_id(series_id)]))[0],
    }
    if failed:
        result["queue"] = "the server did not touch the record"
        result["hint"] = (
            "Not everything was imported. Sonarr may have removed the record from the queue, but these files are not imported. "
            "A frequent cause: renaming is off in Sonarr, and the files of a pack get the same name. "
            "The exact cause is in the log of Sonarr: logs with source=sonarr"
        )
    elif remove_after:
        result["queue"] = await remove_one(services, download_id, settle=bool(imported))
    return result


def doubt(path: str, text: str) -> dict:
    return {"path": path, "doubt": text}


def episode_number(episode: dict) -> str:
    return f"S{episode['seasonNumber']:02d}E{episode['episodeNumber']:02d}"


async def file_body(services: Services, offered: dict, item: ImportItem, series_id: int, download_id: str) -> dict:
    return {
        "path": item.path,
        "folderName": offered.get("folderName"),
        "seriesId": series_id,
        "episodeIds": list(dict.fromkeys(item.episode_ids)),
        "quality": await quality_object(services, item.quality, offered.get("quality")) if item.quality else offered.get("quality"),
        "languages": await language_objects(services, item.languages) if item.languages else offered.get("languages"),
        "releaseGroup": item.release_group or offered.get("releaseGroup"),
        "indexerFlags": offered.get("indexerFlags") or 0,
        "releaseType": offered.get("releaseType") or "unknown",
        "downloadId": download_id,
    }


async def send_import(services: Services, files: list[dict]) -> str:
    """Run ManualImport to the end; returns when it was queued, by the clock of Sonarr."""
    command = await services.sonarr.send_command({"name": "ManualImport", "importMode": "copy", "files": files})
    deadline = time.monotonic() + IMPORT_TIMEOUT
    while command["status"] in ("queued", "started"):
        if time.monotonic() > deadline:
            raise ServiceError("Sonarr", "has been importing for more than two hours", "Check the state in Sonarr")
        await asyncio.sleep(1)
        command = await services.sonarr.command(command["id"])
    if command["status"] != "completed":
        raise ServiceError(
            "Sonarr",
            f"did not finish the import, state: {command['status']}",
            "Some files may have been imported, check pending_imports and series_overview",
        )
    return command["queued"]


def sound_apart(services: Services, home: Path) -> dict[Path, list[str]] | None:
    """Videos with separate sound on the disk; None when the server does not see the library."""
    try:
        services.media.folder(home.parent)
        return separate_sound(home)
    except ServiceError:
        return None


def name_on_disk(video: Path) -> str:
    found = numbers(video.stem)
    return (f"S{found.season:02d}E{found.first:02d}" + (f"-E{found.last:02d}" if found.last > found.first else "")) if found else video.name


async def join(services: Services, job: Job, series_id: int, nothing_to_import: bool = False) -> dict:
    """Ask the script inside the container of Sonarr to join the tracks: only it has the files and ffmpeg."""
    sonarr = services.sonarr
    series = await sonarr.series_by_id(series_id)
    gate.before_plex(await gate.enter(services, series), "join_audio")
    if not nothing_to_import:
        await gate.nothing_waits(services, series_id, "join_audio")
    home = Path(series["path"])
    script = next(
        (
            n
            for n in await sonarr.notifications()
            if n.get("implementation") == "CustomScript"
            and any(str(f.get("value") or "").endswith(f"/{SCRIPT}") for f in n["fields"] if f["name"] == "path")
        ),
        None,
    )
    if script is None:
        raise ServiceError(
            "Sonarr",
            f"has no custom script {SCRIPT}",
            "The person sets it up once: the section about sound in separate files in README.md of this server",
        )
    before = {f["id"]: f.get("size") for f in await sonarr.episode_files(series_id)}
    apart = await asyncio.to_thread(sound_apart, services, home)
    label = f"join-audio-{series_id}"
    # Left from a run that was cut short.
    for tag in [t for t in await sonarr.tags() if t["label"] == label]:
        await sonarr.remove_tag(tag["id"])
    tag = await sonarr.add_tag(label)
    job.update("joining")
    problem = None
    try:
        await sonarr.test_notification(script, JOIN_TIMEOUT)
    except ServiceError as error:
        if error.status != 400:
            raise
        problem = (
            "some tracks were not joined, these files stayed as they were. Tell the person which ones, see still_separate. The reasons are in "
            "/config/logs/join-audio.txt inside the container of Sonarr, which only the person can open"
        )
    finally:
        ignored = any(t["id"] == tag["id"] for t in await sonarr.tags())
        if ignored:
            await sonarr.remove_tag(tag["id"])
    if ignored:
        raise ServiceError(
            "Sonarr",
            f"started {SCRIPT}, but it did not take the request",
            "The script is of an older version or has no ffmpeg: the person copies the new one from the folder sonarr of this server",
        )
    # Sonarr learns the new sizes and the languages of the sound only from the disk.
    job.update("rescanning")
    command = await sonarr.send_command({"name": "RescanSeries", "seriesId": series_id})
    for _ in range(RESCAN_SECONDS):
        if command["status"] not in ("queued", "started"):
            break
        await asyncio.sleep(1)
        command = await sonarr.command(command["id"])
    busy = command["status"] in ("queued", "started")
    read = busy or command["status"] == "completed"
    files, episodes = await asyncio.gather(sonarr.episode_files(series_id), sonarr.episodes(series_id))
    changed = {f["id"]: f for f in files if f["id"] in before and f.get("size") != before[f["id"]]}

    def languages(file: dict | None) -> str | None:
        return ((file or {}).get("mediaInfo") or {}).get("audioLanguages")

    left = await asyncio.to_thread(sound_apart, services, home) if apart is not None else None
    if left is None:
        joined = [
            {"episode": episode_number(e), "audio_languages": languages(changed[e["episodeFileId"]])}
            for e in episodes
            if e.get("episodeFileId") in changed
        ]
    else:
        # The disk knows also the episodes that Sonarr does not, those from copy_episodes.
        known = {f.get("path"): f for f in files}
        joined = [
            {"episode": name_on_disk(video), "audio_languages": languages(known.get(str(video)))}
            for video in sorted(apart or {})
            if video not in left
        ]
    return {
        "series": series["title"],
        "joined": joined,
        "still_separate": [{"episode": name_on_disk(video), "tracks": tracks} for video, tracks in sorted((left or {}).items())],
        "problem": problem,
        "hint": ("The script has ended and the list is complete, but Sonarr has not read the files again yet, so audio_languages may be old")
        + (". still_separate were not joined, tell the person" if left else "")
        if left is not None and (busy or not read)
        else "The script has ended, but Sonarr could not read the files again, so the list may be incomplete. The cause is in "
        "the log: logs with source=sonarr. The person can press Refresh & Scan of the series in Sonarr"
        if not read
        else "The script has ended, but Sonarr is still busy and has not read the files again, so the list may be incomplete. "
        "Look at audio_languages in series_overview in a few minutes, do not start the command again"
        if busy
        else None
        if problem
        else "still_separate were not joined: the script leaves such files as they are. Tell the person"
        if left
        else None
        if joined
        else "No video of this series has a separate sound track beside it that could be joined",
    }


async def remove(services: Services, download_ids: list[str]) -> dict:
    results = {}
    for download_id in dict.fromkeys(d.upper() for d in download_ids):
        results[download_id] = await remove_one(services, download_id)
    return {"queue": results, "hint": "The torrents and the files stayed in qBittorrent"}


async def remove_one(services: Services, download_id: str, settle: bool = False) -> str:
    """Remove a download from the Sonarr queue; an absent record is a success."""
    sonarr = services.sonarr
    records: list[dict] = []
    # After a complete import Sonarr drops the record by itself within seconds.
    for attempt in range(12 if settle else 1):
        if attempt:
            await asyncio.sleep(1)
        records = [r for r in await sonarr.queue() if same_download(r, download_id)]
        if not records:
            return "the record was removed" if settle else "no record in the queue"
    if records[0].get("status") != "completed":
        return f"not downloaded yet, state: {state(records)}. The record was kept"
    if not any(r.get("seriesId") for r in records) and not any(
        r["eventType"] == facts.IMPORTED for r in await sonarr.download_history(download_id)
    ):
        return (
            "the record was kept: Sonarr did not find out the series and imported nothing from the torrent, "
            "it would not remember such a removal and the record would come back"
        )
    try:
        # One record is enough: Sonarr removes the whole download, the others would answer 404.
        await sonarr.remove_queue_item(records[0]["id"])
    except ServiceError as error:
        if error.status != 404:
            raise
    return "the record was removed"
