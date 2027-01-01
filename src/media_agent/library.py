"""Files of a series on the disk: the numbers in their names, what belongs to a video, where a season lives."""

import logging
import os
import re
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from .errors import ServiceError
from .media import closed
from .selection import belongs, kind
from .torrent import AUDIO, SUBTITLES, VIDEO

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
JOINING = 10 * 60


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


def walk(top: Path) -> Iterator[tuple[str, list[str], list[str]]]:
    """os.walk is silent about a folder it may not open, and its episodes would look missing."""

    def refuse(error: OSError) -> None:
        if isinstance(error, PermissionError):
            raise closed(str(error.filename)) from None

    return os.walk(top, onerror=refuse)


def videos_in(home: Path) -> list[Path]:
    """The videos of the series, without hidden folders and the service folders of a NAS: "@eaDir", "#recycle"."""
    found = []
    for place, folders, names in walk(home):
        folders[:] = [f for f in folders if f[0] not in ".@#"]
        found += [Path(place) / n for n in names if kind(n, VIDEO) and not n.startswith(".")]
    return sorted(found)


def widths(known: dict[Path, Numbers]) -> tuple[int, int]:
    """How many digits the library mostly writes: "S1E1" or "S01E01". Without a number below ten the other one tells, or two."""
    texts = [m for path in known if (m := NUMBER.search(path.stem))]
    usual = [Counter(len(m[group]) for m in texts if int(m[group]) < 10).most_common(1) for group in (1, 2)]
    season = usual[0][0][0] if usual[0] else None
    episode = usual[1][0][0] if usual[1] else None
    return season or 2, episode or season or 2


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


def some(names: list[str], most: int = 20) -> str:
    return "; ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def beside(video: Path) -> tuple[list[Path], list[Path]]:
    """The videos of the folder, and the other files in it and in inner folders without videos, such as "Subs"."""
    videos, others = [], []
    for place, folders, names in walk(video.parent):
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


def owner(name: str, stems: set[str]) -> str | None:
    """The longest of the names of videos this file goes with, all in lower case."""
    return next((name[:n] for n in range(len(name), 0, -1) if name[:n] in stems and belongs(name, name[:n])), None)


class Neighbours:
    """What lies beside the videos. Every folder is read once for a plan: some series keep hundreds of episodes in one."""

    def __init__(self) -> None:
        self._seen: dict[Path, tuple[list[Path], dict[str | None, list[Path]]]] = {}

    def of(self, video: Path) -> tuple[list[Path], dict[str | None, list[Path]]]:
        """The videos of the folder, and the other files by the video they go with, None for those without one."""
        if video.parent not in self._seen:
            videos, others = beside(video)
            stems = {p.stem.lower() for p in videos}
            owned: dict[str | None, list[Path]] = {}
            for path in others:
                owned.setdefault(owner(path.name.lower(), stems), []).append(path)
            self._seen[video.parent] = videos, owned
        return self._seen[video.parent]


def stray(video: Path, own: Numbers, around: Neighbours) -> list[str]:
    """Files with the number of this video that go with no video at all."""
    alone = around.of(video)[1].get(None, [])
    return [p.name for p in alone if (found := numbers(p.name)) and found.meets(own.season, own.first, own.last)]


def companions(video: Path, around: Neighbours) -> list[Path]:
    """Files with the name of the video: sound, subtitles, pictures. "S01E01.5.ass" belongs to "S01E01.5.mkv", not to "S01E01.mkv"."""
    videos, owned = around.of(video)
    own = owned.get(video.stem.lower(), [])
    if own and sum(p.stem.lower() == video.stem.lower() for p in videos) > 1:
        raise ServiceError(
            "Server", f"two videos have the name {video.stem}, and it is not clear whose the files beside them are", "Ask the person",
            files=[p.name for p in own],
        )  # fmt: skip
    return own


def strangers(new: Path, leaving: set[Path], around: Neighbours) -> list[str]:
    """Sound and subtitles without a video that already have the name a video is going to get: they are of another episode.

    Everything with the name of a video counts as its own, so its sound would be joined to the wrong one.
    """
    if not new.parent.is_dir():
        return []
    videos, owned = around.of(new)
    stem = new.stem.lower()
    named = [
        p for files in owned.values() for p in files
        if p not in leaving and belongs(p.name.lower(), stem) and kind(p.name, AUDIO | SUBTITLES)
    ]  # fmt: skip
    stems = {stem, *(p.stem.lower() for p in videos if p not in leaving)} if named else set()
    return [str(p) for p in named if owner(p.name.lower(), stems) == stem]


def refuse_strangers(found: list[str]) -> None:
    if found:
        raise ServiceError(
            "Server",
            "separate sound or subtitles without a video already have the name of an episode in the plan, nothing was done",
            "They seem to be of another episode, and their sound would get into the wrong video. Show them to the person, who decides: "
            "delete them, give them another name, or copy the video they belong to first",
            files=sorted(found),
        )


def separate_sound(home: Path) -> dict[Path, list[str]]:
    """Videos with sound in files of its own right beside them, the ones that join-audio.sh would join. Plex does not play it."""
    found: dict[Path, list[str]] = {}
    for place, folders, names in walk(home):
        folders[:] = [f for f in folders if f[0] not in ".@#"]
        videos = sorted((n for n in names if kind(n, VIDEO) and not n.startswith(".")), key=lambda n: len(Path(n).stem), reverse=True)
        for name in sorted(n for n in names if kind(n, AUDIO) and not n.startswith(".")):
            if owner := next((v for v in videos if name.startswith(f"{Path(v).stem}.")), None):
                found.setdefault(Path(place) / owner, []).append(name)
    return found


def script_at_work(home: Path) -> bool:
    """join-audio.sh also runs by itself after an import, and in the end it writes over the video."""
    for path in home.rglob(".join-audio.*"):
        try:
            # A file left from a stopped script does not grow any more.
            if time.time() - path.stat().st_mtime < JOINING:
                return True
        except FileNotFoundError:
            continue
    return False


class Shelf:
    """The library of one series as it is now, and the names that new files get in it."""

    def __init__(self, home: Path, title: str):
        self.home, self._title = home, title
        self.videos = videos_in(home)
        self.known = {path: found for path in self.videos if (found := numbers(path.stem))}
        self._zeros = widths(self.known)

    def unread(self) -> list[str]:
        """Names whose numbers cannot be read: nobody can say whether one of them is in the way."""
        return [p.name for p in self.videos if p not in self.known]

    def text(self, season: int, first: int, last: int) -> str:
        one, two = self._zeros
        return f"S{season:0{one}d}E{first:0{two}d}" + (f"-E{last:0{two}d}" if last > first else "")

    def stem(self, season: int, first: int, last: int) -> str:
        """A name for a file that has none of its own, like those of the neighbours."""
        model = next(iter(self.known), None)
        start = model.stem[: self.known[model].start] if model else FORBIDDEN.sub("", self._title).strip(" .") + " "
        return start + self.text(season, first, last)

    def folder(self, season: int) -> Path:
        return self.home / season_folder(self.known, self.videos, self.home, season)

    def holders(self, season: int, first: int, last: int) -> list[Path]:
        return [path for path, found in self.known.items() if found.meets(season, first, last)]


def existing(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


def closed_folders(folders: set[Path]) -> None:
    if closed := sorted(str(p) for p in folders if not os.access(p, os.W_OK | os.X_OK)):
        raise ServiceError(
            "Server", "is not allowed to write to the library", "The person sets FILES_USER, the owner of the files, see README.md",
            folders=closed[:5],
        )  # fmt: skip


def in_utf8(path: Path, target: Path) -> None:
    try:
        f"{path}{target}".encode()
    except UnicodeEncodeError:
        name = str(path).encode(errors="replace").decode()
        raise ServiceError("Server", f"a name is not written in UTF-8: {name}", "The person renames it by hand") from None


def new_folders(targets: list[str]) -> list[str]:
    """Folders that do not exist yet, the outer ones first."""
    found: dict[str, None] = {}
    for target in targets:
        missing = []
        path = Path(target).parent
        while not path.exists():
            missing.append(str(path))
            path = path.parent
        found |= dict.fromkeys(reversed(missing))
    return list(found)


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


def settle(folders: set[str]) -> None:
    """The new names have to be on the disk before anybody is told that they are."""
    for path in folders:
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
