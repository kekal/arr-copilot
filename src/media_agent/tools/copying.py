"""copy_episodes: brings to the library what Sonarr could not import, videos and separate sound. Nothing is ever written over."""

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

from .. import gate, instructions
from ..clients.qbittorrent import File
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
    path: str = Field(description="Path of the video in the downloads, unchanged")
    season: int = Field(ge=0, description="The season it gets, 0 for specials")
    episode: int = Field(
        ge=0, description="The number it gets: that of the release, or that of Plex when the series already has the order of Plex"
    )
    last_episode: int | None = Field(
        None, description="For a file with several episodes: the last one. The same as episode: there is only one, whatever the name says"
    )
    hash: str | None = Field(None, description="The hash of its torrent from downloads")
    tracks: list[str] | None = Field(
        None,
        description="Paths of the separate sound and subtitles to copy. Leave out: all that belong to the video. Empty list: none. "
        "Name them when two studios have files with one name",
    )
    only_tracks: bool = Field(
        False, description="The library already has the video of this number, only its separate sound and subtitles are missing"
    )


def register(mcp: MCPServer, services: Services) -> None:
    @mcp.tool(
        "copy_episodes",
        description=instructions.TOOLS["copy_episodes"],
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False),
        structured_output=False,
    )
    async def copy_episodes(
        ctx: Context,
        series_id: Annotated[int, Field(description="Id of the series from series_overview, its folder is the place")],
        items: Annotated[list[Copy], Field(min_length=1, description="Videos of the downloads and the numbers they get")],
        apply: Annotated[bool, Field(description="false: only show the plan")] = False,
        revision: Annotated[str | None, Field(description="From the answer with apply=false")] = None,
        nothing_to_import: Annotated[
            bool,
            Field(description="Only after a refusal because the release waits for an import, when Sonarr can import nothing more of it"),
        ] = False,
    ) -> CallToolResult:
        return await services.run(
            ctx,
            "copy_episodes",
            lambda job: copy(services, job, series_id, items, apply, revision, nothing_to_import),
            series_id,
            ([i.model_dump() for i in items], apply, revision, nothing_to_import),
        )


async def copy(
    services: Services, job: Job, series_id: int, items: list[Copy], apply: bool, revision: str | None, nothing_to_import: bool
) -> dict:
    series = await services.sonarr.series_by_id(series_id)
    by_plex = (await gate.enter(services, series))["by_plex"]
    home = Path(series["path"])
    if inside := next((i for i in items if PurePosixPath(i.path).is_relative_to(series["path"])), None):
        raise ServiceError(
            "Server", f"is already a file of the library: {PurePosixPath(inside.path).name}",
            "Only files of the downloads are copied. Another number in the library is given by rearrange_episodes",
        )  # fmt: skip
    torrents = await torrents_of(services, items)
    if not by_plex and not nothing_to_import:
        await import_first(services, items)
    moves, notes = await asyncio.to_thread(plan, services, home, series["title"], items, torrents, by_plex)
    actual = checksum([[m["from"], m["to"], m["size"], m["time"]] for m in moves])
    shown = [{"from": m["from"], "to": m["to"]} for m in moves]
    if not moves:
        return {"status": "no_changes", "notes": notes, "hint": "The library already has all of these files"}
    if not apply:
        return {
            "status": "preview",
            "numbers": "of Plex" if by_plex else "of the release",
            "plan": shown,
            "notes": notes,
            "revision": actual,
            "hint": "Nothing was changed. Show the person the plan as a table, what goes where, and notes if there are any. After the "
            "agreement repeat the same items with apply=true and this revision",
        }
    if revision != actual:
        raise ServiceError(
            "Server",
            "the files or items have changed, nothing was done" if revision else "revision from the answer with apply=false is needed",
            "Show the person the new plan and repeat with the new revision",
            revision=actual,
            plan=shown,
        )
    await carry_out(services, job, home, moves)
    sound = any(kind(m["to"], AUDIO) for m in moves)
    return {
        "status": "done",
        "copied": shown,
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
            "of this release, remove_from_queue; if the record stays there, repeat with nothing_to_import=true",
            downloads=sorted({r.get("title") or r["downloadId"] for r in waiting}),
        )


# The plan


def plan(
    services: Services, home: Path, title: str, items: list[Copy], torrents: dict[str, tuple[str, list[File]]], by_plex: bool
) -> tuple[list[dict[str, Any]], list[str]]:
    """Every file to copy, the tracks of a video before the video. Refuses all of it when a single thing is not clear."""
    if len({Path(i.path).resolve() for i in items}) < len(items):
        raise ServiceError("Server", "a file is named twice", "Name every file once")
    services.media.folder(home.parent)
    shelf, around = Shelf(home, title), Neighbours()
    mode = shelf.videos[0].stat().st_mode & 0o777 if shelf.videos else None
    moves: list[dict[str, Any]] = []
    notes: list[str] = []
    busy: list[str] = []
    foreign: list[str] = []
    if unread := shelf.unread():
        notes.append("Numbers that could not be read, look whether one of these is in the way: " + some(unread))
    for place, item in enumerate(items):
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
                "Pass last_episode, the same number when there is only one",
            )  # fmt: skip
        if own and not by_plex and own[:3] != (item.season, item.episode, last):
            notes.append(f"{video.name}: the release gives it another number, take this one only if the person has decided so")
        tracks = chosen_tracks(video, item, torrents, notes, around)
        there = shelf.holders(item.season, item.episode, last)
        if item.only_tracks:
            source = beside_the_video(video, item, there, tracks, notes)
            files, folder, stem = tracks, source.parent, source.stem
        else:
            files, folder = [*tracks, video], shelf.folder(item.season)
            stem = shelf.stem(item.season, item.episode, last)
            new = folder / (stem + video.suffix)
            # What lies beside a video that is already there belongs to it.
            if not new.exists():
                foreign += strangers(new, {folder / (stem + p.name[len(video.stem) :]) for p in tracks}, around)
            busy += [f"{video.name}: the number is taken by {other}" for other in there if other != new or not same_size(video, new)]
        for other in items[:place]:
            numbers_of_other = Numbers(other.season, other.episode, other.last_episode or other.episode, 0, 0)
            if numbers_of_other.meets(item.season, item.episode, last):
                busy.append(f"{video.name}: gets the same number as {PurePosixPath(other.path).name}")
        if by_plex and any(kind(p.name, AUDIO) for p in tracks):
            notes.append(
                f"{video.name}: its sound is in separate files, Plex does not play them, and join_audio is closed after the rearrangement"
            )
        for path in files:
            services.media.check(str(path))
            state, new = path.stat(), folder / (stem + path.name[len(video.stem) :])
            in_utf8(path, new)
            if same_size(path, new):
                # A copy that was cut short is simply repeated.
                notes.append(f"{new.name} is already in the library with the same size and is not copied again")
                continue
            moves.append({"from": str(path), "to": str(new), "size": state.st_size, "time": state.st_mtime_ns, "mode": mode})
    if busy:
        raise ServiceError(
            "Server",
            "some numbers are not free, nothing was done",
            "Nothing is written over and nobody guesses another number: show the person both files and ask. It may be the same episode, "
            "then no copy is needed; for its separate sound alone there is only_tracks",
            conflicts=busy,
        )
    check_names(moves, home)
    refuse_strangers(foreign)
    return moves, notes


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


def check_names(moves: list[dict[str, Any]], home: Path) -> None:
    folded = [m["to"].casefold() for m in moves]
    # Some file systems do not tell "a" from "A".
    twice = sorted({m["to"] for m in moves if folded.count(m["to"].casefold()) > 1})
    taken = sorted(m["to"] for m in moves if os.path.lexists(m["to"]))
    if twice or taken:
        raise ServiceError(
            "Server",
            "some names are not free, nothing was done",
            "Two files must not get one name. For two studios choose one through tracks, or the person decides",
            named_twice=twice,
            already_there=taken,
        )
    closed_folders({existing(Path(m["to"]).parent) for m in moves})
    if moves and shutil.disk_usage(existing(home)).free < sum(m["size"] for m in moves) + RESERVE:
        raise ServiceError("Server", "there is not enough space for the copies", "Tell the person")


# The work


async def carry_out(services: Services, job: Job, home: Path, moves: list[dict[str, Any]]) -> None:
    """Every copy is made under a hidden name first, so Plex and Sonarr never see a part of a file."""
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
        for move in moves:
            await asyncio.to_thread(rename, move["over"], move["to"])
            named.append(move)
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
