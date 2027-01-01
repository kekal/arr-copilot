"""grab_release, downloads, add_series."""

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import Field

from .. import gate, instructions
from ..cards import cards, full_card
from ..compact import human_size, human_time
from ..errors import ServiceError
from ..jobs import Job
from ..selection import all_but, find_files, kind, with_tracks
from ..services import Services
from ..torrent import VIDEO, Torrent, magnet_hash
from .search import READ, Release, Search, get_search, load_torrent, profile_usage

STATES = {
    "allocating": "preparing",
    "metaDL": "getting the list of files",
    "checkingDL": "checking files",
    "checkingUP": "checking files",
    "checkingResumeData": "preparing",
    "moving": "moving files",
    "downloading": "downloading",
    "forcedDL": "downloading",
    "stalledDL": "waiting for seeders, normal in the first minutes",
    "queuedDL": "queued",
    "pausedDL": "paused",
    "uploading": "downloaded, seeding",
    "forcedUP": "downloaded, seeding",
    "stalledUP": "downloaded, seeding",
    "queuedUP": "downloaded",
    "pausedUP": "downloaded, seeding is paused",
    "missingFiles": "error: files are gone from the disk",
    "error": "error",
}


def register(mcp: MCPServer, services: Services) -> None:
    def tool(name: str, annotations: ToolAnnotations):
        return mcp.tool(name, description=instructions.TOOLS[name], annotations=annotations, structured_output=False)

    @tool("grab_release", ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False))
    async def grab_release(
        ctx: Context,
        job_id: Annotated[str, Field(description="The job from search_start")],
        release_id: Annotated[str, Field(description="The release the person has chosen, from the result of this job")],
        episode_ids: Annotated[
            list[int] | None,
            Field(
                description="All real episodes of the release, those already in the library too; with only_files those of the "
                "chosen files. Only for a release from Sonarr, required there unless with_category=false"
            ),
        ] = None,
        quality: Annotated[
            str | None,
            Field(description="Only for a release from Sonarr. Name of the quality, for example WEBDL-1080p"),
        ] = None,
        languages: Annotated[
            list[str] | None, Field(description="Only for a release from Sonarr. In English: Russian")
        ] = None,
        only_files: Annotated[
            list[str] | None,
            Field(
                min_length=1,
                description="Leave empty to download the whole release, as usual. Only when the person asked for a part: names of "
                "the video files from release_details. Their separate tracks are added by themselves",
            ),
        ] = None,
        with_category: Annotated[
            bool,
            Field(
                description="Leave true, as usual. False in two cases: the series has episodes_by_plex, or the person wants the release "
                "apart from the library. It then goes to qBittorrent with the category media-agent, and Sonarr neither sees nor imports it"
            ),
        ] = True,
    ) -> CallToolResult:
        return await services.run(
            ctx,
            "grab_release",
            lambda job: grab(
                services, job_id, release_id, episode_ids or [], quality, languages, only_files or [], with_category
            ),
            key=(job_id, release_id),
            arguments=(episode_ids, quality, languages, only_files, with_category),
        )

    @tool("choose_files", ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def choose_files(
        ctx: Context,
        hash: Annotated[str, Field(description="The hash from downloads")],
        switch_on: Annotated[
            list[str] | None, Field(description="Names of files to download, from files_off of downloads with hash")
        ] = None,
        switch_off: Annotated[
            list[str] | None, Field(description="Names of files not to download, from files of downloads with hash")
        ] = None,
    ) -> CallToolResult:
        return await services.run(
            ctx, "choose_files", lambda job: change_files(services, hash, switch_on or [], switch_off or [])
        )

    @tool("downloads", READ)
    async def downloads(
        ctx: Context,
        active_only: Annotated[bool, Field(description="Only unfinished downloads")] = True,
        hash: Annotated[
            str | None,
            Field(description="Show one download and its files. The hash is in the common list of downloads"),
        ] = None,
    ) -> CallToolResult:
        if hash:
            return await services.run(ctx, "downloads", lambda job: one_download(services, hash))
        return await services.run(ctx, "downloads", lambda job: list_downloads(services, active_only))

    @tool("add_series", ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True))
    async def add_series(
        ctx: Context,
        tvdb_id: Annotated[int, Field(description="tvdb_id from series_overview")],
        quality_profile: Annotated[str | None, Field(description="Name of the quality profile")] = None,
        root_folder: Annotated[str | None, Field(description="Path of the root folder")] = None,
        monitor: Annotated[
            Literal["all", "future", "missing", "existing", "recent", "pilot", "firstSeason", "lastSeason", "none"],
            Field(
                description="Which episodes Sonarr monitors by itself, all: every one except specials. Leave all unless "
                "the person asked otherwise. The choice does not affect your searches, downloads and imports"
            ),
        ] = "all",
        series_type: Annotated[
            Literal["standard", "anime", "daily"] | None,
            Field(description="Type of the series in Sonarr, anime for anime"),
        ] = None,
    ) -> CallToolResult:
        return await services.run(
            ctx,
            "add_series",
            lambda job: add(services, tvdb_id, quality_profile, root_folder, monitor, series_type),
            key=tvdb_id,
            arguments=(quality_profile, root_folder, monitor, series_type),
        )


async def grab(
    services: Services,
    job_id: str,
    release_id: str,
    episode_ids: list[int],
    quality: str | None,
    languages: list[str] | None,
    only_files: list[str],
    with_category: bool,
) -> dict:
    found = get_search(services, job_id)
    release = found.pick(release_id)
    if with_category:
        series = await services.sonarr.series_by_id(found.series_id)
        if (await gate.remembered(services, series))["by_plex"]:
            raise ServiceError(
                "Server",
                f"the episodes of {series['title']} have the order of Plex, and with the category of Sonarr it would import this release "
                "by itself under its own numbers, over other episodes. Nothing was downloaded",
                "Repeat with with_category=false. When the download has ended, copy_episodes puts it into the library under its number of Plex",
            )
    if only_files:
        await check_files(services, release, only_files)
    # Sonarr itself always sets its category, so without one its releases go straight to qBittorrent too.
    if release.source == "jackett" or not with_category:
        return await grab_directly(services, release, only_files, with_category)
    if not episode_ids:
        raise ServiceError("Server", "a release from Sonarr needs episode_ids", "Pass all real episodes of the release")
    episodes = await check_episodes(services, found.series_id, episode_ids)
    if only_files and release.hash and (known := await services.qbittorrent.find(release.hash)):
        # Files chosen for it earlier must not be switched off.
        return already_there(known, await sonarr_category(services))
    body = {
        "guid": release.raw["guid"],
        "indexerId": release.raw["indexerId"],
        "shouldOverride": True,
        "seriesId": found.series_id,
        "episodeIds": list(dict.fromkeys(episode_ids)),
        "quality": await quality_object(services, quality, release.raw["quality"]) if quality else release.raw["quality"],
        "languages": await language_objects(services, languages) if languages else release.raw["languages"],
    }
    answer = {
        "status": "sent",
        "title": release.title,
        "episodes": sorted((e["seasonNumber"], e["episodeNumber"]) for e in episodes),
        "hint": "Sonarr has sent the release to download. The progress is in downloads",
    }
    try:
        await services.sonarr.grab(body)
    except ServiceError as error:
        # Sonarr remembers found releases for 30 minutes; the release was certainly not downloaded.
        if error.status != 404 or "cache" not in error.reason:
            raise
    else:
        return await leave_only(services, release, only_files, answer)
    again, _ = services.jobs.start(
        "regrab",
        lambda job: regrab(services, job, found, release, body, answer, only_files),
        (job_id, release_id),
        (episode_ids, quality, languages, only_files),
    )
    return {"job_id": again.id, "hint": "The result is out of date, searching again. Wait through job_status"}


async def regrab(
    services: Services, job: Job, found: Search, old: Release, body: dict, answer: dict, only_files: list[str]
) -> dict:
    job.update("regrab_search")
    for raw in await services.sonarr.releases(services.config.sonarr_search_timeout, **found.target):
        if (raw["indexerId"], raw["guid"]) == (body["indexerId"], body["guid"]):
            changed = [
                f"{label}: was '{before}', now '{after}'"
                for label, before, after in (
                    ("title", old.raw["title"], raw["title"]),
                    ("size", old.raw.get("size"), raw.get("size")),
                )
                if before != after
            ]
            if changed:
                raise ServiceError(
                    "Sonarr",
                    "the release has changed, nothing was downloaded",
                    "Start the search again and show the release to the person",
                    changes=changed,
                )
            await services.sonarr.grab(body)
            return await leave_only(services, old, only_files, answer)
    raise ServiceError(
        "Sonarr", "the release has disappeared from the search, nothing was downloaded", "Start the search again"
    )


async def check_files(services: Services, release: Release, only_files: list[str]) -> None:
    """Before anything is downloaded: the list of files must be known and have these names."""
    torrent = await load_torrent(services, release)
    if torrent is None:
        raise ServiceError(
            "Server",
            "a magnet link does not tell its files before the download, nothing was downloaded",
            "Offer the person to download it without only_files and to switch off the rest with choose_files as soon as "
            "downloads with hash shows the files",
        )
    release.hash = torrent.hash or release.hash
    names = [name for name, _ in torrent.files]
    if not any(kind(names[i], VIDEO) for i in find_files(names, only_files)):
        raise ServiceError(
            "Server",
            "only_files names no video, nothing was downloaded",
            "Name the video files, their separate tracks are added by themselves",
            files=[name for name in names if kind(name, VIDEO)][:50],
        )


async def leave_only(services: Services, release: Release, only_files: list[str], answer: dict) -> dict:
    """The release is already in qBittorrent or on its way there, so a failure here must not look like "not downloaded"."""
    if not only_files:
        return answer
    try:
        for _ in range(30):
            if release.hash and await services.qbittorrent.find(release.hash):
                break
            await asyncio.sleep(0.5)
        else:
            raise ServiceError("qBittorrent", "does not show the torrent yet", "")
        names = [f.name for f in await services.qbittorrent.all_files(release.hash)]
        await services.qbittorrent.switch_files(release.hash, all_but(names, only_files), False)
    except ServiceError as error:
        where = f"its hash is {release.hash}" if release.hash else "the hash is in downloads"
        return answer | {
            "problem": f"The files were not chosen, the whole release is being downloaded: {error.reason}",
            "hint": f"Tell the person and switch off the rest with choose_files, {where}",
        }
    return answer | {"hash": release.hash, **await files_fact(services, release.hash)}


async def change_files(services: Services, torrent_hash: str, switch_on: list[str], switch_off: list[str]) -> dict:
    if not switch_on and not switch_off:
        raise ServiceError("Server", "no files are named", "Pass switch_on or switch_off")
    known = await services.qbittorrent.find(torrent_hash)
    if known is None:
        raise ServiceError("qBittorrent", "has no such torrent", "Take the hash from downloads without parameters")
    files = await services.qbittorrent.all_files(torrent_hash)
    if not files:
        raise ServiceError("qBittorrent", "has not got the list of files yet", "Repeat in a minute")
    names = [f.name for f in files]
    named_on, named_off = find_files(names, switch_on), find_files(names, switch_off)
    if named_on & named_off:
        raise ServiceError("Server", "the same file is in switch_on and in switch_off", "Name every file once")
    on = with_tracks(names, named_on) - named_off
    stay = {i for i, f in enumerate(files) if (f.wanted or i in named_on) and kind(names[i], VIDEO)} - named_off
    # A track may belong to several videos: it goes only with the last of them, or when it is named itself.
    off = named_off | (with_tracks(names, named_off) - with_tracks(names, stay) - named_on)
    left = ({i for i, f in enumerate(files) if f.wanted} - off) | on
    if not any(kind(names[i], VIDEO) for i in left):
        raise ServiceError(
            "Server", "no video would be left in the download", "The person can delete a torrent in qBittorrent"
        )
    await services.qbittorrent.switch_files(torrent_hash, on, True)
    await services.qbittorrent.switch_files(torrent_hash, off, False)
    more = any(files[i].progress < 1 for i in on)
    category = await watched(services) if more else None
    if more:
        # qBittorrent counts the percent anew only every second or two and says "100" until then.
        for _ in range(10):
            torrent = await services.qbittorrent.find(torrent_hash)
            if torrent is None or torrent.get("progress", 0) < 1:
                break
            await asyncio.sleep(0.5)
    return {
        **await one_download(services, torrent_hash),
        "hint": (
            None
            if not more
            else "The files are being downloaded, the progress is in downloads. Import them with pending_imports and this hash "
            "as download_id: a release that was already imported does not come back to the list"
            if known.get("category") and known["category"] == category
            else "The files are being downloaded, the progress is in downloads with hash. Sonarr did not answer, so it is not known whether "
            "this torrent is one of its own"
            if category is None and not past_sonarr(known)
            else "The files are being downloaded, the progress is in downloads with hash. The torrent has a category of the person, so Sonarr "
            "does not see it"
            if not past_sonarr(known)
            else "The files are being downloaded, the progress is in downloads with hash. Sonarr does not see this torrent and does not "
            "import it; for a series with episodes_by_plex copy_episodes brings it to the library when the download has ended"
        ),
    }


async def files_fact(services: Services, torrent_hash: str) -> dict:
    """The chosen files as usual, and apart from them the names of those that are switched off."""
    files = await services.qbittorrent.all_files(torrent_hash)
    summary = Torrent("", tuple((f.name, f.size) for f in files if f.wanted), None).summary()
    off = [f.name for f in files if not f.wanted]
    # Nothing at all is a magnet link that has not got its list; a torrent without video has an empty one.
    return {**summary, "files": summary["files"] if files else None, "files_off": sorted(off)}


async def check_episodes(services: Services, series_id: int, episode_ids: list[int]) -> list[dict]:
    known = {e["id"]: e for e in await services.sonarr.episodes(series_id)}
    foreign = [i for i in episode_ids if i not in known]
    if foreign:
        raise ServiceError(
            "Server",
            f"episodes {foreign} do not belong to the series {series_id}",
            "Take episode_id from series_overview",
        )
    return [known[i] for i in dict.fromkeys(episode_ids)]


async def quality_object(services: Services, name: str, now: dict | None) -> dict:
    """The quality by its name. That the file is a repack or a second version is a mark of its own and stays."""
    qualities = [d["quality"] for d in await services.sonarr.quality_definitions()]
    for item in qualities:
        if item["name"].casefold() == name.casefold():
            revision = (now or {}).get("revision") or {"version": 1, "real": 0, "isRepack": False}
            return {"quality": item, "revision": revision}
    raise ServiceError(
        "Sonarr", f"has no quality '{name}'", "Choose a name from the list", options=[q["name"] for q in qualities]
    )


async def language_objects(services: Services, names: list[str]) -> list[dict]:
    known = {
        item["name"].casefold(): {"id": item["id"], "name": item["name"]} for item in await services.sonarr.languages()
    }
    unknown = [name for name in names if name.casefold() not in known]
    if unknown:
        raise ServiceError(
            "Sonarr", f"has no languages: {', '.join(unknown)}", "Give the English name, for example Russian"
        )
    return [known[name.casefold()] for name in names]


# Downloads that Sonarr must not see. The label is only there to find them again, in any conversation.
PAST_SONARR = "media-agent"


def past_sonarr(torrent: dict) -> bool:
    return (torrent.get("category") or "") in ("", PAST_SONARR)


async def sonarr_category(services: Services) -> str:
    """The category that Sonarr watches in qBittorrent."""
    if services.config.sonarr_category:
        return services.config.sonarr_category
    clients = [
        c
        for c in await services.sonarr.download_clients()
        if c.get("implementation") == "QBittorrent" and c.get("enable")
    ]
    if clients:
        first = min(clients, key=lambda c: (c.get("priority", 1), c["id"]))
        category = next((f.get("value") for f in first["fields"] if f["name"] == "tvCategory"), None)
        if category:
            return category
    raise ServiceError(
        "Sonarr",
        "has no category for qBittorrent in its settings",
        "Set the category in the download client of Sonarr or in SONARR_CATEGORY: without it Sonarr will not see the torrent",
    )


async def watched(services: Services) -> str | None:
    """The same, None when Sonarr does not answer or has none."""
    try:
        return await sonarr_category(services)
    except ServiceError:
        return None


async def grab_directly(services: Services, release: Release, only_files: list[str], with_category: bool) -> dict:
    """Straight to qBittorrent, past Sonarr."""
    category = await sonarr_category(services) if with_category else PAST_SONARR
    if not with_category and await watched(services) == PAST_SONARR:
        raise ServiceError(
            "Server", f"cannot hide this download from Sonarr, which itself watches the category {PAST_SONARR}. Nothing was downloaded",
            "The person gives the download client of Sonarr another category",
        )  # fmt: skip
    torrent = await load_torrent(services, release)
    if torrent is not None:
        # The file itself is sent, so qBittorrent needs no access to Jackett.
        source, torrent_hash = release.torrent, torrent.hash
        if torrent_hash is None:
            raise ServiceError("qBittorrent", "does not support torrents of version 2 only", "Choose another release")
    else:
        source, torrent_hash = release.magnet, magnet_hash(release.magnet or "")
        if torrent_hash is None:
            raise ServiceError("Tracker", "the magnet link has no hash of version 1", "Choose another release")
    if known := await services.qbittorrent.find(torrent_hash):
        return already_there(known, category, with_category)
    added = await services.qbittorrent.add(source, torrent_hash, category)
    if added is None:
        raise ServiceError(
            "qBittorrent", "did not add the torrent", "Check the log of qBittorrent, then repeat or choose another one"
        )
    if added.get("category") != category:
        raise ServiceError(
            "qBittorrent",
            f"added the torrent without the category '{category}', "
            + ("Sonarr will not see it" if with_category else "downloads without hash will not list it"),
            "The person sets the category in qBittorrent",
            hash=torrent_hash,
        )
    release.hash = torrent_hash
    answer = {
        "status": "added",
        **download_fact(added),
        "category": category,
        "hint": "The progress is in downloads. The torrent went straight to qBittorrent, so episode_ids, quality and languages "
        "are not kept: name them at the import through pending_imports and import_files"
        if with_category
        else "Sonarr does not see this torrent and will not import it, downloads lists it with past_sonarr. If the series has "
        "episodes_by_plex, copy_episodes brings it to the library when the download has ended",
    }
    return await leave_only(services, release, only_files, answer)


def already_there(torrent: dict, category: str, with_category: bool = True) -> dict:
    note = ""
    if with_category and torrent.get("category") != category:
        note = f". Its category is not '{category}', Sonarr does not see it"
    elif not with_category and not past_sonarr(torrent):
        note = f". It has the category '{torrent['category']}': if that is the one of Sonarr, Sonarr may import it"
    elif not with_category and not torrent.get("category"):
        note = ". It has no category, so only downloads with its hash shows it"
    return {
        "status": "already_exists",
        **download_fact(torrent),
        "category": torrent.get("category"),
        "hint": f"The torrent is already in qBittorrent, nothing was added and its files were not changed, see choose_files{note}",
    }


def added_on(seconds: int | None) -> str | None:
    return f"{datetime.fromtimestamp(seconds, UTC):%d.%m.%Y %H:%M} UTC" if seconds and seconds > 0 else None


def download_fact(torrent: dict) -> dict:
    speed, size, whole = torrent.get("dlspeed"), torrent.get("size"), torrent.get("total_size")
    # The own estimate of qBittorrent counts from the average speed and is far too long at the start.
    left = torrent.get("amount_left", 0) / speed if speed else 0
    state = torrent.get("state") or ""
    return {
        "title": torrent["name"],
        "hash": torrent["hash"],
        "past_sonarr": past_sonarr(torrent) or None,
        "added": added_on(torrent.get("added_on")),
        "percent": int(torrent.get("progress", 0) * 1000) / 10,
        "size": human_size(torrent.get("size")),
        "size_of_all_files": human_size(whole) if whole and size and whole > size else None,
        "speed": f"{human_size(speed)}/s" if speed else None,
        "time_left": human_time(left) if left >= 1 else None,
        "connected_seeders": torrent.get("num_seeds") if torrent.get("progress", 0) < 1 else None,
        "state": STATES.get(state, state),
    }


async def list_downloads(services: Services, active_only: bool) -> dict:
    category = await sonarr_category(services)
    torrents = await services.qbittorrent.torrents(category=category)
    if category != PAST_SONARR:
        torrents = [*torrents, *await services.qbittorrent.torrents(category=PAST_SONARR)]
    shown = [t for t in torrents if not active_only or t.get("progress", 0) < 1]
    facts_of = [download_fact(t) for t in shown]
    if category == PAST_SONARR:
        # Sonarr itself uses this name, then it tells nothing.
        facts_of = [fact | {"past_sonarr": None} for fact in facts_of]
    result: dict[str, Any] = {"category": category, "total": len(shown), "downloads": facts_of}
    if active_only and len(torrents) > len(shown):
        done = [t for t in torrents if t.get("progress", 0) >= 1]
        own = sum(past_sonarr(t) for t in done) if category != PAST_SONARR else 0
        result["hint"] = f"Finished: {len(done)}, active_only=false lists them. Those of Sonarr that are not imported yet are in pending_imports" + (
            f". {own} of the finished ones went past Sonarr, pending_imports does not show these" if own else ""
        )
    return result


async def one_download(services: Services, torrent_hash: str) -> dict:
    """The files too: for a magnet link this is the first chance to see them."""
    torrent = await services.qbittorrent.find(torrent_hash)
    if torrent is None:
        raise ServiceError("qBittorrent", "has no such torrent", "Take the hash from downloads without parameters")
    return {**download_fact(torrent), **await files_fact(services, torrent_hash)}


async def add(
    services: Services,
    tvdb_id: int,
    quality_profile: str | None,
    root_folder: str | None,
    monitor: str,
    series_type: str | None,
) -> dict:
    sonarr = services.sonarr
    library, profiles, folders = await asyncio.gather(
        sonarr.series(), sonarr.settings("quality_profiles"), sonarr.root_folders()
    )
    if own := next((s for s in library if s["tvdbId"] == tvdb_id), None):
        return {"status": "already_exists", "title": own["title"], **(await cards(services, [own]))[0]}
    profile = choose(profiles, "name", quality_profile)
    folder = choose(folders, "path", root_folder)
    if profile is None or folder is None:
        return {
            "status": "not_added",
            "quality_profiles": profile_usage(profiles, library) if profile is None else None,
            "root_folders": [f["path"] for f in folders] if folder is None else None,
            "hint": "Nothing was added. Ask the person which option to choose and repeat the command. Advise the profile "
            "used by most series",
        }
    found = [s for s in await sonarr.lookup(f"tvdb:{tvdb_id}") if s["tvdbId"] == tvdb_id]
    if not found:
        raise ServiceError(
            "Sonarr", f"did not find a series with tvdb_id={tvdb_id}", "Take tvdb_id from series_overview"
        )
    body = {
        **found[0],
        "qualityProfileId": profile["id"],
        "rootFolderPath": folder["path"],
        "monitored": True,
        "seasonFolder": True,
        "addOptions": {"monitor": monitor, "searchForMissingEpisodes": False, "searchForCutoffUnmetEpisodes": False},
    }
    if series_type:
        body["seriesType"] = series_type
    created = await sonarr.add_series(body)
    # Sonarr loads the episodes after it has answered.
    episodes: list[dict] = []
    for _ in range(20):
        if episodes := await sonarr.episodes(created["id"]):
            break
        await asyncio.sleep(1)
    return {
        "status": "added",
        "series_id": created["id"],
        "title": created["title"],
        "card": await full_card(
            services, created, episodes, await sonarr.wanted(), (await gate.remembered(services, created))["by_plex"]
        ),
        "type": created.get("seriesType"),
        "quality_profile": profile["name"],
        "root_folder": folder["path"],
        "episodes": len(episodes),
        "hint": "Now it can be searched for: search_start"
        if episodes
        else "Sonarr is still loading the episodes, wait a little",
    }


def choose(options: list[dict], key: str, wanted: str | None) -> dict | None:
    if wanted is None:
        return options[0] if len(options) == 1 else None

    def same(value: str) -> str:
        return value.casefold().rstrip("/\\")

    return next((o for o in options if same(o[key]) == same(wanted)), None)
