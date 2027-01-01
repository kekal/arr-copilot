"""What the server remembers of a series: whether its episodes follow the order of Plex, and the last rearrangement.

A record is written before the first file gets a new name, so after a stop in the middle, a loss of power for example, it
tells where every file was. Everything else about an order is worked out anew from Plex, Sonarr and the disk.
"""

import json
import os
import time
from pathlib import Path
from typing import Any, NamedTuple

from .errors import ServiceError
from .files import rename
from .library import Neighbours, companions, make_folder, new_folders, numbers, settle
from .selection import kind
from .torrent import VIDEO

FIELDS = {"tvdb_id", "series", "by_plex", "work"}
WORK_FIELDS = {"state", "home", "moves", "made", "files", "before"}


class Orders:
    """One small file for a series, by its id in TheTVDB: the id in Sonarr changes when the series is added anew."""

    def __init__(self, state_folder: str):
        self._folder = Path(state_folder) / "orders" if state_folder else None

    def path(self, tvdb_id: int) -> Path:
        if self._folder is None:
            raise ServiceError("Server", "has no folder to remember the order of episodes", "The person sets STATE_FOLDER")
        return self._folder / f"{tvdb_id}.json"

    def get(self, series: dict) -> dict:
        empty = {"tvdb_id": series["tvdbId"], "series": series["title"], "by_plex": False, "work": None}
        return empty if self._folder is None else read(self.path(series["tvdbId"])) or empty

    def every(self) -> list[dict]:
        if self._folder is None or not self._folder.is_dir():
            return []
        return [record for path in sorted(self._folder.glob("*.json")) if (record := read(path))]

    def by_plex(self) -> set[int]:
        """Ids of TheTVDB of the series with the order of Plex. A memory that cannot be read is told about by gate.look."""
        try:
            return {record["tvdb_id"] for record in self.every() if record["by_plex"]}
        except ServiceError:
            return set()

    def put(self, record: dict) -> None:
        path = self.path(record["tvdb_id"])
        if record["by_plex"] or record["work"]:
            write(path, record)
        else:
            path.unlink(missing_ok=True)


def write(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_suffix(".new")
    with fresh.open("w", encoding="utf-8") as file:
        json.dump(record, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    fresh.replace(path)
    # The record has to be on the disk before the first file gets a hidden name.
    place = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(place)
    finally:
        os.close(place)


def read(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text("utf-8"))
        if not record.keys() >= FIELDS or (record["work"] and not record["work"].keys() >= WORK_FIELDS):
            raise ValueError("something is missing")
        return record
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError) as error:
        # Files may be hidden, and only this record knows them.
        raise ServiceError(
            "Server", f"cannot read what it remembers of a series, {path}: {type(error).__name__}",
            "Tell the person, nothing is done in the library until it is settled",
        ) from error  # fmt: skip


# A rearrangement: every file goes to its new name through a hidden one, so two files can change their numbers


def begin(record: dict, home: Path, moves: list[dict[str, Any]], token: str) -> dict:
    """The record of a new rearrangement. The finished one before it stays inside until this one has ended too."""
    for number, move in enumerate(moves):
        move["over"] = str(Path(move["to"]).parent / f".media-agent-{token}-{number}")
    earlier = record["work"] and settled(record["work"])
    return record | {
        "work": {
            "state": "started", "time": time.time(), "home": str(home), "moves": moves, "before": record["by_plex"],
            "made": new_folders([m["to"] for m in moves]), "files": files_of(home), "earlier": earlier,
        }
    }  # fmt: skip


def files_of(home: Path) -> list[str]:
    return sorted(str(p) for p in home.rglob("*") if p.is_file() and not p.name.startswith("."))


def carry_out(work: dict) -> None:
    for move in work["moves"]:
        first_step(move)
    for move in work["moves"]:
        rename(move["over"], move["to"])
    settle({str(Path(m[key]).parent) for m in work["moves"] for key in ("from", "to")})


def first_step(move: dict[str, Any]) -> None:
    old, over = Path(move["from"]), Path(move["over"])
    if not same(old, move):
        raise OSError(0, f"{old.name} has changed since the plan")
    make_folder(over.parent)
    rename(old, over)


def finished(record: dict) -> dict:
    """The record after a rearrangement. Two of them in a row become one: the way back leads to the order before Plex."""
    work = record["work"]
    earlier = work["earlier"]
    if earlier and work["before"]:
        origins = {m["to"]: m for m in earlier["moves"]}
        stayed = {*earlier["files"]} - {m["from"] for m in earlier["moves"]}
        moves = []
        for move in work["moves"]:
            if origin := origins.pop(move["from"], None):
                moves.append(move | {"from": origin["from"]})
            elif move["from"] in stayed:
                moves.append(move)
            # A file that came after Plex had its order never had another number.
        work = work | {
            "moves": [m for m in [*moves, *origins.values()] if m["from"] != m["to"]],
            "made": list(dict.fromkeys([*earlier["made"], *work["made"]])),
            "files": earlier["files"],
            "before": earlier["before"],
        }
    return record | {"by_plex": True, "work": work | {"state": "done", "earlier": None}}


def replaced(record: dict, pairs: list[tuple[str, str, str]]) -> dict:
    """The record for copy_episodes, which puts other files in the place of some: the undo gives the new ones the old numbers.

    Every pair is the old file, the new one, and where the new one is now. After a stop the same pairs come again.
    """
    work = settled(record["work"])
    moves, files, known = list(work["moves"]), {*work["files"]}, set()
    lost = list(work.get("lost", []))
    for old, new, now_at in pairs:
        video = Path(new)
        own, now = numbers(Path(old).stem), numbers(video.stem)
        # Other episodes inside than before: nobody knows their old numbers, the file counts as one that came later.
        heir = bool(own and now and own[:3] == now[:3]) and new not in known
        move = next((m for m in moves if m["to"] == old), None)
        if move is None and new not in known and (now_at != new or heir):
            move = next((m for m in moves if m["to"] == new), None)
        if move:
            moves = [m for m in moves if m["video"] != move["video"]]
            files.discard(move["from"])
            before = numbers(Path(move["from"]).stem)
            if not (heir and before):
                # Nobody takes its old number over, but the file itself may still stay, see settled.
                lost.append(move)
            else:
                name = video.stem[: now.start] + Path(move["from"]).stem[before.start : before.end] + video.stem[now.end :] + video.suffix
                origin, state = str(Path(move["from"]).parent / name), Path(now_at).stat()
                was = {key: move[key] for key in ("from", "to", "video", "size", "time", "id")}
                moves.append(
                    move | {"was": was, "from": origin, "to": new, "video": origin, "size": state.st_size, "time": state.st_mtime_ns, "id": state.st_ino}
                )
                files.add(origin)
                known.add(new)
        elif old in files or new in files:
            # The old name stays known too: the replacement may never be finished.
            if heir:
                files.add(new)
                known.add(new)
    return record | {"work": work | {"moves": moves, "files": sorted(files), "lost": lost}}


def settled(work: dict) -> dict:
    """A replacement that was cut short and never finished: an old file that is still there keeps its way back, also beside the new one."""
    moves = []
    for move in work["moves"]:
        if (was := move.get("was")) and same(Path(was["to"]), was):
            move = {key: value for key, value in move.items() if key != "was"}
            if same(Path(move["to"]), move):
                moves.append(move)
            move = move | was | {"over": f"{move['over']}-old"}
        moves.append(move)
    stayed = [move for move in work.get("lost", []) if same(Path(move["to"]), move)]
    return work | {"moves": [*moves, *stayed], "lost": [move for move in work.get("lost", []) if move not in stayed]}


def same(path: Path, move: dict[str, Any]) -> bool:
    """Whether this is the very file of the plan: a new name changes neither its number on the disk nor the size and time."""
    try:
        state = path.stat()
    except FileNotFoundError:
        return False
    return (state.st_ino, state.st_size, state.st_mtime_ns) == (move["id"], move["size"], move["time"])


class Found(NamedTuple):
    """Where the files of a rearrangement are now, by their numbers in the record."""

    places: dict[int, Path]
    changed: list[str]
    # Descriptions, subtitles or tracks that somebody has deleted: there is nothing to put back.
    gone: list[str]


def find(work: dict) -> Found:
    found = Found({}, [], [])
    at_home = {m["from"] for m in work["moves"] if same(Path(m["from"]), m)}
    # A person may have given another name to a folder while its files were hidden. These names exist only once.
    hidden: dict[str, Path] | None = None
    for number, move in enumerate(work["moves"]):
        old, over, new = Path(move["from"]), Path(move["over"]), Path(move["to"])
        if os.path.lexists(over):
            # Nobody else has seen it under this name.
            found.places[number] = over
        elif str(old) in at_home:
            continue
        elif same(new, move):
            found.places[number] = new
        elif not kind(new.name, VIDEO) and old.is_file() != (new.is_file() and str(new) not in at_home):
            # A description or subtitles may have been written anew since, and they still go with their video.
            if not old.is_file():
                found.places[number] = new
        else:
            if hidden is None:
                hidden = {p.name: p for p in Path(work["home"]).rglob(".media-agent-*")}
            if over.name in hidden:
                found.places[number] = hidden[over.name]
                continue
            if not kind(new.name, VIDEO) and not os.path.lexists(old) and (str(new) in at_home or not os.path.lexists(new)):
                found.gone.append(str(new))
                continue
            found.changed.append(f"{new if new.exists() and not old.exists() else old}: it is not there or is not the same file any more")
    return found


def in_place(work: dict) -> bool:
    """Everything has its new name, only the last line of the record is missing."""
    return all(not os.path.lexists(m["over"]) and same(Path(m["to"]), m) for m in work["moves"])


def restore(orders: Orders, record: dict) -> dict[str, list[str]]:
    """The way back. Returns only what is not as it was; the record stays while a file is hidden."""
    work = record["work"]
    left = undo_whole(orders, record) if work["state"] == "done" else bring_back(orders, record)
    for path in reversed(work["made"]):
        try:
            os.rmdir(path)
        except OSError:
            pass  # Something else lives there now, or it was never made.
    settle({str(Path(m[key]).parent) for m in work["moves"] for key in ("from", "to")})
    if not left.get("hidden"):
        orders.put(record | {"by_plex": work["before"], "work": work["earlier"]})
    return {key: value for key, value in left.items() if value}


def with_later_tracks(work: dict) -> dict:
    """Sound and subtitles that came beside a video after the rearrangement go back with it.

    Left where they are, they would have the number of another episode, and its video would get this sound.
    """
    known = {m["to"] for m in work["moves"]}
    more = []
    around = Neighbours()
    for move in work["moves"]:
        video, old = Path(move["to"]), Path(move["from"])
        if not kind(video.name, VIDEO) or not same(video, move):
            continue
        for path in companions(video, around):
            if str(path) not in known:
                state = path.stat()
                name = old.stem + path.name[len(video.stem) :]
                more.append(
                    {
                        "from": str(old.parent / path.parent.relative_to(video.parent) / name), "to": str(path),
                        "over": f"{path.parent / Path(move['over']).name}-{len(more)}",
                        "size": state.st_size, "time": state.st_mtime_ns, "id": state.st_ino, "video": move["video"],
                    }
                )  # fmt: skip
    return work | {"moves": [*work["moves"], *more]}


def undo_whole(orders: Orders, record: dict) -> dict[str, list[str]]:
    """A finished rearrangement goes back as a whole or not at all: that is checked before the first change."""
    work = with_later_tracks(settled(record["work"]))
    moves = work["moves"]
    places, changed, gone = find(work)
    leaving = {*places.values()}
    taken = [m["from"] for n, m in enumerate(moves) if n in places and os.path.lexists(m["from"]) and Path(m["from"]) not in leaving]
    if changed or taken:
        raise ServiceError(
            "Server",
            "not everything can be put back, nothing was changed by this undo",
            "Tell the person which files have taken the old names, they decide what to do with them"
            if taken
            else "The rearrangement cannot be undone as a whole any more. Tell the person what has changed; names tells which numbers the "
            "files had. If they want, give the files the old numbers with a new plan and then call mark_plex_order with by_plex=false",
            changed=changed,
            names_taken=taken,
            names=[{"now": m["to"], "was": m["from"]} for m in moves],
        )
    orders.put(record | {"work": work | {"state": "undoing"}})
    done: list[tuple[Path, Path]] = []

    def move_to(place: Path, target: Path) -> None:
        if place != target:
            rename(place, target)
            done.append((target, place))

    try:
        for number, place in places.items():
            move_to(place, Path(moves[number]["over"]))
        for number in places:
            old = Path(moves[number]["from"])
            make_folder(old.parent)
            move_to(Path(moves[number]["over"]), old)
    except OSError:
        # Back to where this undo has found them: the rearrangement stays.
        for place, earlier in reversed(done):
            rename(place, earlier)
        orders.put(record)
        raise
    return {"gone": gone}


def bring_back(orders: Orders, record: dict) -> dict[str, list[str]]:
    """After a stop in the middle files are hidden. A video comes back together with its tracks, and one that cannot does not hold
    the others."""
    work = record["work"]
    moves = work["moves"]
    places, changed, gone = find(work)
    hidden = []
    if work["state"] != "undoing":
        try:
            orders.put(record | {"work": work | {"state": "undoing"}})
        except OSError:
            pass  # A full disk may be the reason of all this, and the record that is there will do.
    groups: dict[str, list[int]] = {}
    for number, place in places.items():
        over = Path(moves[number]["over"])
        try:
            if place != over:
                make_folder(over.parent)
                rename(place, over)
            groups.setdefault(moves[number]["video"], []).append(number)
        except OSError as error:
            hidden.append(f"{place}: it was {moves[number]['from']} and could not be moved back: {error.strerror}")

    def taken(numbers: list[int], key: str) -> list[str]:
        return [moves[n][key] for n in numbers if os.path.lexists(moves[n][key])]

    # First all whose old names are free, only then those that have to go somewhere else.
    blocked = {video: names for video, numbers in groups.items() if (names := taken(numbers, "from"))}
    for video in sorted(groups, key=lambda v: v in blocked):
        numbers = groups[video]
        if video in blocked and (busy := taken(numbers, "to")):
            hidden += [
                f"{moves[n]['over']}: it was {moves[n]['from']}, and neither the old nor the new names are free: {', '.join([*blocked[video], *busy])}"
                for n in numbers
            ]
            continue
        key = "to" if video in blocked else "from"
        for number in numbers:
            over, target = Path(moves[number]["over"]), Path(moves[number][key])
            try:
                make_folder(target.parent)
                rename(over, target)
                if key == "to":
                    changed.append(
                        f"{target}: the old name {', '.join(blocked[video])} is taken by another file, so it stayed under the new one"
                    )
            except OSError as error:
                hidden.append(f"{over}: it was {moves[number]['from']} and could not get the name {target}: {error.strerror}")
    return {"changed": changed, "gone": gone, "hidden": hidden}
