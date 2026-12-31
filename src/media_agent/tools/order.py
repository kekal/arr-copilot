"""plex_order, episode_titles."""

import asyncio
from pathlib import PurePosixPath
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import Field

from .. import frames, instructions
from ..errors import ServiceError
from ..jobs import Job
from ..rows import natural
from ..services import IMAGES, Services
from ..titles import simple
from ..torrent import VIDEO
from .search import READ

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
            int | None, Field(description="Id from series_overview: the episodes of Sonarr are put beside those of Plex")
        ] = None,
    ) -> CallToolResult:
        return await services.run(ctx, "plex_order", lambda job: order(services, job, url, seasons or [], series_id))

    @tool("episode_titles", READ)
    async def episode_titles(
        ctx: Context,
        series_id: Annotated[int | None, Field(description="Files of this series in the library, together with season")] = None,
        season: Annotated[int | None, Field(ge=0, description="The season in Sonarr")] = None,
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
    problems = []
    for season in chosen:
        job.update("reading_order", read=len(found), total=len(chosen))
        try:
            found[season] = await services.plex.episodes(slug, season)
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
    pairs: dict[tuple[int, int], str] = {}
    if series_id is not None:
        series = await services.sonarr.series_by_id(series_id)
        every = await services.sonarr.episodes(series_id)
        pairs, left = pair(found, every)
        result["sonarr"] = {
            "title": series["title"],
            "year": series.get("year"),
            "without_a_pair": left if set(found) == set(known) else None,
        }
    result["seasons"] = [
        {
            "season": season,
            "episodes": [
                {"episode": number, "title": title or None, "sonarr": pairs.get((season, number))}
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
        + ". Match the rest yourself; what is not certain, ask the person"
        if series_id is not None
        else "Pass series_id to see the episodes of Sonarr beside them"
    )
    return result


def pair(plex: dict[int, dict[int, str]], sonarr: list[dict]) -> tuple[dict[tuple[int, int], str], list[str]]:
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
            pairs[places[0]] = name_of(same[0])
            taken.add(same[0]["id"])
    return pairs, [f"{name_of(e)} {e.get('title')}" for e in sonarr if e["id"] not in taken]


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
    files, unseen, late = await chosen_files(services, series_id, season, torrent_hash, paths)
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
        "not_seen": unseen,
        "not_downloaded_yet": late,
        "hint": "lines tells what is on every line of a picture from the top, with the moments of its frames from the left; a red "
        "line parts the files, a black frame can also mean that there is no frame at this moment, past the end for example. Read the titles from the pictures. No title for some "
        "files: ask for them in paths with other moments. Never write a title that is not seen",
        IMAGES: images,
    }


async def chosen_files(
    services: Services, series_id: int | None, season: int | None, torrent_hash: str | None, paths: list[str] | None
) -> tuple[list[dict], list[str], list[str]]:
    """Paths the server can open, with a short label for the picture, those it does not see and those that are not complete."""
    late: list[str] = []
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
        episodes = await services.sonarr.episodes(series_id, season)
        found = []
        for file in await services.sonarr.episode_files(series_id):
            own = [e["episodeNumber"] for e in episodes if e.get("episodeFileId") == file["id"]]
            if own:
                found.append((file["path"], f"S{season}E" + "-".join(str(n) for n in sorted({min(own), max(own)}))))
    videos = [(path, label) for path, label in found if PurePosixPath(path).suffix.lower() in VIDEO]
    if not videos:
        reason = "no video is downloaded completely yet" if late else "there are no video files"
        raise ServiceError("Server", reason, "Look at downloads with hash" if late else "Check the season, the hash or the paths")
    videos.sort(key=lambda item: natural(item[1] or item[0]))
    # A disk may be asleep, and the others must not wait for it.
    good, unseen = await asyncio.to_thread(seen, services, videos, strict=bool(paths))
    # The names of releases are long and alike, so a file without an episode is shown by its place in the list.
    return [{"path": path, "label": label or f"#{place}"} for place, (path, label) in enumerate(good, 1)], unseen, late


def seen(services: Services, videos: list[tuple[str, str | None]], strict: bool) -> tuple[list, list[str]]:
    """Sonarr may still remember the old name of a renamed file, and one such file must not close a whole season."""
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
