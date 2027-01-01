"""plex_order, episode_titles."""

import asyncio
import logging
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import Field

from .. import facts, frames, gate, instructions
from ..cards import by_season
from ..errors import ServiceError
from ..jobs import Job
from ..library import Shelf, numbers, some
from ..rows import natural, season_and_episodes
from ..services import IMAGES, Services
from ..titles import simple
from ..torrent import VIDEO
from .search import READ

log = logging.getLogger(__name__)
STEP = 3
MAX_PAGES = 4
# Seven lines of a picture, one episode on it.
MAX_MOMENTS = 42


def register(mcp: MCPServer, services: Services) -> None:
    def tool(name: str, annotations: ToolAnnotations):
        return mcp.tool(name, description=instructions.TOOLS[name], annotations=annotations, structured_output=False)

    @tool("plex_order", READ)
    async def plex_order(
        ctx: Context,
        url: Annotated[str, Field(description="Address of the show, for example https://watch.plex.tv/show/paw-patrol")],
        seasons: Annotated[
            list[int] | None, Field(description="Seasons of Plex, 0 are specials. Empty: all of them, a page for each")
        ] = None,
        series_id: Annotated[
            int | None,
            Field(description="Id from series_overview: the episode of Sonarr, the file on the disk and the number in the release stand beside"),
        ] = None,
    ) -> CallToolResult:
        return await services.run(ctx, "plex_order", lambda job: order(services, job, url, seasons or [], series_id))

    @tool("episode_titles", READ)
    async def episode_titles(
        ctx: Context,
        series_id: Annotated[int | None, Field(description="Files of this series in the library, together with season")] = None,
        season: Annotated[int | None, Field(ge=0, description="The season in the names of the files")] = None,
        hash: Annotated[str | None, Field(description="Files of this download, the hash from downloads")] = None,
        paths: Annotated[
            list[str] | None, Field(description="These files only, for example those without a title on the first pictures")
        ] = None,
        start: Annotated[float, Field(ge=0, description="The first moment in seconds")] = 0,
        end: Annotated[float, Field(ge=0, description="The last moment in seconds")] = 120,
        step: Annotated[float, Field(ge=1, description="Seconds between two frames of an episode")] = STEP,
        offset: Annotated[int, Field(ge=0, description="The file to start from, next_offset of the answer")] = 0,
        sample: Annotated[
            int | None, Field(ge=1, description="Only so many files from the middle of the list: 2 to find the moment of the title")
        ] = None,
    ) -> CallToolResult:
        return await services.run(
            ctx,
            "episode_titles",
            lambda job: titles(services, job, series_id, season, hash, paths, start, end, step, offset, sample),
        )


async def order(services: Services, job: Job, url: str, wanted: list[int], series_id: int | None) -> dict:
    slug = services.plex.slug(url)
    known = await services.plex.seasons(slug)
    if missing := sorted(set(wanted) - set(known)):
        raise ServiceError("Plex", f"has no such seasons: {missing}", "Choose from the list", seasons=known)
    chosen = sorted(set(wanted)) or known
    found: dict[int, dict[int, str]] = {}
    minutes: dict[int, dict[int, int]] = {}
    problems = []
    for season in chosen:
        job.update("reading_order", read=len(found), total=len(chosen))
        try:
            found[season] = await services.plex.episodes(slug, season)
            minutes[season] = await services.plex.minutes(slug, season)
            gaps = sorted(set(range(1, max(found[season]) + 1)) - set(found[season]))
            untitled = [n for n, title in found[season].items() if not title]
            if gaps and season:
                problems.append(f"Season {season}: the page does not have the numbers {gaps}")
            if untitled:
                problems.append(f"Season {season}: the titles of {untitled} could not be read")
        except ServiceError as error:
            problems.append(f"Season {season}: {error.reason}")
    if not found:
        raise ServiceError("Plex", "; ".join(problems), "Tell the person that the order could not be read, do not make it up")
    result: dict[str, Any] = {"show": slug, "all_seasons": known, "problems": problems}
    beside: dict[tuple[int, int], dict[str, str | None]] = {}
    if series_id is not None:
        whole = set(found) == set(known)
        beside, result["sonarr"] = await compare(services, series_id, found, whole)
    result["seasons"] = [
        {
            "season": season,
            "episodes": [
                {
                    "episode": number, "title": title or None, "minutes": minutes.get(season, {}).get(number),
                    **beside.get((season, number), {}),
                }
                for number, title in episodes.items()
            ],
        }
        for season, episodes in found.items()
    ]
    result["hint"] = "The numbers are those of Plex. " + (
        "sonarr is there only where the title is the same and there is one such episode on each side"
        + (
            ". without_a_pair are the episodes of Sonarr that are left"
            if set(found) == set(known)
            else ", among the seasons that were read: another season of Plex may have the same title"
        )
        + ". file is the number in the name of the file in the library, minutes the length of the episode in Plex, file_minutes that of the "
        "file. "
        + (
            "No file: the episode is missing, or it lies in the file before it, when file_minutes there is as long as both episodes together. "
            if result["sonarr"]["episodes_by_plex"]
            else "In this series the file is found through sonarr, so without sonarr there is no file here, even when it is on the disk. "
        )
        + "release is the number the episode had in the release it was imported from. "
        + (
            "files_without_a_pair are in the library, but nothing tells which episode of Plex they are. "
            if set(found) == set(known) and not result["sonarr"]["problem"]
            else "Which files of the library have no pair is not known this time. "
        )
        + "Match the rest "
        "yourself by titles, history, sizes and episode_titles; what is not certain, ask the person"
        if series_id is not None
        else "Pass series_id to see the episodes of Sonarr beside them"
    )
    return result


async def compare(
    services: Services, series_id: int, plex: dict[int, dict[int, str]], whole: bool
) -> tuple[dict[tuple[int, int], dict[str, str | None]], dict[str, Any]]:
    """What Sonarr, the disk and the history say about every episode of Plex. Worked out anew every time: all of them change."""
    series, every, history = await asyncio.gather(
        services.sonarr.series_by_id(series_id), services.sonarr.episodes(series_id), services.sonarr.series_history(series_id)
    )
    by_plex = (await gate.remembered(services, series))["by_plex"]
    pairs, unpaired = pair(plex, every)
    releases = numbers_in_releases(history)
    left = [text + (f", in the release {releases[e['id']]}" if e["id"] in releases else "") for e, text in unpaired]
    replaced = without_their_import(history)
    # The number of an episode and the names of its files.
    files: dict[tuple[int, int], set[str]] = {}
    paths: dict[tuple[int, int], Path] = {}
    texts: dict[tuple[int, int], str] = {}
    unread: list[str] = []
    problem = None
    try:
        await asyncio.to_thread(services.media.folder, Path(series["path"]).parent)
        shelf = await asyncio.to_thread(Shelf, Path(series["path"]), series["title"])
        for path, n in shelf.known.items():
            for episode in range(n.first, n.last + 1):
                files.setdefault((n.season, episode), set()).add(path.name)
                paths.setdefault((n.season, episode), path)
                # A file with several episodes is one file in every row.
                texts[n.season, episode] = f"S{n.season}E{n.first}" + (f"-{n.last}" if n.last > n.first else "")
        unread = shelf.unread()
    except ServiceError as error:
        problem = f"The files on the disk are not known: the server {error.reason}. {error.next_step}"
    beside: dict[tuple[int, int], dict[str, str | None]] = {}
    used: dict[tuple[int, int], tuple[int, int]] = {}
    foreign = []
    for season, episodes in plex.items():
        for number in episodes:
            own = pairs.get((season, number))
            place = (season, number) if by_plex else (own["seasonNumber"], own["episodeNumber"]) if own else None
            if place in files:
                used[season, number] = place
                if own and (own["id"] not in releases or own["id"] in replaced) and not by_plex:
                    foreign.append(own)
            beside[season, number] = {
                "sonarr": name_of(own) if own else None,
                "file": texts.get(place),
                "release": releases.get(own["id"]) if own else None,
            }
    long = await file_minutes(services, series_id, sorted({paths[place] for place in used.values()}))
    for row, place in used.items():
        beside[row]["file_minutes"] = long.get(paths[place])
    names = set().union(*(files[place] for place in used.values()))
    return beside, {
        "title": series["title"],
        "year": series.get("year"),
        "episodes_by_plex": by_plex,
        "without_a_pair": left if whole else None,
        "files_without_a_pair": some([*sorted(set().union(*files.values()) - names, key=natural), *unread], 100) if whole else None,
        # Put there by a person or by copy_episodes, so the number may mean another episode than in Sonarr.
        "files_sonarr_did_not_import": by_season(foreign),
        "problem": problem,
        "without_length": some(sorted((p.name for p in {paths[place] for place in used.values()} - long.keys()), key=natural)) or None,
    }


async def file_minutes(services: Services, series_id: int, paths: list[Path]) -> dict[Path, int]:
    """The length of the files. Sonarr knows it for its own ones, the others are opened, each of them once."""
    found: dict[Path, int] = {}
    stated = {f.get("path"): f for f in await services.sonarr.episode_files(series_id)}
    unknown: dict[str, tuple[Path, tuple]] = {}
    for path in paths:
        try:
            state = await asyncio.to_thread(path.stat)
        except OSError:
            continue
        key = (str(path), state.st_size, state.st_mtime_ns)
        file = stated.get(str(path)) or {}
        seconds = services.lengths.get(key)
        # After a replacement Sonarr may still remember the old file under this name.
        if seconds is None and file.get("size") == state.st_size:
            seconds = clock_seconds((file.get("mediaInfo") or {}).get("runTime"))
        if seconds:
            found[path] = round(seconds / 60)
        else:
            unknown[str(path)] = path, key
    for name, seconds in (await frames.lengths(list(unknown))).items():
        path, key = unknown.pop(name)
        services.lengths[key] = seconds
        found[path] = round(seconds / 60)
    if unknown:
        # The table is useful without them too.
        log.warning("The length of %d files could not be read, the first one is %s", len(unknown), next(iter(unknown)))
    return found


def clock_seconds(text: str | None) -> int | None:
    """"23:04" and "1:02:03" of Sonarr."""
    parts = (text or "").split(".")[0].split(":")
    if not all(part.isdigit() for part in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def numbers_in_releases(history: list[dict]) -> dict[int, str]:
    """The number every episode had in the name of the file it was imported from, by the last import."""
    found = {}
    for record in sorted(history, key=lambda r: r["date"]):
        path = (record.get("data") or {}).get("droppedPath")
        if record["eventType"] != facts.IMPORTED or not path:
            continue
        stem = PurePosixPath(path.replace("\\", "/")).stem
        if stated := numbers(stem):
            text = f"S{stated.season}E{stated.first}" + (f"-{stated.last}" if stated.last > stated.first else "")
        elif stated := season_and_episodes(stem):
            text = f"S{stated[0]}E" + "-".join(str(n) for n in stated[1])
        else:
            text = stem[:60]
        found[record["episodeId"]] = text
    return found


def without_their_import(history: list[dict]) -> set[int]:
    """Episodes whose imported file has gone since: a file that is there now came another way."""
    gone: set[int] = set()
    for record in sorted(history, key=lambda r: r["date"]):
        if record["eventType"] == facts.IMPORTED:
            gone.discard(record["episodeId"])
        elif record["eventType"] == "episodeFileDeleted" and (record.get("data") or {}).get("reason") != "Upgrade":
            gone.add(record["episodeId"])
    return gone


def pair(plex: dict[int, dict[int, str]], sonarr: list[dict]) -> tuple[dict[tuple[int, int], dict], list[tuple[dict, str]]]:
    """Episodes with the same title, one on each side; nothing alike is matched here. And what is left in Sonarr."""
    ours: dict[str, list[tuple[int, int]]] = {}
    theirs: dict[str, list[dict]] = {}
    for season, episodes in plex.items():
        for number, title in episodes.items():
            ours.setdefault(simple(title), []).append((season, number))
    for episode in sonarr:
        theirs.setdefault(simple(episode.get("title") or ""), []).append(episode)
    pairs, taken = {}, set()
    for title, places in ours.items():
        same = theirs.get(title, [])
        if title and len(places) == len(same) == 1:
            pairs[places[0]] = same[0]
            taken.add(same[0]["id"])
    return pairs, [(e, f"{name_of(e)} {e.get('title')}") for e in sonarr if e["id"] not in taken]


def name_of(episode: dict) -> str:
    return f"S{episode['seasonNumber']}E{episode['episodeNumber']}"


async def titles(
    services: Services, job: Job, series_id: int | None, season: int | None, torrent_hash: str | None, paths: list[str] | None,
    start: float, end: float, step: float, offset: int, sample: int | None,
) -> dict:  # fmt: skip
    moments = []
    while start + step * len(moments) <= end and len(moments) <= MAX_MOMENTS:
        moments.append(start + step * len(moments))
    if not 1 <= len(moments) <= MAX_MOMENTS:
        raise ServiceError("Server", f"1 to {MAX_MOMENTS} frames of an episode are possible", "Correct start, end and step")
    files, missing = await chosen_files(services, series_id, season, torrent_hash, paths)
    total = len(files)
    if sample and sample < total:
        # The first and the last episodes of a season are the ones that differ.
        first = (total - sample) // 2
        files, offset = files[first : first + sample], 0
    last = len(files)
    size = frames.episodes_on_page(len(moments))
    images, rows, problems = [], [], []
    shown: dict[str, str] = {}
    place = offset
    while place < last and len(images) < MAX_PAGES:
        part = files[place : min(place + size, last)]
        job.update("reading_frames", read=place - offset, total=last - offset)
        try:
            picture, wrong = await frames.page(part, moments)
        except (RuntimeError, TimeoutError) as error:
            reason = str(error) or "it took too long"
            if images:
                # What is ready is not thrown away.
                problems.append(f"From {part[0]['label']} on: {reason}")
                break
            raise ServiceError(
                "Server", f"the frames could not be read: {reason}", "Repeat with paths of single files to find the broken one",
                files=[f["path"] for f in part],
            ) from error
        images.append(picture)
        problems += wrong
        rows.append(
            {
                "picture": len(images),
                # Every line of the picture from the top: whose it is and the moments of its frames from the left.
                "lines": [
                    f"{f['label']}: {' '.join(frames.clock(m) for m in line)}" for f in part for line in frames.lines_of(moments)
                ],
            }
        )
        shown |= {f["label"]: f["path"] for f in part}
        place += len(part)
    if not images:
        raise ServiceError("Server", "there are no files from this offset", "Start from offset=0", total=total)
    return {
        "files_total": total,
        "next_offset": place if place < last else None,
        "pictures": rows,
        "paths": shown,
        "problems": problems,
        **missing,
        "hint": "lines tells what is on every line of a picture from the top, with the moments of its frames from the left; a red "
        "line parts the files, a black frame can also mean that there is no frame at this moment, past the end for example. Read the titles from the pictures. No title for some "
        "files: ask for them in paths with other moments. Never write a title that is not seen",
        IMAGES: images,
    }


async def chosen_files(
    services: Services, series_id: int | None, season: int | None, torrent_hash: str | None, paths: list[str] | None
) -> tuple[list[dict], dict[str, list[str]]]:
    """Paths the server can open, with a short label for the picture, and those that cannot be shown."""
    late: list[str] = []
    unread: list[str] = []
    if sum((series_id is not None, bool(torrent_hash), bool(paths))) != 1:
        raise ServiceError("Server", "one source of files is needed", "Pass series_id with season, or hash, or paths")
    if paths:
        found = [(path, None) for path in paths]
    elif torrent_hash:
        torrent = await services.qbittorrent.find(torrent_hash)
        if torrent is None:
            raise ServiceError("qBittorrent", "has no such torrent", "Take the hash from downloads")
        wanted = [f for f in await services.qbittorrent.all_files(torrent_hash) if f.wanted]
        inside = [f for f in wanted if f.progress == 1]
        late = [f.name for f in wanted if f.progress < 1 and PurePosixPath(f.name).suffix.lower() in VIDEO]
        found = [(str(PurePosixPath(torrent["save_path"]) / f.name), None) for f in inside]
    else:
        if season is None:
            raise ServiceError("Server", "series_id needs season", "Pass season")
        # The disk and not Sonarr, which does not know the episodes that TheTVDB does not have.
        series = await services.sonarr.series_by_id(series_id)
        await asyncio.to_thread(services.media.folder, Path(series["path"]).parent)
        shelf = await asyncio.to_thread(Shelf, Path(series["path"]), series["title"])
        unread = [str(p) for p in shelf.videos if p not in shelf.known]
        found, times = [], Counter()
        for path, own in shelf.known.items():
            if own.season == season:
                label = f"S{season}E{own.first}" + (f"-{own.last}" if own.last > own.first else "")
                times[label] += 1
                found.append((str(path), label if times[label] == 1 else f"{label} ({times[label]})"))
    videos = [(path, label) for path, label in found if PurePosixPath(path).suffix.lower() in VIDEO]
    if not videos:
        if unread:
            raise ServiceError(
                "Server", f"no name in the library states an episode of season {season}",
                "The numbers of these files cannot be read from their names. Pass those that are needed in paths", files=unread[:200],
            )  # fmt: skip
        reason = "no video is downloaded completely yet" if late else "there are no video files"
        raise ServiceError("Server", reason, "Look at downloads with hash" if late else "Check the season, the hash or the paths")
    videos.sort(key=lambda item: natural(item[1] or item[0]))
    # A disk may be asleep, and the others must not wait for it.
    good, unseen = await asyncio.to_thread(seen, services, videos, strict=bool(paths))
    # The names of releases are long and alike, so a file without an episode is shown by its place in the list.
    files = [{"path": path, "label": label or f"#{place}"} for place, (path, label) in enumerate(good, 1)]
    return files, {"not_seen": unseen, "not_downloaded_yet": late, "without_a_number_in_the_name": unread[:50]}


def seen(services: Services, videos: list[tuple[str, str | None]], strict: bool) -> tuple[list, list[str]]:
    """One file that cannot be opened must not close a whole season."""
    good, unseen = [], []
    for path, label in videos:
        try:
            services.media.check(path)
            good.append((path, label))
        except ServiceError:
            if strict or len(videos) == len(unseen) + 1:
                raise
            unseen.append(path)
    return good, unseen
