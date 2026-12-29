"""Which files of a torrent to download. The person names episodes, the agent files, and separate tracks follow the video."""

from itertools import takewhile
from pathlib import PurePosixPath

from .errors import ServiceError
from .torrent import AUDIO, SUBTITLES, VIDEO


def kind(name: str, suffixes: set[str]) -> bool:
    return PurePosixPath(name).suffix.lower() in suffixes


def find_files(names: list[str], asked: list[str]) -> set[int]:
    """Positions of the asked files. A name may come with the folder of the torrent or without it."""
    tops = {name.partition("/")[0] if "/" in name else None for name in names}
    # Without the common folder "Release/01.mkv" is "01.mkv", and "Release/Extras/01.mkv" is not.
    inner = [name.partition("/")[2] for name in names] if len(tops) == 1 and None not in tops else names
    found: set[int] = set()
    wrong = []
    for wanted in dict.fromkeys(asked):
        same = (
            [i for i, name in enumerate(names) if name == wanted]
            or [i for i, name in enumerate(inner) if name == wanted]
            or [i for i, name in enumerate(names) if name.endswith(f"/{wanted}") or wanted.endswith(f"/{name}")]
        )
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


def belongs(track: str, stem: str) -> bool:
    """Both in lower case: "01.mka" and "01.rus.ass" belong to the video "01", "010.ass" does not."""
    return track.startswith(stem) and not track[len(stem) :][:1].isalnum()


def common_folders(one: str, other: str) -> int:
    pairs = zip(PurePosixPath(one).parent.parts, PurePosixPath(other).parent.parts, strict=False)
    return len(list(takewhile(lambda pair: pair[0] == pair[1], pairs)))


def tracks_of(names: list[str]) -> dict[int, set[int]]:
    """The video of every separate track that has one. Several, when nothing tells which of them is meant."""
    stems = {i: PurePosixPath(name).stem.lower() for i, name in enumerate(names) if kind(name, VIDEO)}
    result = {}
    for i, name in enumerate(names):
        if not kind(name, AUDIO | SUBTITLES):
            continue
        track = PurePosixPath(name).name.lower()
        # Seasons in folders often have files with the same names, then the folder decides.
        near = {v: (len(stem), common_folders(names[v], name)) for v, stem in stems.items() if belongs(track, stem)}
        if near:
            result[i] = {v for v, place in near.items() if place == max(near.values())}
    return result


def with_tracks(names: list[str], chosen: set[int]) -> set[int]:
    return chosen | {track for track, videos in tracks_of(names).items() if videos & chosen}


def all_but(names: list[str], asked: list[str]) -> set[int]:
    """What to switch off to leave only these files: other videos and their tracks. Common files stay."""
    chosen = with_tracks(names, find_files(names, asked))
    others = {i for i, name in enumerate(names) if kind(name, VIDEO)} - chosen
    return with_tracks(names, others) - chosen
