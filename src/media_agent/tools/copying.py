"""copy_episodes: brings to the library what Sonarr could not import, videos and separate sound.

A file of the library is replaced only when the person has agreed, and goes only after the new one is there as a whole.
"""

import asyncio
import logging
import os
import secrets
import shutil
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, Field

from .. import gate, instructions, orders
from ..clients.qbittorrent import File
from ..compact import human_size
from ..errors import ServiceError
from ..files import rename
from ..jobs import Job
from ..library import (
    Neighbours,
    Numbers,
    Shelf,
    allow,
    closed_folders,
    companions,
    existing,
    in_utf8,
    make_folder,
    new_folders,
    numbers,
    refuse_strangers,
    settle,
    some,
    strangers,
)
from ..selection import kind, tracks_of
from ..services import Services
from ..torrent import AUDIO, SUBTITLES, VIDEO
from .settings import checksum

log = logging.getLogger(__name__)
RESERVE = 1024**3
# Not finished copies. Only copies ever have this name, so one that a stopped server has left can be deleted.
HIDDEN = ".media-agent-copy-"


class Copy(BaseModel):
    path: str = Field(description="The video: its name from files of downloads with hash, or the whole path from episode_titles, unchanged")
    season: int = Field(ge=0, description="The season it gets, 0 for specials")
    episode: int = Field(
        ge=0, description="The number it gets: that of the release, or that of Plex when the series already has the order of Plex"
    )
    last_episode: int | None = Field(
        None, description="For a file with several episodes that is to have all their numbers: the last one. The same as episode: the name "
        "states only this one"
    )
    hash: str | None = Field(None, description="The hash of its torrent from downloads")
    tracks: list[str] | None = Field(
        None,
        description="Names or paths of the separate sound and subtitles to copy. Leave out: all that belong to the video. Empty list: none. "
        "Name them when two studios have files with one name",
    )
    only_tracks: bool = Field(
        False, description="The library already has the video of this number, only its separate sound and subtitles are missing"
    )


def register(mcp: MCPServer, services: Services) -> None:
    @mcp.tool(
        "copy_episodes",
        description=instructions.TOOLS["copy_episodes"],
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False),
        structured_output=False,
    )
    async def copy_episodes(
        ctx: Context,
        series_id: Annotated[int, Field(description="Id of the series from series_overview, its folder is the place")],
        items: Annotated[list[Copy], Field(min_length=1, description="Videos of the downloads and the numbers they get")],
        apply: Annotated[bool, Field(description="false: only show the plan")] = False,
        revision: Annotated[str | None, Field(description="From the answer with apply=false")] = None,
        allow_replace: Annotated[
            bool,
            Field(
                description="Delete the videos that hold these numbers now. With apply=false it only shows the table of all "
                "replacements; with apply=true only after the person has agreed to this table"
            ),
        ] = False,
        nothing_to_import: Annotated[
            bool,
            Field(description="Only after a refusal because the release waits for an import, when Sonarr can import nothing more of it"),
        ] = False,
    ) -> CallToolResult:
        return await services.run(
            ctx,
            "copy_episodes",
            lambda job: copy(services, job, series_id, items, apply, revision, nothing_to_import, allow_replace),
            series_id,
            ([i.model_dump() for i in items], apply, revision, nothing_to_import, allow_replace),
        )


async def copy(
    services: Services, job: Job, series_id: int, items: list[Copy], apply: bool, revision: str | None, nothing_to_import: bool,
    allow_replace: bool = False,
) -> dict:  # fmt: skip
    series = await services.sonarr.series_by_id(series_id)
    record = await gate.enter(services, series)
    by_plex = record["by_plex"]
    home = Path(series["path"])
    torrents = await torrents_of(services, items)
    items = [whole_paths(item, torrents) for item in items]
    if inside := next((i for i in items if PurePosixPath(i.path).is_relative_to(series["path"])), None):
        raise ServiceError(
            "Server", f"is already a file of the library: {PurePosixPath(inside.path).name}",
            "Only files of the downloads are copied. Another number in the library is given by rearrange_episodes",
        )  # fmt: skip
    if not by_plex and not nothing_to_import:
        await import_first(services, items)
    moves, notes, going = await asyncio.to_thread(plan, services, home, series["title"], items, torrents, by_plex, allow_replace)
    table = [row["columns"] for row in going]
    old = [file for row in going for file in row["files"]]
    actual = checksum([[[m["from"], m["to"], m["size"], m["time"]] for m in moves], [[f["path"], f["size"], f["time"]] for f in old]])
    shown = [{"from": m["from"], "to": m["to"]} for m in moves]
    if not moves and not old:
        return {"status": "no_changes", "notes": notes, "hint": "The library already has all of these files"}
    if not apply:
        return {
            "status": "preview",
            "numbers": "of Plex" if by_plex else "of the release",
            "replacements": table,
            "plan": shown,
            "notes": notes,
            "revision": actual,
            "hint": "Nothing was changed. "
            + (
                "First show replacements as one table, every row and column word for word, and say that the files in the columns Deleted "
                "and Deleted with it go for good: there is no undo. Say also what is lost, sound that the new file does not have or a "
                "second episode inside the old one. One "
                "agreement to the whole table is enough. If the person refuses some rows, leave only the videos in Put instead of those "
                "rows out of items and ask for a new plan. "
                if table
                else ""
            )
            + "Show the person the plan as a table, what goes where, "
            + ("without the files that replacements already has, " if table else "")
            + "and notes if there are any. After the "
            "agreement repeat the same items with apply=true and this revision" + (", and with allow_replace=true" if table else ""),
        }
    if revision != actual:
        raise ServiceError(
            "Server",
            "the files or items have changed, nothing was done" if revision else "revision from the answer with apply=false is needed",
            "Show the person the new replacements as one table, every row and column word for word, and the new plan, and ask for a new "
            "agreement. Only after it repeat with apply=true, allow_replace=true and the new revision"
            if table
            else "Show the person the new plan and repeat with the new revision",
            revision=actual,
            plan=shown,
            replacements=table,
        )
    await carry_out(services, job, home, moves, old, record, [(r["old"], new) for r in going for new in r["new"]])
    sound = any(kind(m["to"], AUDIO) for m in moves)
    return {
        "status": "done",
        "copied": shown,
        "replaced": table,
        "notes": notes,
        "hint": "The files are in the library, the downloads stay as they are. "
        + (
            "This series has the order of Plex, so join_audio is closed and Plex does not play the separate sound: tell the person"
            if sound and by_plex
            else "Now join_audio: Plex does not play the separate sound"
            if sound
            else "Next, only if the person wants the order of Plex: rearrange_episodes"
            if not by_plex
            else "The numbers are already those of Plex"
        ),
    }


async def torrents_of(services: Services, items: list[Copy]) -> dict[str, tuple[str, list[File]]]:
    torrents: dict[str, tuple[str, list[File]]] = {}
    for item in items:
        if item.hash and item.hash not in torrents:
            torrent = await services.qbittorrent.find(item.hash)
            if torrent is None:
                raise ServiceError("qBittorrent", f"has no torrent {item.hash}", "Take the hash from downloads")
            torrents[item.hash] = (torrent["save_path"], await services.qbittorrent.all_files(item.hash))
    # Anybody can name a file of the downloads, but only its torrent knows whether it is complete.
    if loose := [i for i in items if not i.hash]:
        every = await services.qbittorrent.torrents()
        for item in loose:
            if owner := next((t for t in every if holds(t, item.path)), None):
                raise ServiceError(
                    "Server", f"needs the hash of the torrent for {PurePosixPath(item.path).name}", "Pass it in the item", hash=owner["hash"]
                )
    return torrents


def whole_paths(item: Copy, torrents: dict[str, tuple[str, list[File]]]) -> Copy:
    """downloads shows names as they are in the torrent, without the folder of the downloads."""
    if not item.hash:
        if not PurePosixPath(item.path).is_absolute():
            raise ServiceError(
                "Server", f"does not know where this file is: {item.path}", "Pass the hash of its torrent with a name from downloads, or the whole path"
            )
        return item
    folder = PurePosixPath(torrents[item.hash][0])
    return item.model_copy(
        update={"path": str(folder / item.path), "tracks": None if item.tracks is None else [str(folder / t) for t in item.tracks]}
    )


def holds(torrent: dict, path: str) -> bool:
    return PurePosixPath(path).is_relative_to(PurePosixPath(torrent.get("save_path") or "/") / torrent["name"])


async def import_first(services: Services, items: list[Copy]) -> None:
    hashes = {i.hash.upper() for i in items if i.hash}
    waiting = [r for r in await services.sonarr.queue() if (r.get("downloadId") or "").upper() in hashes and gate.is_waiting(r)]
    if waiting:
        raise ServiceError(
            "Server",
            "this release still waits for an import, and the import comes before the copy, nothing was done",
            "import_files with all the episodes that Sonarr knows, and in skip_paths those that it does not have. If it can import nothing "
            "of this release, remove_from_queue, the files stay; if the record stays too, repeat with nothing_to_import=true",
            downloads=sorted({r.get("title") or r["downloadId"] for r in waiting}),
        )


# The plan


def plan(
    services: Services, home: Path, title: str, items: list[Copy], torrents: dict[str, tuple[str, list[File]]], by_plex: bool,
    allow_replace: bool,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:  # fmt: skip
    """Every file to copy, the tracks of a video before the video, notes, and what is replaced. Refuses all of it when a single
    thing is not clear."""
    if len({Path(i.path).resolve() for i in items}) < len(items):
        raise ServiceError("Server", "a file is named twice", "Name every file once")
    services.media.folder(home.parent)
    shelf, around = Shelf(home, title), Neighbours()
    mode = shelf.videos[0].stat().st_mode & 0o777 if shelf.videos else None
    moves: list[dict[str, Any]] = []
    notes: list[str] = []
    busy: list[str] = []
    twins: list[str] = []
    foreign: list[str] = []
    going: dict[Path, dict[str, Any]] = {}
    hosts: dict[str, Path] = {}
    if unread := shelf.unread():
        notes.append("Numbers that could not be read, look whether one of these is in the way: " + some(unread))
    for place, item in enumerate(items):
        taken, leaving = [], set()
        services.media.check(item.path)
        video = Path(item.path)
        if not kind(video.name, VIDEO):
            raise ServiceError("Server", f"is not a video: {video.name}", "Name the videos, their tracks go along")
        if video.resolve().is_relative_to(home.resolve()):
            raise ServiceError("Server", f"is already in the folder of the series: {video}", "Only files of the downloads are copied")
        last = item.last_episode if item.last_episode is not None else item.episode
        if last < item.episode:
            raise ServiceError("Server", f"last_episode is before episode: {video.name}", "Correct the numbers")
        own = numbers(video.stem)
        if own and own.last > own.first and item.last_episode is None:
            raise ServiceError(
                "Server", f"the name says that there are several episodes inside: {video.name}",
                "Pass last_episode. The same number as episode: the name states only this one, as the other files of the series may have it",
            )  # fmt: skip
        if own and not by_plex and own[:3] != (item.season, item.episode, last):
            notes.append(f"{video.name}: the release gives it another number, take this one only if the person has decided so")
        tracks = chosen_tracks(video, item, torrents, notes, around)
        there = shelf.holders(item.season, item.episode, last)
        if item.only_tracks:
            source = beside_the_video(video, item, there, tracks, notes)
            files, folder, stem = tracks, source.parent, source.stem
            hosts[video.name] = source
        else:
            files, folder = [*tracks, video], shelf.folder(item.season)
            stem = shelf.stem(item.season, item.episode, last)
            new = folder / (stem + video.suffix)
            taken = [other for other in there if other != new or not same_size(video, new)]
            if allow_replace:
                for other in taken:
                    if other in going:
                        going[other]["new"].append(str(new))
                        going[other]["columns"]["Put instead"] += f"; {video.name}, {human_size(video.stat().st_size)}"
                    else:
                        going[other] = replacement(other, video, new, shelf.known[other], around, home)
            else:
                busy += [f"{video.name}, {human_size(video.stat().st_size)}: the number is taken by {other}, {human_size(other.stat().st_size)}" for other in taken]
            # What lies beside a video that is already there belongs to it.
            leaving = {f["path"] for row in going.values() for f in row["files"]}
            if not new.exists() or new in going:
                foreign += strangers(new, {*map(Path, leaving)} | {folder / (stem + p.name[len(video.stem) :]) for p in tracks}, around)
        for other in items[:place]:
            numbers_of_other = Numbers(other.season, other.episode, other.last_episode or other.episode, 0, 0)
            if numbers_of_other.meets(item.season, item.episode, last):
                twins.append(f"{video.name}: gets the same number as {PurePosixPath(other.path).name}")
        if by_plex and any(kind(p.name, AUDIO) for p in tracks):
            notes.append(
                f"{video.name}: its sound is in separate files, Plex does not play them, and join_audio is closed after the rearrangement"
            )
        for path in files:
            services.media.check(str(path))
            state, new = path.stat(), folder / (stem + path.name[len(video.stem) :])
            in_utf8(path, new)
            # An old track that goes may well have the size of the new one.
            if same_size(path, new) and str(new) not in leaving:
                # A copy that was cut short is simply repeated.
                notes.append(f"{new.name} is already in the library with the same size and is not copied again")
                continue
            moves.append({"from": str(path), "to": str(new), "size": state.st_size, "time": state.st_mtime_ns, "mode": mode, "late": bool(taken)})
    if twins:
        raise ServiceError(
            "Server", "two files of items get the same number, nothing was done",
            "Every number gets one file. Find out which is which, or ask the person which one to take, and leave the other out of items",
            conflicts=twins,
        )  # fmt: skip
    if busy:
        raise ServiceError(
            "Server",
            "some numbers are not free, nothing was done",
            ("The series has the order of Plex, so these are the same episodes. " if by_plex else "First look which episode the file in the "
            "way is, by its name or episode_titles. Another episode: the numbers of the release and of Sonarr differ. If Sonarr has yours under "
            "another number, find it by the title, it goes through import_files; if not, the person names a number or leaves it out. Never "
            "take a free number only to get past this. The same episode: ")
            + "no copy is needed if the library has it as good; for its separate sound alone there is only_tracks; for a better file repeat "
            "all items at once with allow_replace=true and apply=false: nothing is changed, and the answer has one table of all "
            "replacements. Show it to the person and ask for one agreement to all of it",
            conflicts=busy,
        )
    if mixed := [video for video, source in hosts.items() if source in going]:
        raise ServiceError(
            "Server", "the video that would get these separate tracks is replaced in the same plan, nothing was done",
            "Give the whole new episode instead of only_tracks, or leave its video out of the replacements", files=mixed,
        )  # fmt: skip
    for row in going.values():
        lost = sorted({*range(row["numbers"].first, row["numbers"].last + 1)} - {
            n for i in items if not i.only_tracks and i.season == row["numbers"].season
            for n in range(i.episode, (i.last_episode if i.last_episode is not None else i.episode) + 1)
        })  # fmt: skip
        row["columns"]["Left without a file"] = ", ".join(f"S{row['numbers'].season}E{n}" for n in lost) or "nothing"
    check_names(moves, home, {Path(f["path"]) for row in going.values() for f in row["files"]})
    refuse_strangers(foreign)
    return moves, notes, list(going.values())


def replacement(old: Path, video: Path, new: Path, held: Numbers, around: Neighbours, home: Path) -> dict[str, Any]:
    """A row of the table. What lies beside the old video belongs to it and would be taken for the sound of the new one."""
    files = []
    for path in [old, *companions(old, around)]:
        in_utf8(path, path)
        state = path.stat()
        files.append({"path": str(path), "size": state.st_size, "time": state.st_mtime_ns, "id": state.st_ino})
    size, fresh = files[0]["size"], video.stat().st_size
    return {
        "old": str(old), "new": [str(new)], "numbers": held, "files": files,
        "columns": {
            "Number": f"S{held.season}E{held.first}" + (f"-{held.last}" if held.last > held.first else ""),
            "Deleted": f"{old.relative_to(home)}, {human_size(size)}",
            "Put instead": f"{video.name}, {human_size(fresh)}" + (", the same size, perhaps the same file" if size == fresh else ""),
            "Deleted with it": "; ".join(str(Path(f["path"]).relative_to(home)) for f in files[1:]) or "nothing",
        },
    }  # fmt: skip


def same_size(path: Path, new: Path) -> bool:
    return new.is_file() and new.stat().st_size == path.stat().st_size


def chosen_tracks(
    video: Path, item: Copy, torrents: dict[str, tuple[str, list[File]]], notes: list[str], around: Neighbours
) -> list[Path]:
    if item.hash:
        along, off = torrent_tracks(video, item, *torrents[item.hash])
        if off:
            notes.append(f"{video.name}: these tracks are switched off in qBittorrent and are not copied: {some(off)}")
    else:
        along = [p for p in companions(video, around) if kind(p.name, AUDIO | SUBTITLES)]
        notes.append(f"{video.name}: no torrent is named, so nobody has checked that the file is complete")
    if item.tracks is None:
        return along
    if strange := sorted(set(item.tracks) - {str(p) for p in along}):
        raise ServiceError(
            "Server", f"these are not tracks of {video.name}", "Take them from possible", tracks=strange, possible=[str(p) for p in along]
        )
    return [p for p in along if str(p) in item.tracks]


def beside_the_video(video: Path, item: Copy, there: list[Path], tracks: list[Path], notes: list[str]) -> Path:
    if len(there) != 1:
        raise ServiceError(
            "Server", f"the library has {len(there)} videos with the number of {video.name}, and one is needed for only_tracks",
            "Check season and episode; without a video in the library leave only_tracks out", videos=[str(p) for p in there],
        )  # fmt: skip
    if not tracks:
        raise ServiceError("Server", f"there are no separate tracks for {video.name}", "Look at the files of the release in downloads with hash")
    if not same_size(video, there[0]):
        notes.append(
            f"{there[0].name} has another size than the video of the release: its sound may be joined already, or it is another version "
            "and the tracks do not fit. Check that before the agreement"
        )
    return there[0]


def torrent_tracks(video: Path, item: Copy, save_path: str, files: list[File]) -> tuple[list[Path], list[str]]:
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


def check_names(moves: list[dict[str, Any]], home: Path, going: set[Path]) -> None:
    folded = [m["to"].casefold() for m in moves]
    # Some file systems do not tell "a" from "A".
    twice = sorted({m["to"] for m in moves if folded.count(m["to"].casefold()) > 1})
    taken = sorted(m["to"] for m in moves if os.path.lexists(m["to"]) and Path(m["to"]) not in going)
    if twice or taken:
        raise ServiceError(
            "Server",
            "some names are not free, nothing was done",
            "Two files must not get one name. For two studios choose one through tracks, or the person decides",
            named_twice=twice,
            already_there=taken,
        )
    closed_folders({existing(Path(m["to"]).parent) for m in moves} | {p.parent for p in going})
    if moves and shutil.disk_usage(existing(home)).free < sum(m["size"] for m in moves) + RESERVE:
        raise ServiceError("Server", "there is not enough space for the copies", "Tell the person")


# The work


async def carry_out(
    services: Services, job: Job, home: Path, moves: list[dict[str, Any]], old: list[dict[str, Any]], record: dict,
    pairs: list[tuple[str, str]],
) -> None:  # fmt: skip
    """Every copy is made under a hidden name first, so Plex and Sonarr never see a part of a file.

    Old files go last. At every moment an episode has its old file or its new one, and the same call again finishes the work.
    """
    token = secrets.token_hex(4)
    for number, move in enumerate(moves):
        move["over"] = str(Path(move["to"]).parent / f"{HIDDEN}{token}-{number}")
    made = await asyncio.to_thread(new_folders, [m["to"] for m in moves])
    job.update("copying", read=0, total=len(moves))
    named: list[dict[str, Any]] = []
    try:
        await asyncio.to_thread(sweep, home)
        for number, move in enumerate(moves, 1):
            await asyncio.to_thread(copy_one, move)
            job.update(read=number)
        # The copies take minutes, and somebody may have begun to work meanwhile. The names themselves take a moment.
        await gate.alone(services, home)
        await asyncio.to_thread(unchanged, old)
        for move in moves:
            if not move["late"]:
                await asyncio.to_thread(rename, move["over"], move["to"])
                named.append(move)
        if old and record["work"]:
            # Before the first old file goes: a new name changes nothing of what the record knows a file by.
            fresh = {m["to"]: m["over"] for m in moves}
            changed = await asyncio.to_thread(orders.replaced, record, [(o, n, fresh.get(n, n)) for o, n in pairs])
            await asyncio.to_thread(services.orders.put, changed)
        await asyncio.to_thread(settle, {str(Path(m["to"]).parent) for m in moves})
    except (OSError, ServiceError) as error:
        log.warning("Copying to %s stopped: %s", home.name, error)
        reason = error.reason if isinstance(error, ServiceError) else error.strerror or str(error) or type(error).__name__
        left = await asyncio.to_thread(take_away, moves, named, made)
        raise ServiceError(
            "Server",
            f"could not copy the files: {reason}. " + ("Some copies could not be deleted" if left else "The library is as it was"),
            "Tell the person" if left or isinstance(error, OSError) else "Repeat in some minutes",
            copies_left=left,
        ) from error
    if old:
        try:
            await asyncio.to_thread(take_places, [m for m in moves if m["late"]], old)
        except OSError as error:
            log.warning("Replacing in %s stopped: %s", home.name, error)
            raise ServiceError(
                "Server",
                f"could not replace all the files: {error.strerror or error}. The new files are in the library or still hidden, no episode "
                "is left without a file",
                "Tell the person. When the cause is gone, repeat the same items with allow_replace=true and apply=false, then with the new "
                "revision: what is done already is left out",
            ) from error


def unchanged(old: list[dict[str, Any]]) -> None:
    for file in old:
        if not orders.same(Path(file["path"]), file):
            raise OSError(0, f"{Path(file['path']).name} has changed since the plan")


def take_places(moves: list[dict[str, Any]], old: list[dict[str, Any]]) -> None:
    """Old tracks go, new videos come, old videos go, new tracks come: whenever this stops, no video has the sound of another one."""
    unchanged(old)
    paths = {f["path"] for f in old}
    for file in old:
        if not kind(file["path"], VIDEO):
            Path(file["path"]).unlink(missing_ok=True)
    for move in moves:
        if kind(move["to"], VIDEO):
            # In one step: there is no moment without a file.
            (os.replace if move["to"] in paths else rename)(move["over"], move["to"])
    new = {m["to"] for m in moves}
    for file in old:
        if kind(file["path"], VIDEO) and file["path"] not in new:
            Path(file["path"]).unlink(missing_ok=True)
    for move in moves:
        if not kind(move["to"], VIDEO):
            rename(move["over"], move["to"])
    settle({str(Path(p).parent) for p in paths | new})


def sweep(home: Path) -> None:
    """Parts of copies left by a server that was stopped in the middle. Nobody else has seen them under these names."""
    for path in list(home.rglob(f"{HIDDEN}*")):
        log.warning("Deleting a copy that was not finished: %s", path)
        path.unlink(missing_ok=True)


def copy_one(move: dict[str, Any]) -> None:
    old, over = Path(move["from"]), Path(move["over"])
    state = old.stat()
    if (state.st_size, state.st_mtime_ns) != (move["size"], move["time"]):
        raise OSError(0, f"{old.name} has changed since the plan")
    make_folder(over.parent)
    with old.open("rb") as source, over.open("xb") as target:
        shutil.copyfileobj(source, target, 4 * 1024 * 1024)
        target.flush()
        os.fsync(target.fileno())
    # Sonarr can change the copy only as far as these rights allow.
    allow(over, move["mode"])
    state = over.stat()
    if state.st_size != move["size"]:
        raise OSError(0, f"the copy of {old.name} is not complete")
    move["id"] = state.st_ino


def take_away(moves: list[dict[str, Any]], named: list[dict[str, Any]], made: list[str]) -> list[str]:
    left = []
    for move in moves:
        path = Path(move["to"] if move in named else move["over"])
        try:
            if move in named and path.stat().st_ino != move["id"]:
                left.append(str(path))
                continue
            path.unlink(missing_ok=True)
        except OSError as error:
            left.append(f"{path}: {error.strerror}")
    for path in reversed(made):
        try:
            os.rmdir(path)
        except OSError:
            pass  # Something else lives there now, or it was never made.
    return left
