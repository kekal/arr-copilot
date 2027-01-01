"""rearrange_episodes, mark_plex_order: the last step, the numbers of Plex. First a plan, then the work, and a way back."""

import asyncio
import logging
import os
import secrets
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import BaseModel, Field

from .. import gate, instructions, orders
from ..errors import ServiceError
from ..jobs import Job
from ..library import (
    NUMBER,
    Neighbours,
    Numbers,
    Shelf,
    closed_folders,
    companions,
    existing,
    in_utf8,
    numbers,
    refuse_strangers,
    separate_sound,
    some,
    strangers,
    stray,
)
from ..services import Services
from .settings import checksum

log = logging.getLogger(__name__)


class Place(BaseModel):
    path: str = Field(description="Path of the video in the library now, unchanged")
    season: int = Field(ge=0, description="Its season in Plex, 0 for specials")
    episode: int = Field(ge=0, description="Its number in Plex")
    last_episode: int | None = Field(
        None, description="For a file with several episodes that is to have all their numbers: the last one. The same as episode: the name "
        "states only this one"
    )


def register(mcp: MCPServer, services: Services) -> None:
    def tool(name: str, destructive: bool):
        annotations = ToolAnnotations(read_only_hint=False, destructive_hint=destructive, idempotent_hint=not destructive)
        return mcp.tool(name, description=instructions.TOOLS[name], annotations=annotations, structured_output=False)

    @tool("rearrange_episodes", destructive=True)
    async def rearrange_episodes(
        ctx: Context,
        series_id: Annotated[int, Field(description="Id of the series from series_overview")],
        items: Annotated[
            list[Place] | None, Field(description="Videos of the library and their numbers in Plex. Not needed for undo")
        ] = None,
        apply: Annotated[bool, Field(description="false: only show the plan")] = False,
        revision: Annotated[str | None, Field(description="From the answer with apply=false")] = None,
        leave_sound: Annotated[
            bool, Field(description="Only after a refusal because of separate sound, when the person has agreed to go on without joining it")
        ] = False,
        nothing_to_import: Annotated[
            bool,
            Field(description="Only after a refusal because a download waits for an import, when Sonarr can import nothing more of it"),
        ] = False,
        undo: Annotated[bool, Field(description="Give all files back the numbers they had before the order of Plex")] = False,
    ) -> CallToolResult:
        if undo:
            return await services.run(ctx, "rearrange_episodes", lambda job: take_back(services, job, series_id), series_id, "undo")
        asked = [i.model_dump() for i in items or []]
        return await services.run(
            ctx,
            "rearrange_episodes",
            lambda job: rearrange(services, job, series_id, items or [], apply, revision, leave_sound, nothing_to_import),
            series_id,
            (asked, apply, revision, leave_sound, nothing_to_import),
        )

    @tool("mark_plex_order", destructive=False)
    async def mark_plex_order(
        ctx: Context,
        series_id: Annotated[int, Field(description="Id of the series from series_overview")],
        by_plex: Annotated[bool, Field(description="true: the files already have the numbers of Plex. false: those of Sonarr")],
    ) -> CallToolResult:
        return await services.run(ctx, "mark_plex_order", lambda job: mark(services, series_id, by_plex), series_id, by_plex)


async def mark(services: Services, series_id: int, by_plex: bool) -> dict:
    series = await services.sonarr.series_by_id(series_id)
    record = await gate.enter(services, series)
    # Refused without a folder for the memory, otherwise the mark would be lost in silence.
    services.orders.path(series["tvdbId"])
    try:
        await asyncio.to_thread(services.orders.put, record | {"by_plex": by_plex})
    except OSError as error:
        raise ServiceError(
            "Server", f"could not write the mark: {error.strerror or error}, nothing was done", "The person looks at the volume /state"
        ) from error
    return {
        "series": series["title"],
        "episodes_by_plex": by_plex,
        "hint": "import_files and join_audio are closed for this series now, new files come in through copy_episodes under the numbers of "
        "Plex, and what is missing you work out through plex_order with series_id"
        if by_plex
        else "The series follows Sonarr again, import_files and join_audio are open. No file was renamed",
    }


async def rearrange(
    services: Services, job: Job, series_id: int, items: list[Place], apply: bool, revision: str | None, leave_sound: bool,
    nothing_to_import: bool = False,
) -> dict:  # fmt: skip
    if not items:
        raise ServiceError("Server", "items are needed", "Pass the videos with their numbers in Plex, or undo=true")
    series = await services.sonarr.series_by_id(series_id)
    record = await gate.enter(services, series)
    services.orders.path(series["tvdbId"])
    home = Path(series["path"])
    unknown: list[str] = []
    await asyncio.to_thread(services.media.folder, home.parent)
    if not record["by_plex"] and not nothing_to_import:
        await gate.nothing_waits(services, series_id, "rearrange_episodes")
        unknown = await gate.unknown_downloads(services)
    apart = await asyncio.to_thread(separate_sound, home)
    if apart and not leave_sound:
        raise ServiceError(
            "Server",
            "some videos still have their sound in separate files, nothing was done",
            ("This series already has the order of Plex, so the sound can be joined only after undo=true. " if record["by_plex"] else "First join_audio: it is closed after the rearrangement. ")
            + "If the sound cannot or need not be joined, ask the person, and only with their agreement repeat with leave_sound=true",
            videos_with_separate_sound=[p.name for p in sorted(apart)][:50],
            total=len(apart),
        )
    moves, stay, notes = await asyncio.to_thread(plan, services, home, series["title"], items)
    if apart:
        notes.append(f"{len(apart)} videos go on with their sound in separate files, Plex does not play it")
    if unknown:
        notes.append(
            "These downloads wait for an import, and Sonarr does not know of which series they are. If one is of this series, import it "
            f"first, afterwards it cannot be imported: {some(unknown)}"
        )
    actual = checksum([[m["from"], m["to"], m["size"], m["time"]] for m in moves])
    shown = [{"from": m["from"], "to": m["to"]} for m in moves]
    if not moves:
        return {
            "status": "no_changes",
            "hint": "The files already have these numbers. If the whole series follows Plex, ask the person and call mark_plex_order",
        }
    if not apply:
        return {
            "status": "preview",
            "plan": shown,
            "keep_their_numbers": stay,
            "notes": notes,
            "revision": actual,
            "hint": "Nothing was changed. Show the person the plan as a table, what becomes what, then notes and keep_their_numbers: these "
            "videos are not in items, so their numbers must already be those of Plex. Say that afterwards the import and the join "
            "are closed for this series. After the agreement repeat the same items with apply=true and this revision",
        }
    if revision != actual:
        raise ServiceError(
            "Server",
            "the files or items have changed, nothing was done" if revision else "revision from the answer with apply=false is needed",
            "Show the person the new plan and repeat with the new revision",
            revision=actual,
            plan=shown,
        )
    fresh = await asyncio.to_thread(orders.begin, record, home, moves, secrets.token_hex(4))
    try:
        await asyncio.to_thread(services.orders.put, fresh)
    except OSError as error:
        try:
            await asyncio.to_thread(services.orders.put, record)
        except OSError as failure:
            log.warning("The record could not be put back: %s", failure.strerror)
        raise ServiceError(
            "Server", f"could not write down the old names: {error.strerror or error}, nothing was done", "The person looks at the volume /state"
        ) from error
    job.update("rearranging")
    try:
        await asyncio.to_thread(orders.carry_out, fresh["work"])
    except OSError as error:
        await give_up(services, fresh, error)
    try:
        await asyncio.to_thread(services.orders.put, orders.finished(fresh))
    except OSError as error:
        # The work itself is done. The next command looks at the files and sees that.
        notes.append(f"The record could not be finished: {error.strerror}. The undo works all the same")
    return {
        "status": "done",
        "episodes_by_plex": True,
        "done": shown,
        "keep_their_numbers": stay,
        "notes": notes,
        "hint": "The series has the order of Plex now. import_files and join_audio are closed for it, a new episode goes through "
        "copy_episodes under its number of Plex. To put everything back: rearrange_episodes with undo=true",
    }


async def give_up(services: Services, record: dict, error: OSError) -> None:
    log.warning("The rearrangement of %s stopped: %s", record["series"], error)
    cause = f"could not rename the files: {error.strerror or error}. "
    try:
        left: dict[str, Any] = await asyncio.to_thread(orders.restore, services.orders, record)
    except (ServiceError, OSError) as failure:
        left = {"failure": str(failure)}
    await gate.look(services, strict=False)
    if left:
        raise ServiceError(
            "Server",
            f"{cause}Not every file is in its old place",
            "Tell the person what is where. While files have hidden names, try undo=true when the cause is gone",
            **left,
        ) from error
    raise ServiceError("Server", f"{cause}Everything is back in its old place", "Tell the person") from error


async def take_back(services: Services, job: Job, series_id: int) -> dict:
    series = await services.sonarr.series_by_id(series_id)
    # May finish a record that has only missed its last line.
    await gate.look(services, strict=False)
    record = await asyncio.to_thread(services.orders.get, series)
    work = record["work"]
    if not work:
        raise ServiceError(
            "Server",
            "remembers no rearrangement of this series, nothing was done",
            "If the person has rearranged it by hand, only they know the old numbers. When the files have the numbers of Sonarr again, "
            "call mark_plex_order with by_plex=false",
        )
    home = Path(work["home"])
    await asyncio.to_thread(visible, services, home)
    await gate.alone(services, home)
    # As it is at this moment, also for the list of what came later.
    work = await asyncio.to_thread(orders.settled, work)
    record |= {"work": work}
    job.update("rearranging")
    try:
        left = await asyncio.to_thread(orders.restore, services.orders, record)
    except OSError as error:
        await gate.look(services, strict=False)
        raise ServiceError(
            "Server", f"could not put the files back: {error.strerror or error}", "Tell the person, repeat when the cause is gone"
        ) from error
    await gate.look(services, strict=False)
    known = {*work["files"], *(m["from"] for m in work["moves"])}
    later = [str(p) for p in (await asyncio.to_thread(Shelf, home, series["title"])).videos if str(p) not in known]
    by_plex = (await asyncio.to_thread(services.orders.get, series))["by_plex"]
    mixed = bool(left.get("changed") or left.get("hidden"))
    hints = []
    if left:
        hints.append(
            "Tell the person what is not as it was: changed are files that are not in their old places or not the same any more, "
            "hidden files that have no free name; free one and repeat the undo, gone files beside the videos that somebody has deleted"
        )
    if left.get("changed") and not left.get("hidden") and not by_plex:
        hints.append(
            "Some files may still have numbers of Plex: do not call import_files or join_audio for this series until the person has "
            "settled them, or call mark_plex_order with by_plex=true"
        )
    if later and not mixed:
        hints.append("came_later were copied under numbers of Plex, which are not those of Sonarr: ask the person what to do with them")
    if by_plex:
        hints.append(
            "The files have the numbers they had before this rearrangement, and those are of Plex too, so import_files and join_audio stay "
            "closed. See episodes_by_plex in series_overview"
        )
    return {
        "status": "partly_restored" if left else "restored",
        "episodes_by_plex": by_plex,
        "back": None if left else [m["from"] for m in work["moves"]],
        "came_later": None if mixed else later,
        **left,
        "hint": ". ".join(hints) or "The numbers are the old ones, import_files and join_audio are open again",
    }


def visible(services: Services, home: Path) -> None:
    """Without the library every file looks lost, and only the record knows what the hidden ones were."""
    services.media.folder(home.parent)
    if not home.is_dir():
        raise ServiceError(
            "Server", f"does not see the folder of the series {home}, nothing was done", "Repeat when the folder is there again under this path"
        )


# The plan


def plan(services: Services, home: Path, title: str, items: list[Place]) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Every file to rename, the videos nobody has named and notes. Refuses all of it when a single thing is not clear."""
    if len({Path(i.path).resolve() for i in items}) < len(items):
        raise ServiceError("Server", "a file is named twice", "Name every file once")
    shelf, around = Shelf(home, title), Neighbours()
    moves: list[dict[str, Any]] = []
    notes: list[str] = []
    wanted: list[tuple[Path, int, int, int]] = []
    if unread := shelf.unread():
        notes.append("Numbers that could not be read, look whether one of these is in the way: " + some(unread))
    for item in items:
        services.media.check(item.path)
        video = Path(item.path)
        if video not in shelf.videos:
            raise ServiceError(
                "Server",
                f"is not a video of this series in the library: {video}",
                "Only files of the library are renamed. A file of the downloads goes there first: by import_files, what Sonarr does not know "
                "by copy_episodes; when the series already has the order of Plex, only by copy_episodes",
            )
        last = item.last_episode if item.last_episode is not None else item.episode
        if last < item.episode:
            raise ServiceError("Server", f"last_episode is before episode: {video.name}", "Correct the numbers")
        own = shelf.known.get(video)
        if own and own.last > own.first and item.last_episode is None:
            raise ServiceError(
                "Server", f"the name says that there are several episodes inside: {video.name}",
                "Pass last_episode. The same number as episode: the name states only this one",
            )  # fmt: skip
        if not own and NUMBER.search(video.stem):
            raise ServiceError(
                "Server", f"cannot read the number in this name for certain: {video.name}", "Ask the person to give it a simple name first"
            )
        wanted.append((video, item.season, item.episode, last))
        if own:
            stem = video.stem[: own.start] + shelf.text(item.season, item.episode, last) + video.stem[own.end :]
            if strays := stray(video, own, around):
                notes.append(f"{video.name}: these files have its number but not its name, they stay: " + some(strays))
        else:
            stem = shelf.stem(item.season, item.episode, last)
            notes.append(f"{video.name}: no number was found in this name, so the whole name is new")
        if (read := numbers(stem)) is None or read[:3] != (item.season, item.episode, last):
            raise ServiceError(
                "Server", f"the new name would be read as another number: {stem}{video.suffix}", "Ask the person to give the file a simple name first"
            )
        target = video.parent if own and own.season == item.season else shelf.folder(item.season)
        for path in [video, *companions(video, around)]:
            state = path.stat()
            # What lies in a folder of its own, "Subs", stays in such a folder.
            new = target / path.parent.relative_to(video.parent) / (stem + path.name[len(video.stem) :])
            in_utf8(path, new)
            moves.append({"from": str(path), "to": str(new), "size": state.st_size, "time": state.st_mtime_ns, "id": state.st_ino, "video": str(video)})
    moves = [m for m in moves if m["from"] != m["to"]]
    sources = [m["from"] for m in moves]
    if doubled := sorted({s for s in sources if sources.count(s) > 1}):
        raise ServiceError("Server", "a file would go to two places", "Ask the person", files=doubled)
    notes += check_numbers(shelf, wanted)
    check_names(moves)
    leaving = {Path(m["from"]) for m in moves}
    refuse_strangers([s for m in moves if m["from"] == m["video"] for s in strangers(Path(m["to"]), leaving, around)])
    named = {video for video, *_ in wanted}
    return moves, [p.name for p in shelf.videos if p not in named], notes


def check_numbers(shelf: Shelf, wanted: list[tuple[Path, int, int, int]]) -> list[str]:
    """One number, one file: names differ by titles and by quality, so the numbers in them are compared. Returns notes."""
    named = {video for video, *_ in wanted}
    busy, notes = [], []
    for place, (video, season, first, last) in enumerate(wanted):
        busy += [f"{video.name}: the number is taken by {other}" for other in shelf.holders(season, first, last) if other not in named]
        for other, *theirs in wanted[:place]:
            if not Numbers(*theirs, 0, 0).meets(season, first, last):
                continue
            pair = shelf.known.get(video), shelf.known.get(other)
            if all(pair) and pair[0][:3] == pair[1][:3] and theirs == [season, first, last]:
                notes.append(f"{video.name} and {other.name} were two files of one episode and stay so")
            else:
                busy.append(f"{video.name}: gets the same number as {other.name}")
    if busy:
        raise ServiceError(
            "Server",
            "some numbers are not free, nothing was done",
            "A file that is in the way has to be in items too, with its own number in Plex, or the person decides what to do with it",
            conflicts=busy,
        )
    return notes


def check_names(moves: list[dict[str, Any]]) -> None:
    folded = [m["to"].casefold() for m in moves]
    # Some file systems do not tell "a" from "A".
    twice = sorted({m["to"] for m in moves if folded.count(m["to"].casefold()) > 1})
    leaving = [Path(m["from"]) for m in moves]
    taken = sorted(
        m["to"] for m in moves
        if os.path.lexists(new := Path(m["to"])) and not (new.exists() and any(new.samefile(old) for old in leaving))
    )  # fmt: skip
    if twice or taken:
        raise ServiceError(
            "Server", "some names are not free, nothing was done", "Two files must not get one name, the person decides",
            named_twice=twice, already_there=taken,
        )  # fmt: skip
    closed_folders({existing(Path(m["to"]).parent) for m in moves} | {p.parent for p in leaving})
