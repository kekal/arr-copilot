"""Which files of a torrent to download. The person names episodes, the agent files, and separate tracks follow the video."""

from pathlib import PurePosixPath

from .errors import ServiceError
from .torrent import AUDIO, SUBTITLES, VIDEO


def kind(name: str, suffixes: set[str]) -> bool:
    return PurePosixPath(name).suffix.lower() in suffixes


def find_files(names: list[str], asked: list[str]) -> set[int]:
    """Positions of the asked files. A name may come with the folder of the torrent or without it."""
    found: set[int] = set()
    wrong = []
    for wanted in dict.fromkeys(asked):
        same = [i for i, name in enumerate(names) if name == wanted] or [
            i for i, name in enumerate(names) if name.endswith(f"/{wanted}") or wanted.endswith(f"/{name}")
        ]
        if len(same) == 1:
            found.add(same[0])
        else:
            wrong.append(wanted)
    if wrong:
        raise ServiceError(
            "Server",
            "no single file with such a name: " + ", ".join(wrong[:5]),
            "Take the names word for word from files of release_details or of downloads with hash",
            files=[name for name in names if kind(name, VIDEO)][:50],
        )
    return found


def tracks_of(names: list[str]) -> dict[int, int]:
    """The video of every separate track that has one: "01.mka" and "01.rus.ass" belong to "01.mkv", not "010.ass"."""
    stems = {i: PurePosixPath(name).stem.lower() for i, name in enumerate(names) if kind(name, VIDEO)}
    result = {}
    for i, name in enumerate(names):
        if not kind(name, AUDIO | SUBTITLES):
            continue
        track = PurePosixPath(name).name.lower()
        own = [v for v, stem in stems.items() if track.startswith(stem) and not track[len(stem) :][:1].isalnum()]
        if own:
            result[i] = max(own, key=lambda v: len(stems[v]))
    return result


def with_tracks(names: list[str], chosen: set[int]) -> set[int]:
    return chosen | {track for track, video in tracks_of(names).items() if video in chosen}


def all_but(names: list[str], asked: list[str]) -> set[int]:
    """What to switch off to leave only these files: other videos and their tracks. Common files stay."""
    chosen = with_tracks(names, find_files(names, asked))
    others = {i for i, name in enumerate(names) if kind(name, VIDEO)} - chosen
    return with_tracks(names, others) - chosen
