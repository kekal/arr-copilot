"""place_files: names of episodes by an order that Sonarr does not have. First a plan, then the work, and a way back.

The library is the only copy of many files. So everything is checked before the first change, a name that is taken is never
written over, and a journal on the disk tells where every file was, also after the server was stopped in the middle.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import time
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, NamedTuple

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, Field

from .. import instructions
from ..clients.qbittorrent import File
from ..errors import ServiceError
from ..files import rename
from ..jobs import Job
from ..selection import belongs, kind, tracks_of
from ..services import Services
from ..torrent import AUDIO, SUBTITLES, VIDEO
from .settings import checksum

log = logging.getLogger(__name__)
# "S1E02", "S2019E01"; the rest of the name stays as it is. After it may stand "E02", "-E02", "-02", ".S01E02" and "v2".
NUMBER = re.compile(r"(?i)(?<![a-z\d])s(\d{1,4})e(\d{1,4})(?!\d)")
MORE = re.compile(r"(?i)(?:[ ._]?-?[ ._]?(?:s(\d{1,4}))?e(\d{1,4})|-(\d{1,4}))(?!\d)")
AFTER = re.compile(r"(?i)(?!v\d)[a-z\d]")
# "S01E01+E02", "S01E01 & E02": there is one more episode, and it is not said in a way that is certain.
UNCLEAR = re.compile(r"(?i)[^a-z\d]{1,3}(?:s\d{1,4})?e\d{1,4}(?!\d)")
DATE = re.compile(r"\.\d{1,2}\.\d{4}")
MAX_IN_FILE = 30
SEASON_FOLDER = re.compile(r"^(\D*)(\d+)$")
FORBIDDEN = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
RESERVE = 1024**3
JOINING = 10 * 60
# Commands of Sonarr that put files into the library, move them or start join-audio.sh: Sonarr waits for the end of a script.
IN_LIBRARY = {
    "ManualImport", "ProcessMonitoredDownloads", "DownloadedEpisodesScan", "RenameFiles", "RenameSeries", "MoveSeries", "BulkMoveSeries",
}  # fmt: skip
# Once a minute Sonarr looks at finished downloads, mostly for a moment.
PATIENCE = 20
ONE_WORK = "files"


class Place(BaseModel):
    path: str = Field(description="Path of the video now, in the library or in the downloads, unchanged")
    season: int = Field(ge=0, description="The season it gets, 0 for specials")
    episode: int = Field(ge=0, description="The number it gets")
    last_episode: int | None = Field(
        None, description="For a file with several episodes: the last one. The same as episode: there is only one, whatever the name says"
    )
    hash: str | None = Field(None, description="For a file of the downloads: the hash of its torrent from downloads")
    tracks: list[str] | None = Field(
        None,
        description="Only for a file of the downloads: paths of the separate sound and subtitles to copy. Leave out: all that "
        "belong to the video. Empty list: none. Name them when two studios have files with one name",
    )


class Numbers(NamedTuple):
    season: int
    first: int
    last: int
    start: int
    end: int

    def meets(self, season: int, first: int, last: int) -> bool:
        return self.season == season and self.first <= last and first <= self.last


def numbers(stem: str) -> Numbers | None:
    """What the name states, or None when it cannot be read for certain."""
    if not (match := NUMBER.search(stem)):
        return None
    season, first, end = int(match[1]), int(match[2]), match.end()
    last = first
    while more := MORE.match(stem, end):
        number = int(more[2] or more[3])
        if more[1] and int(more[1]) != season:
            return None
        # "S01E05-720p" and "S01E05-2" are not several episodes.
        if not last < number < first + MAX_IN_FILE or (
            more[3] and (AFTER.match(stem, more.end()) or DATE.match(stem, more.end()))
        ):
            break
        last, end = number, more.end()
    return None if AFTER.match(stem, end) or UNCLEAR.match(stem, end) else Numbers(season, first, last, match.start(), end)


def register(mcp: MCPServer, services: Services) -> None:
    @mcp.tool(
        "place_files",
        description=instructions.TOOLS["place_files"],
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False),
        structured_output=False,
    )
    async def place_files(
        ctx: Context,
        series_id: Annotated[
            int | None, Field(description="Id of the series from series_overview, its folder is the place. Not needed for undo")
        ] = None,
        items: Annotated[list[Place] | None, Field(description="What goes where. Not needed for undo")] = None,
        apply: Annotated[bool, Field(description="false: only show the plan")] = False,
        revision: Annotated[str | None, Field(description="From the answer with apply=false")] = None,
        undo: Annotated[str | None, Field(description="work_id of an earlier work: put everything back")] = None,
    ) -> CallToolResult:
        # One work at a time: two could take the same name.
        if undo:
            return await services.run(ctx, "place_files", lambda job: take_back(services, job, undo), ONE_WORK, undo)
        asked = [i.model_dump() for i in items or []]
        return await services.run(
            ctx,
            "place_files",
            lambda job: place(services, job, series_id, items or [], apply, revision),
            ONE_WORK,
            (series_id, asked, apply, revision),
        )


async def alone(services: Services, home: Path) -> None:
    """Refuses while anybody else works with files of the library: this server, Sonarr or the script that joins the sound."""
    if other := services.jobs.running("import_files", "join_audio"):
        raise ServiceError(
            "Server", f"{other.kind} is working in the library now, nothing was done", "Repeat after its end, see job_status", job_id=other.id
        )
    for attempt in range(PATIENCE):
        now = sorted({c["name"] for c in await services.sonarr.commands() if c["status"] == "started" and c["name"] in IN_LIBRARY})
        if not now:
            break
        if attempt < PATIENCE - 1:
            await asyncio.sleep(1)
    if now:
        raise ServiceError(
            "Sonarr", f"is working with files of the library now ({', '.join(now)}), nothing was done", "Repeat when it has ended, in some minutes"
        )
    await asyncio.to_thread(busy, home)


async def place(
    services: Services, job: Job, series_id: int | None, items: list[Place], apply: bool, revision: str | None
) -> dict:
    if series_id is None or not items:
        raise ServiceError("Server", "series_id and items are needed", "Pass both, or undo with a work_id")
    journals = folder(services)
    if cut := await look(services):
        raise ServiceError(
            "Server",
            f"an earlier work was cut short, some files of {cut[0]['series']} may have hidden names now",
            f"Tell the person, then put them back with undo={cut[0]['work_id']}",
            works=cut,
        )
    series = await services.sonarr.series_by_id(series_id)
    await alone(services, Path(series["path"]))
    torrents: dict[str, tuple[str, list[File]]] = {}
    for item in items:
        if item.hash and item.hash not in torrents:
            torrent = await services.qbittorrent.find(item.hash)
            if torrent is None:
                raise ServiceError("qBittorrent", f"has no torrent {item.hash}", "Take the hash from downloads")
            torrents[item.hash] = (torrent["save_path"], await services.qbittorrent.all_files(item.hash))
    # Anybody can name a file of the downloads, but only its torrent knows whether it is complete.
    all_torrents = await services.qbittorrent.torrents() if any(not i.hash and not in_home(i.path, series) for i in items) else []
    for item in items:
        if not item.hash and not in_home(item.path, series):
            if owner := next((t for t in all_torrents if holds(t, item.path)), None):
                raise ServiceError(
                    "Server", f"needs the hash of the torrent for {PurePosixPath(item.path).name}", "Pass it in the item", hash=owner["hash"]
                )
    moves, notes = await asyncio.to_thread(plan, services, Path(series["path"]), series["title"], items, torrents)
    actual = checksum([[m["from"], m["to"], m["size"], m["time"], m["copy"]] for m in moves])
    shown = [{"from": m["from"], "to": m["to"], "how": "copy" if m["copy"] else "rename"} for m in moves]
    if not moves:
        return {"status": "no_changes", "hint": "The files are already in these places"}
    if not apply:
        return {
            "status": "preview",
            "plan": shown,
            "notes": notes,
            "revision": actual,
            "hint": "Nothing was changed. Show the person the plan as a table, what becomes what, and notes if there are any. After "
            "the agreement repeat the same items with apply=true and this revision",
        }
    if revision != actual:
        raise ServiceError(
            "Server",
            "the files or items have changed, nothing was done" if revision else "revision from the answer with apply=false is needed",
            "Show the person the new plan and repeat with the new revision",
            revision=actual,
            plan=shown,
        )
    work = secrets.token_hex(4)
    # Known from the first moment: the answer of a long work may never come.
    job.details["work_id"] = work
    for number, move in enumerate(moves):
        move["over"] = str(Path(move["to"]).parent / f".media-agent-{work}-{number}")
    record = {
        "work_id": work, "series": series["title"], "state": "started", "time": time.time_ns(), "moves": moves,
        "home": series["path"],
        "made": await asyncio.to_thread(new_folders, moves),
    }  # fmt: skip
    journal = journals / f"{work}.json"
    try:
        await asyncio.to_thread(write, journal, record)
    except OSError as error:
        journal.unlink(missing_ok=True)
        raise ServiceError(
            "Server", f"could not write the journal: {error.strerror or error}, nothing was done", "The person looks at the volume state"
        ) from error
    job.update("placing", read=0, total=len(moves))
    try:
        # Copies take minutes, so they go first; after them nobody else must be at work, and the renames take a moment.
        copies = [m for m in moves if m["copy"]]
        for number, move in enumerate(copies, 1):
            await asyncio.to_thread(first_step, move)
            # The copy has a time of its own, and only by it the journal knows the copy again.
            await asyncio.to_thread(write, journal, record)
            job.update(read=number)
        if copies:
            await alone(services, Path(series["path"]))
        for move in moves:
            if not move["copy"]:
                await asyncio.to_thread(first_step, move)
        for move in moves:
            await asyncio.to_thread(rename, move["over"], move["to"])
        await asyncio.to_thread(settle, moves)
    except (OSError, ServiceError) as error:
        log.warning("Placing %s stopped: %s", work, error)
        reason = error.reason if isinstance(error, ServiceError) else error.strerror or str(error) or type(error).__name__
        cause = f"could not place the files: {reason}. "
        try:
            left = await asyncio.to_thread(restore, record, journal)
        except (ServiceError, OSError) as failure:
            left = {"failure": str(failure)}
        await look(services, strict=False)
        if left:
            raise ServiceError(
                "Server",
                f"{cause}Not every file is in its old place",
                f"Tell the person what is where. While files have hidden names, try undo={work} when the cause is gone",
                work_id=work,
                **left,
            ) from error
        raise ServiceError("Server", f"{cause}Everything is back in its old place", "Tell the person") from error
    record["state"] = "done"
    try:
        await asyncio.to_thread(write, journal, record)
    except OSError as error:
        # The work itself is done. The next call looks at the files and sees that.
        notes.append(f"The journal could not be finished: {error.strerror}. The undo works all the same")
    return {
        "status": "done",
        "work_id": work,
        "done": shown,
        "notes": notes,
        "hint": f"To put everything back: place_files with undo={work}",
    }


# The plan


def plan(
    services: Services, home: Path, title: str, items: list[Place], torrents: dict[str, tuple[str, list[File]]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Every file to rename or to copy. Refuses all of it when a single thing is not clear."""
    if len({Path(i.path).resolve() for i in items}) < len(items):
        raise ServiceError("Server", "a file is named twice", "Name every file once")
    services.media.folder(home.parent)
    library = videos_in(home)
    known = {path: found for path in library if (found := numbers(path.stem))}
    zeros = widths(known)
    moves: list[dict[str, Any]] = []
    notes: list[str] = []
    wanted: list[tuple[Path, int, int, int]] = []
    if unread := [p.name for p in library if p not in known]:
        notes.append("Numbers that could not be read, look whether one of these is in the way: " + some(unread))
    for item in items:
        services.media.check(item.path)
        video = Path(item.path)
        if not kind(video.name, VIDEO):
            raise ServiceError("Server", f"is not a video: {video.name}", "Name the videos, their tracks go along")
        inside = video in library
        if not inside and video.resolve().is_relative_to(home.resolve()):
            raise ServiceError("Server", f"is in a hidden or a service folder: {video}", "Take the paths from series_overview or episode_titles")
        if inside and (item.hash or item.tracks is not None):
            raise ServiceError(
                "Server", f"is a file of the library: {video.name}", "Leave out hash and tracks, everything beside the video goes along"
            )
        last = item.last_episode if item.last_episode is not None else item.episode
        if last < item.episode:
            raise ServiceError("Server", f"last_episode is before episode: {video.name}", "Correct the numbers")
        own = numbers(video.stem)
        if own and own.last > own.first and item.last_episode is None:
            raise ServiceError("Server", f"the name says that there are several episodes inside: {video.name}", "Pass last_episode, the same number when there is only one")
        if inside and not own and NUMBER.search(video.stem):
            raise ServiceError(
                "Server", f"cannot read the number in this name for certain: {video.name}", "Ask the person to give it a simple name first"
            )
        wanted.append((video, item.season, item.episode, last))
        text = f"S{item.season:0{zeros[0]}d}E{item.episode:0{zeros[1]}d}" + (f"-E{last:0{zeros[1]}d}" if last > item.episode else "")
        if inside and own:
            stem = video.stem[: own.start] + text + video.stem[own.end :]
        else:
            model = next(iter(known), None)
            stem = (model.stem[: known[model].start] if model else FORBIDDEN.sub("", title).strip(" .") + " ") + text
            if inside:
                notes.append(f"{video.name}: no number was found in this name, so the whole name is new")
        if inside and own and own.season == item.season:
            target = video.parent
        else:
            target = home / season_folder(known, library, home, item.season)
        if inside:
            along = companions(video)
            if strays := own and stray(video, own):
                notes.append(f"{video.name}: these files have its number but not its name, they stay: " + some(strays))
        elif item.hash:
            along, off = torrent_tracks(video, item, *torrents[item.hash])
            if off:
                notes.append(f"{video.name}: these tracks are switched off in qBittorrent and are not copied: {some(off)}")
        else:
            along = [p for p in companions(video) if kind(p.name, AUDIO | SUBTITLES)]
            notes.append(f"{video.name}: no torrent is named, so nobody has checked that the file is complete")
        if item.tracks is not None:
            if strange := sorted(set(item.tracks) - {str(p) for p in along}):
                raise ServiceError(
                    "Server", f"these are not tracks of {video.name}", "Take them from possible", tracks=strange,
                    possible=[str(p) for p in along],
                )  # fmt: skip
            along = [p for p in along if str(p) in item.tracks]
        for path in [video, *along]:
            state = path.stat()
            # What lies in a folder of its own, "Subs", stays in such a folder.
            folder_of = target / path.parent.relative_to(video.parent) if inside else target
            try:
                f"{path}{target}".encode()
            except UnicodeEncodeError:
                raise ServiceError(
                    "Server", f"a name is not written in UTF-8: {str(path).encode(errors='replace').decode()}", "The person renames it by hand"
                ) from None
            moves.append(
                {
                    "from": str(path), "to": str(folder_of / (stem + path.name[len(video.stem) :])), "copy": not inside,
                    "size": state.st_size, "time": state.st_mtime_ns, "mode": library[0].stat().st_mode & 0o777 if library else None,
                    "id": state.st_ino,
                }
            )  # fmt: skip
    moves = [m for m in moves if m["from"] != m["to"]]
    sources = [m["from"] for m in moves]
    if doubled := sorted({s for s in sources if sources.count(s) > 1}):
        raise ServiceError("Server", "a file would go to two places", "Ask the person", files=doubled)
    notes += check_numbers(known, wanted)
    check_names(services, moves, home)
    return moves, notes


def videos_in(home: Path) -> list[Path]:
    """The videos of the series, without hidden folders and the service folders of a NAS: "@eaDir", "#recycle"."""
    found = []
    for place, folders, names in os.walk(home):
        folders[:] = [f for f in folders if f[0] not in ".@#"]
        found += [Path(place) / n for n in names if kind(n, VIDEO) and not n.startswith(".")]
    return sorted(found)


def widths(known: dict[Path, Numbers]) -> tuple[int, int]:
    """How many digits the library mostly writes: "S1E1" or "S01E01". Without a number below ten nothing tells, then two."""
    texts = [m for path in known if (m := NUMBER.search(path.stem))]
    usual = [Counter(len(m[group]) for m in texts if int(m[group]) < 10).most_common(1) for group in (1, 2)]
    return usual[0][0][0] if usual[0] else 2, usual[1][0][0] if usual[1] else 2


def season_folder(known: dict[Path, Numbers], library: list[Path], home: Path, season: int) -> str:
    """Where the library keeps this season; for a new season a folder named like the others."""
    inside: dict[str, Counter] = {}
    for path, found in known.items():
        if path.parent.parent == home:
            inside.setdefault(path.parent.name, Counter())[found.season] += 1
    named = {name: match for name in sorted(inside) if (match := SEASON_FOLDER.match(name))}
    # One stray file does not make a folder the place of its season.
    if name := next((n for n, match in named.items() if int(match[2]) == season and not n.casefold().startswith("special")), None):
        return name
    if season == 0 and (home / "Specials").is_dir():
        return "Specials"
    if name := next((n for n, seasons in inside.items() if seasons.most_common(1)[0][0] == season), None):
        return name
    for name, match in named.items():
        if inside[name].most_common(1)[0][0] == int(match[2]):
            return f"{match[1]}{season:0{len(match[2]) if match[2].startswith('0') else 1}d}"
    # A series that keeps everything in one folder stays so.
    return "" if library and all(path.parent == home for path in library) else f"Season {season}"


def some(names: list[str]) -> str:
    return "; ".join(names[:20]) + (f" and {len(names) - 20} more" if len(names) > 20 else "")


def beside(video: Path) -> tuple[list[Path], list[Path]]:
    """The videos of the folder, and the other files in it and in inner folders without videos, such as "Subs"."""
    videos, others = [], []
    for place, folders, names in os.walk(video.parent):
        files = [Path(place) / n for n in names if not n.startswith(".")]
        found = [p for p in files if kind(p.name, VIDEO)]
        if Path(place) == video.parent:
            videos = found
        elif found:
            folders[:] = []
            continue
        folders[:] = [f for f in folders if f[0] not in ".@#"]
        others += [p for p in files if not kind(p.name, VIDEO)]
    return videos, sorted(others)


def stray(video: Path, own: Numbers) -> list[str]:
    """Files with the number of this video that go with no video at all."""
    videos, others = beside(video)
    stems = [p.stem.lower() for p in videos]
    alone = [p for p in others if not any(belongs(p.name.lower(), s) for s in stems)]
    return [p.name for p in alone if (found := numbers(p.name)) and found.meets(own.season, own.first, own.last)]


def companions(video: Path) -> list[Path]:
    """Files with the name of the video: sound, subtitles, pictures. "S01E01.5.ass" belongs to "S01E01.5.mkv", not to "S01E01.mkv"."""
    videos, others = beside(video)
    stems = sorted((p.stem.lower() for p in videos), key=len, reverse=True)
    own = [p for p in others if next((s for s in stems if belongs(p.name.lower(), s)), None) == video.stem.lower()]
    if own and sum(s == video.stem.lower() for s in stems) > 1:
        raise ServiceError(
            "Server", f"two videos have the name {video.stem}, and it is not clear whose the files beside them are", "Ask the person",
            files=[p.name for p in own],
        )  # fmt: skip
    return own


def busy(home: Path) -> None:
    """The script join-audio.sh works in the library by itself after an import, and it writes over the video in the end."""
    for path in home.rglob(".join-audio.*"):
        # A file left from a stopped script does not grow any more.
        if time.time() - path.stat().st_mtime < JOINING:
            raise ServiceError(
                "Server", "the sound is being joined in this series now, nothing was done", "Repeat when it has ended, in some minutes"
            )


def torrent_tracks(video: Path, item: Place, save_path: str, files: list[File]) -> tuple[list[Path], list[str]]:
    """The separate tracks of the video in its own torrent, wherever they lie there, and those the person has switched off.

    Everything that is copied has to be complete.
    """
    names = [f.name for f in files]
    place = next((i for i, name in enumerate(names) if PurePosixPath(save_path) / name == PurePosixPath(video)), None)
    if place is None:
        raise ServiceError("qBittorrent", f"has no file {video.name} in this torrent", "Take path and hash from one and the same download")
    candidates = {track: videos for track, videos in tracks_of(names).items() if place in videos}
    if item.tracks is None and (shared := [names[t] for t, videos in candidates.items() if len(videos) > 1]):
        raise ServiceError(
            "Server", f"it is not clear whether these tracks belong to {video.name} or to another video of the torrent",
            "Find it out or ask the person, then name them in tracks", possible=[str(Path(save_path) / n) for n in shared],
        )  # fmt: skip
    own = [place, *(i for i in candidates if files[i].wanted)]
    off = [names[i] for i in candidates if not files[i].wanted]
    chosen = own if item.tracks is None else [i for i in own if i == place or str(Path(save_path) / names[i]) in item.tracks]
    if late := [names[i] for i in chosen if files[i].progress < 1 or not files[i].wanted]:
        raise ServiceError(
            "qBittorrent", "has not downloaded these files completely",
            "Look at the progress in downloads with hash. Without the sound that is not ready: name the tracks to copy in tracks",
            files=late,
        )  # fmt: skip
    return sorted(Path(save_path) / names[i] for i in own[1:] if files[i].progress == 1), off


def check_numbers(known: dict[Path, Numbers], wanted: list[tuple[Path, int, int, int]]) -> list[str]:
    """One number, one file: names differ by titles and by quality, so the numbers in them are compared. Returns notes."""
    named = {video for video, *_ in wanted}
    busy, notes = [], []
    for place, (video, season, first, last) in enumerate(wanted):
        for other, found in known.items():
            if other not in named and found.meets(season, first, last):
                busy.append(f"{video.name}: the number is taken by {other}")
        for other, *theirs in wanted[:place]:
            if not Numbers(*theirs, 0, 0).meets(season, first, last):
                continue
            pair = known.get(video), known.get(other)
            if all(pair) and pair[0][:3] == pair[1][:3] and theirs == [season, first, last]:
                notes.append(f"{video.name} and {other.name} were two files of one episode and stay so")
            else:
                busy.append(f"{video.name}: gets the same number as {other.name}")
    if busy:
        raise ServiceError(
            "Server",
            "some numbers are not free, nothing was done",
            "A file that is in the way has to be in items too, with a number of its own, or the person decides what to do with it",
            conflicts=busy,
        )
    return notes


def in_home(path: str, series: dict) -> bool:
    return PurePosixPath(path).is_relative_to(series["path"])


def holds(torrent: dict, path: str) -> bool:
    return PurePosixPath(path).is_relative_to(PurePosixPath(torrent.get("save_path") or "/") / torrent["name"])


def check_names(services: Services, moves: list[dict[str, Any]], home: Path) -> None:
    folded = [m["to"].casefold() for m in moves]
    # Some file systems do not tell "a" from "A".
    twice = sorted({m["to"] for m in moves if folded.count(m["to"].casefold()) > 1})
    leaving = [Path(m["from"]) for m in moves if not m["copy"]]
    taken = sorted(
        m["to"] for m in moves if (new := Path(m["to"])).exists() and not any(new.samefile(old) for old in leaving)
    )
    if twice or taken:
        raise ServiceError(
            "Server",
            "some names are not free, nothing was done",
            "Two files must not get one name. For two studios choose one through tracks, or the person decides",
            named_twice=twice,
            already_there=taken,
        )
    places = {existing(Path(m["to"]).parent) for m in moves} | {p.parent for p in leaving}
    if closed := sorted(str(p) for p in places if not os.access(p, os.W_OK | os.X_OK)):
        raise ServiceError(
            "Server", "is not allowed to write to the library", "The person gives the server the right to write, see README.md",
            folders=closed[:5],
        )  # fmt: skip
    needed = sum(m["size"] for m in moves if m["copy"])
    if needed and shutil.disk_usage(existing(home)).free < needed + RESERVE:
        raise ServiceError("Server", "there is not enough space for the copies", "Tell the person")


def existing(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


# The work and the way back


def new_folders(moves: list[dict[str, Any]]) -> list[str]:
    """Folders that do not exist yet, the outer ones first."""
    found: dict[str, None] = {}
    for move in moves:
        missing = []
        path = Path(move["to"]).parent
        while not path.exists():
            missing.append(str(path))
            path = path.parent
        found |= dict.fromkeys(reversed(missing))
    return list(found)


def first_step(move: dict[str, Any]) -> None:
    """Under a hidden name in the new folder: so two files can change their numbers with each other."""
    old, over = Path(move["from"]), Path(move["over"])
    if not same(old, move):
        raise OSError(0, f"{old.name} has changed since the plan")
    make_folder(over.parent)
    if not move["copy"]:
        rename(old, over)
        return
    with old.open("rb") as source, over.open("xb") as target:
        shutil.copyfileobj(source, target, 4 * 1024 * 1024)
        target.flush()
        os.fsync(target.fileno())
    # The copy belongs to the user of the server; Sonarr can change it only as far as these rights allow.
    allow(over, move["mode"])
    state = over.stat()
    if state.st_size != move["size"]:
        raise OSError(0, f"the copy of {old.name} is not complete")
    move["copy_time"], move["copy_id"] = state.st_mtime_ns, state.st_ino


def make_folder(path: Path) -> None:
    if not path.exists():
        make_folder(path.parent)
        path.mkdir()
        allow(path, path.parent.stat().st_mode & 0o777)


def allow(path: Path, mode: int | None) -> None:
    """The same rights as those of the neighbours, or as they come when there are none."""
    try:
        if mode is not None:
            path.chmod(mode)
    except OSError as error:
        log.warning("The rights of %s could not be set: %s", path.name, error.strerror)


def same(path: Path, move: dict[str, Any]) -> bool:
    """Whether this is the very file of the plan: a new name changes neither its number on the disk nor the size and time."""
    try:
        state = path.stat()
    except FileNotFoundError:
        return False
    return (state.st_ino, state.st_size, state.st_mtime_ns) == (move["id"], move["size"], move["time"])


def same_copy(path: Path, move: dict[str, Any]) -> bool:
    try:
        state = path.stat()
    except FileNotFoundError:
        return False
    return (state.st_ino, state.st_size, state.st_mtime_ns) == (move.get("copy_id"), move["size"], move.get("copy_time"))


def settle(moves: list[dict[str, Any]]) -> None:
    """The new names have to be on the disk before the journal says that they are."""
    for path in {str(Path(m[key]).parent) for m in moves for key in (("to",) if m["copy"] else ("from", "to"))}:
        try:
            place = os.open(path, os.O_RDONLY)
        except OSError:
            continue
        try:
            os.fsync(place)
        except OSError:
            pass  # Some file systems cannot do this for folders.
        finally:
            os.close(place)


class Found(NamedTuple):
    """Where the files of a work are now, by their numbers in the journal."""

    places: dict[int, Path]
    copies: dict[int, Path]
    kept: list[str]
    changed: list[str]


def find(record: dict) -> Found:
    found = Found({}, {}, [], [])
    moves = record["moves"]
    # Such a file is in its old place, so it is not a copy of ours, although it may have its name.
    at_home = {m["from"] for m in moves if not m["copy"] and same(Path(m["from"]), m)}
    for number, move in enumerate(moves):
        old, over, new = Path(move["from"]), Path(move["over"]), Path(move["to"])
        if os.path.lexists(over):
            # Nobody else has seen it under this name.
            (found.copies if move["copy"] else found.places)[number] = over
        elif move["copy"]:
            if "copy_time" not in move or str(new) in at_home:
                continue  # It was never made or never named.
            if same_copy(new, move) and same(old, move):
                found.copies[number] = new
            elif new.exists():
                found.kept.append(str(new))
            elif record["state"] == "done":
                # In a work that was cut short we may have deleted it ourselves.
                found.changed.append(f"{new}: the copy is not there any more")
        elif str(old) in at_home:
            continue
        elif same(new, move):
            found.places[number] = new
        else:
            found.changed.append(f"{new if new.exists() and not old.exists() else old}: it is not there or is not the same file any more")
    return found


def restore(record: dict, journal: Path) -> dict[str, list[str]]:
    """The way back. Returns only what is not as it was; the journal stays while a file is hidden."""
    left = undo_whole(record, journal) if record["state"] == "done" else bring_back(record, journal)
    for path in reversed(record["made"]):
        try:
            os.rmdir(path)
        except OSError:
            pass  # Something else lives there now, or it was never made.
    settle([m for m in record["moves"] if not m["copy"]])
    if not left.get("hidden"):
        journal.unlink(missing_ok=True)
    return {key: value for key, value in left.items() if value}


def undo_whole(record: dict, journal: Path) -> dict[str, list[str]]:
    """A finished work goes back as a whole or not at all: that is checked before the first change."""
    moves = record["moves"]
    places, copies, kept, changed = find(record)
    leaving = {*places.values(), *copies.values()}
    taken = [m["from"] for n, m in enumerate(moves) if n in places and os.path.lexists(m["from"]) and Path(m["from"]) not in leaving]
    old_names, new_names = {m["from"] for m in moves}, {m["to"] for m in moves}
    later = []
    for work in works(journal.parent):
        if work["time"] > record["time"]:
            others = read(journal.parent / f"{work['work_id']}.json")["moves"]
            if new_names & {m["from"] for m in others} or old_names & {m["to"] for m in others}:
                later.append(work["work_id"])
    # A copy that somebody has deleted holds nothing up, one that a later work has moved does.
    lost = [text for text in changed if later or not text.endswith("the copy is not there any more")]
    if lost or taken:
        if later:
            step = "Undo the later works first, the newest one before the others"
        elif taken:
            step = "Tell the person which files have taken the old names, they decide what to do with them"
        else:
            step = (
                "This work cannot be undone as a whole any more. Tell the person what has changed; if they want, give the other files "
                "their old numbers with a new plan, names tells which they were"
            )
        raise ServiceError(
            "Server",
            "not everything can be put back, nothing was changed by this undo",
            step,
            changed=lost,
            names_taken=taken,
            later_works=later,
            names=None if later else [{"now": m["to"], "was": m["from"]} for m in moves if not m["copy"]],
        )
    write(journal, record | {"state": "undoing"})
    done: list[tuple[Path, Path]] = []

    def move_to(place: Path, target: Path) -> None:
        if place != target:
            rename(place, target)
            done.append((target, place))

    try:
        for number, place in {**places, **copies}.items():
            move_to(place, Path(moves[number]["over"]))
        for number in places:
            old = Path(moves[number]["from"])
            make_folder(old.parent)
            move_to(Path(moves[number]["over"]), old)
    except OSError:
        # Back to where this undo has found them: the work stays finished.
        for place, earlier in reversed(done):
            rename(place, earlier)
        write(journal, record)
        raise
    # Only now, when every old name is back, our own copies go.
    for number in copies:
        Path(moves[number]["over"]).unlink()
    return {"changed": changed, "kept_copies": kept}


def bring_back(record: dict, journal: Path) -> dict[str, list[str]]:
    """After a stop in the middle files are hidden. Each one comes back by itself, and one that cannot does not hold the others."""
    moves = record["moves"]
    places, copies, kept, changed = find(record)
    hidden = []
    # Our own copies go first: a full disk may be the reason of all this, and their sources are in the downloads.
    for number, place in copies.items():
        move = moves[number]
        try:
            if same_copy(place, move) and not same(Path(move["from"]), move):
                # The source is gone, so this may be the only one by now.
                if place != Path(move["to"]):
                    rename(place, move["to"])
                kept.append(move["to"])
            else:
                place.unlink()
        except OSError as error:
            hidden.append(f"{place}: a copy, could not be deleted: {error.strerror}")
    try:
        write(journal, record | {"state": "undoing"})
    except OSError as error:
        log.warning("The journal could not be written, the old one will do: %s", error.strerror)
    waiting = []
    for number, place in places.items():
        over = Path(moves[number]["over"])
        try:
            if place != over:
                rename(place, over)
            waiting.append(number)
        except OSError as error:
            hidden.append(f"{place}: it was {moves[number]['from']} and could not be moved back: {error.strerror}")
    # First all whose old names are free, only then those that have to go somewhere else.
    for last_try in (False, True):
        for number in list(waiting):
            over, old, new = (Path(moves[number][key]) for key in ("over", "from", "to"))
            target = new if last_try and os.path.lexists(old) else old
            if not last_try and os.path.lexists(old):
                continue
            try:
                make_folder(target.parent)
                rename(over, target)
                waiting.remove(number)
                if target == new:
                    changed.append(f"{new}: its old name {old} is taken by another file, so it stayed under the new one")
            except OSError as error:
                if last_try:
                    hidden.append(f"{over}: it was {old} and could not get the name {target}: {error.strerror}")
    return {"changed": changed, "kept_copies": kept, "hidden": hidden}


def unfinished(journals: Path) -> list[dict]:
    """Works that were cut short. One that has only missed the last line of its journal is finished here."""
    left = []
    for work in works(journals):
        if work["state"] == "done":
            continue
        path = journals / f"{work['work_id']}.json"
        if work["state"] == "started":
            record = read(path)
            if all(
                not os.path.lexists(m["over"]) and (same_copy if m["copy"] else same)(Path(m["to"]), m) for m in record["moves"]
            ):
                write(path, record | {"state": "done"})
                continue
        left.append(work)
    return left


async def look(services: Services, strict: bool = True) -> list[dict]:
    """Looks for a work that was cut short, and makes the other commands tell about it."""
    if not services.config.state_folder:
        return []
    try:
        found = await asyncio.to_thread(unfinished, folder(services))
    except (ServiceError, OSError) as error:
        services.attention = f"The journals of place_files cannot be read, some episodes may have hidden names: {error}. Tell the person"
        log.warning(services.attention)
        if strict:
            raise
        return []
    services.attention = (
        f"A work of place_files on {found[0]['series']} was cut short, some episodes may have hidden names. Tell the person, then "
        f"call place_files with undo={found[0]['work_id']}"
        if found
        else None
    )
    if services.attention:
        log.warning(services.attention)
    return found


def visible(services: Services, record: dict) -> None:
    """Without the library every file looks lost, and only the journal knows what the hidden ones were."""
    home = Path(record["home"])
    services.media.folder(home.parent)
    if not home.is_dir() and not all(m["copy"] for m in record["moves"]):
        raise ServiceError(
            "Server", f"does not see the folder of the series {home}, nothing was done", "Repeat when the folder is there again under this path"
        )


def folder(services: Services) -> Path:
    if not services.config.state_folder:
        raise ServiceError("Server", "has no folder to remember the old names", "The person sets STATE_FOLDER")
    return Path(services.config.state_folder) / "places"


def write(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_suffix(".new")
    with fresh.open("w", encoding="utf-8") as file:
        json.dump(record, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    fresh.replace(path)
    # The name of the journal has to be on the disk before the first file gets a hidden name.
    place = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(place)
    finally:
        os.close(place)


def read(path: Path) -> dict:
    try:
        record = json.loads(path.read_text("utf-8"))
        if not record.keys() >= {"work_id", "series", "state", "time", "moves", "made", "home"}:
            raise ValueError("something is missing")
        return record
    except (OSError, ValueError, AttributeError) as error:
        # Files may be hidden, and only this journal knows them.
        raise ServiceError(
            "Server", f"cannot read the journal {path}: {type(error).__name__}", "Tell the person, nothing is done until it is settled"
        ) from error


def works(journals: Path) -> list[dict]:
    """What the journals know, the newest first."""
    found = []
    for path in journals.glob("*.json") if journals.is_dir() else ():
        record = read(path)
        found.append({key: record[key] for key in ("work_id", "series", "state", "time")} | {"files": len(record["moves"])})
    return sorted(found, key=lambda w: w["time"], reverse=True)


async def take_back(services: Services, job: Job, work: str) -> dict:
    journals = folder(services)
    journal = journals / f"{work}.json"
    if not re.fullmatch(r"[0-9a-f]{8}", work) or not await asyncio.to_thread(journal.is_file):
        raise ServiceError(
            "Server", f"remembers no work {work}", "Take work_id from works", works=(await asyncio.to_thread(works, journals))[:20]
        )
    record = await asyncio.to_thread(read, journal)
    await asyncio.to_thread(visible, services, record)
    await alone(services, Path(record["home"]))
    job.details["work_id"] = work
    job.update("placing", read=0, total=len(record["moves"]))
    try:
        left = await asyncio.to_thread(restore, record, journal)
    except OSError as error:
        await look(services, strict=False)
        raise ServiceError(
            "Server",
            f"could not put the files back: {error.strerror or error}",
            "Tell the person, repeat when the cause is gone",
            work_id=work,
        ) from error
    await look(services, strict=False)
    return {
        "status": "restored" if not left else "partly_restored",
        "back": [m["from"] for m in record["moves"] if not m["copy"]] if not left else None,
        **left,
        "hint": "Tell the person what is not as it was: changed are files that are not in their old places or not the same any more, "
        "kept_copies copies in the library that were changed or whose source is not in the downloads any more, hidden files "
        "that have no free name; free one and repeat the undo"
        if left
        else None,
    }
