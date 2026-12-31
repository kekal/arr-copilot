"""Invented releases with chaotic names. The files are random bytes, nothing is downloaded from the network."""

import hashlib
import random
from dataclasses import dataclass, field
from pathlib import Path

from bencode2 import bencode

PIECE = 65536
# Two seconds of a real video and a real sound track for ffmpeg; all other files are noise.
MEDIA = {f"Joined/{path.name}": path for path in (Path(__file__).parent / "media").iterdir()}


def content(name: str, size: int) -> bytes:
    """The same name and size always give the same bytes, so torrents may share files."""
    if name in MEDIA:
        return MEDIA[name].read_bytes()
    return random.Random(f"{name}:{size}").randbytes(size)


def size_of(key: str) -> int:
    return 200_000 + int(hashlib.sha256(key.encode()).hexdigest(), 16) % 300_000


def episodes(pattern: str, numbers: range, key: str) -> list[tuple[str, int]]:
    return [(pattern.format(n), size_of(f"{key}:{n}")) for n in numbers]


@dataclass
class Topic:
    id: int
    title: str
    folder: str
    files: list[tuple[str, int]]
    search: str  # Lower-case words by which the topic is found.
    where: str = "torznab"  # torznab, jackett
    category: int = 5000
    seeders: int = 7
    page: str = "normal"  # normal, login, slow, missing, robots, redirect, external
    link: str = "torrent"  # torrent, magnet, v2, broken
    comment: bool = True
    updated: list[tuple[str, int]] = field(default_factory=list)


# Titles in Russian, as trackers write them: "Dark" and "Cowboy Bebop". The escapes keep this file in English.
RUSSIAN_DARK = "\u0422\u044c\u043c\u0430"
RUSSIAN_BEBOP = "\u041a\u043e\u0432\u0431\u043e\u0439 \u0411\u0438\u0431\u043e\u043f"
# "Made-up name": a translation that only the guide of the stand knows.
MADE_UP = "\u041f\u0440\u0438\u0434\u0443\u043c\u0430\u043d\u043d\u043e\u0435 \u0438\u043c\u044f"
DARK = f"dark {RUSSIAN_DARK.lower()}"
BEBOP = f"cowboy bebop {RUSSIAN_BEBOP.lower()}"

TOPICS = [
    # The topic that grows: first four episodes, then a fifth under the same address.
    Topic(
        101, f"{RUSSIAN_DARK} / Dark / Part: 1 / Pieces: 1-4 of 10 (Baran bo Odar) [2017, WEB-DL 1080p] MVO (Studio A)",
        "Gloom.Chaos", episodes("{:02d} chapter.mkv", range(1, 5), "dark1"), DARK, seeders=45,
        updated=episodes("{:02d} chapter.mkv", range(1, 6), "dark1"),
    ),
    # The second season under a name of its own, without the digit 2.
    Topic(
        102, "Secrets of Winden (all pieces) WEBRip Studio B", "Secrets of Winden",
        episodes("winden_{:02d}.mkv", range(1, 9), "dark2") + [("subs/rus.srt", 900), ("sound/rus.ac3", 5000)], DARK,
    ),
    Topic(103, "Dark S01 1080p magnet only", "Dark magnet", [("x.mkv", 1000)], DARK, link="magnet", seeders=0),
    Topic(104, "Dark Matter S01E01 720p HDTV x264-NOPE", "Dark.Matter", [("dm.mkv", 250_000)], DARK),
    # Used by the test of an expired result: the title changes between two searches.
    Topic(105, "Dark S03E01 1080p WEB-DL x264-STALE", "Dark.S03E01.STALE", [("stale.mkv", 260_000)], DARK),
    Topic(106, "Dark S03E02 1080p WEB-DL x264-KEEP", "Dark.S03E02.KEEP", [("keep.mkv", 270_000)], DARK),
    Topic(
        107, "Dark S02E01-E03 1080p WEB-DL x264-PACK", "Dark.S02.PACK",
        episodes("pack {:02d}.mkv", range(1, 4), "pack"), DARK,
    ),
    Topic(
        108, "Dark S02E06-E08 1080p WEB-DL x264-SLICE", "Dark.S02.SLICE",
        episodes("slice {:02d}.mkv", range(6, 9), "slice"), DARK,
    ),
    # The title names one episode, the release has three: without renaming all files get the name of the release.
    Topic(
        203, "Cowboy Bebop S01E14 1080p WEB-DL x264-FINALE", "Finale", episodes("finale {:02d}.mkv", range(14, 17), "bebop end"),
        BEBOP, category=5070,
    ),
    # More than ten records in the queue and in the history.
    Topic(
        202, f"[Studio D] {RUSSIAN_BEBOP} whole [DVDRip]", "Cowboy.Bebop.S01.DVDRip",
        episodes("whole {:02d}.mkv", range(1, 27), "bebop all"), BEBOP, category=5070,
    ),
    Topic(
        201, f"[Studio C] {RUSSIAN_BEBOP} / Cowboy Bebop [TV] [01-05 of 26] [BDRip 1080p]", "Cowpoke",
        episodes("Cowpoke Show - {:02d}.mkv", range(1, 6), "bebop"), BEBOP, category=5070,
    ),
    Topic(
        301, f"{RUSSIAN_DARK} (Dark) the third one, whole", "The third one",
        episodes("s3 piece {:d}.mkv", range(1, 4), "dark3"), DARK, where="jackett",
    ),
    Topic(302, f"{RUSSIAN_DARK} / only a magnet", "Magnet", [("m.mkv", 1000)], DARK, where="jackett", link="magnet"),
    Topic(303, f"{RUSSIAN_DARK} / closed topic", "Closed", [("z.mkv", 230_000)], DARK, where="jackett", page="login"),
    Topic(304, f"{RUSSIAN_DARK} / slow topic", "Slow", [("slow.mkv", 240_000)], DARK, where="jackett", page="slow"),
    Topic(305, f"{RUSSIAN_DARK} / soundtrack", "Music", [("01.mp3", 9000), ("02.mp3", 9100)], DARK, where="jackett", category=3000),
    Topic(306, f"{RUSSIAN_DARK} / torrent of version two", "V2", [("v2.mkv", 210_000)], DARK, where="jackett", link="v2"),
    Topic(307, f"{RUSSIAN_DARK} / redirect inside", "Redirect", [("r.mkv", 220_000)], DARK, where="jackett", page="redirect"),
    Topic(308, f"{RUSSIAN_DARK} / broken torrent", "Broken", [("b.mkv", 220_000)], DARK, where="jackett", link="broken", page="missing"),
    Topic(309, f"{RUSSIAN_DARK} / robot check", "Robot", [("robot.mkv", 215_000)], DARK, where="jackett", page="robots"),
    # A usual way: the translation lies beside the video in a folder of the studio.
    Topic(
        310, "Apart [E9-10 of 10] [RUS(ext), JAP+Sub] [WEB-DL 1080p]", "Apart [WEB-DL 1080p]",
        episodes("Apart - {:02d} [AVC].mkv", range(9, 11), "ext")
        + [(f"RUS Sound [Studio E]/Apart - {n:02d} [AVC].D.mka", 7000 + n) for n in (9, 10)]
        + [(f"RUS Sound [Studio E]/signs/Apart - {n:02d} [AVC].signs.ass", 700 + n) for n in (9, 10)]
        + [("RUS Sound [Studio E]/bonus.mka", 6000)],
        "apart", where="jackett",
    ),
    Topic(
        312, "Joined [E10 of 10] [RUS(ext), JAP+Sub] [WEB-DL 1080p]", "Joined",
        [(path.name, path.stat().st_size) for path in sorted(MEDIA.values())], "joined", where="jackett",
    ),
    # An episode that TheTVDB does not have.
    Topic(
        313, "Orphan [E8 of 8] [RUS(ext)] [WEB-DL 1080p]", "Orphan",
        [("Orphan - 08.mkv", 90_000), ("Sound/Orphan - 08.mka", 7000)], "orphan", where="jackett",
    ),
    # Only a part of these is downloaded at first. Whole pieces: a missing file must not spoil its neighbour.
    Topic(
        311, "Portion [E6-8 of 10] [RUS(ext), JAP+Sub] [WEB-DL 1080p]", "Portion",
        [(f"Portion - {n:02d}.mkv", n * PIECE) for n in range(6, 9)]
        + [(f"Sound/Portion - {n:02d}.mka", 7000 + n) for n in range(6, 9)] + [("cover.jpg", 500)],
        "portion", where="jackett",
    ),
]  # fmt: skip


def torrent(topic: Topic, files: list[tuple[str, int]], page_url: str) -> tuple[bytes, str]:
    data = b"".join(content(f"{topic.folder}/{name}", size) for name, size in files)
    info = {
        b"files": [{b"length": size, b"path": [p.encode() for p in name.split("/")]} for name, size in files],
        b"name": topic.folder.encode(),
        b"piece length": PIECE,
        b"pieces": b"".join(hashlib.sha1(data[i : i + PIECE]).digest() for i in range(0, len(data), PIECE)),
        b"private": 1,
    }
    root = {b"info": info}
    if topic.comment:
        root[b"comment"] = page_url.encode()
    return bencode(root), hashlib.sha1(bencode(info)).hexdigest()


def torrent_v2(topic: Topic) -> bytes:
    name, size = topic.files[0]
    tree = {name.encode(): {b"": {b"length": size, b"pieces root": hashlib.sha256(name.encode()).digest()}}}
    return bencode({b"info": {b"file tree": tree, b"meta version": 2, b"name": name.encode(), b"piece length": PIECE}})
