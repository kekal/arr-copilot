"""One fixed look for releases: a row of the table with everything that can be read without understanding the text."""

import re
from pathlib import PurePosixPath
from statistics import median

from .cards import ranges
from .compact import plural

FORMATS = (
    ("H.265", re.compile(r"(?i)\b[xh][. ]?265\b|\bhevc\b")),
    ("H.264", re.compile(r"(?i)\b[xh][. ]?264\b|\bavc\b")),
    ("AV1", re.compile(r"(?i)\bav1\b")),
    ("XviD", re.compile(r"(?i)\b(xvid|divx)\b")),
)
RESOLUTION = re.compile(
    r"(?i)\b(2160|1440|1080|720|576|540|480|360)[pi]\b|\b(?:3840|2560|1920|1280|1024|854|848|720|640)\s?[x\u0445\u00d7]\s?(\d{3,4})\b"
)
# "WEB-DL 1080 H.265": some titles leave the letter out.
BARE_HEIGHT = re.compile(r"\b(2160|1080|720)\b")
ULTRA_HD = re.compile(r"(?i)\b(4k|uhd)\b")
# A release for hardware players: XviD in AVI, usually 704x396. Counts only when nothing states the real values.
HARDWARE_PLAYERS = re.compile(r"(?i)\bhwp\b")
HEIGHTS = (2160, 1440, 1080, 720, 576, 540, 480, 360)
# RUS(int) is a track inside the video, RUS(ext) a file next to it.
INSIDE, OUTSIDE = re.compile(r"(?i)\(int\b"), re.compile(r"(?i)\(ext\b")
# "RAW" or "JAP+Sub" alone: the only sound is the original one.
ORIGINAL_ONLY, TRANSLATED = re.compile(r"(?i)\braw\b|\bjap\+sub"), re.compile(r"(?i)\b(rus?|ukr?|mvo|dvo|avo|vo|dub)\b")
# Every row has the same columns: a missing cell would shift the table.
UNKNOWN, FOR_AGENT = "not stated", "fill in"
# Numbers in the name of a file that are not the number of an episode.
NOISE = re.compile(
    r"(?i)\b\d{3,4}[pi]\b|\b\d{3,4}x\d{3,4}\b|\b[xh][. ]?26[45]\b|\b(8|10)[- ]?bits?\b|\b[257]\.[01]\b|\b(19|20)\d\d\b|\b[0-9a-f]{8}\b"
)
# "v2" and "Studio3" are not episodes, "E05" and "ep 5" are.
NUMBER = re.compile(r"(?i)(?<![a-z\d])(?:episode|ep?)?\s?(\d+)(?!\d)")
SEASON_EPISODE = re.compile(r"(?i)s(\d{1,2})[ ._-]*ep?[ ._-]*(\d{1,4})")
RANGE_IN_TITLE = re.compile(r"(?<![\d.])(\d{1,4})\s*[-\u2013]\s*(\d{1,4})(?![\d.pi])")


def video_format(*texts: str) -> str | None:
    """The first text that names a format decides: the title and the files are worth more than the description."""
    for text in texts:
        for name, pattern in FORMATS:
            if pattern.search(text):
                return name
    return None


def height(*texts: str) -> int | None:
    for text in texts:
        if match := RESOLUTION.search(text):
            lines = int(match[1] or match[2])
            # A film of 1920x800 is still 1080p: take the nearest usual height that is not lower.
            return min((h for h in HEIGHTS if h >= lines), default=lines)
        if ULTRA_HD.search(text):
            return 2160
        if match := BARE_HEIGHT.search(text):
            return int(match[1])
    return None


def main_files(files: list[dict]) -> list[dict]:
    """Without samples, openings and other short extras."""
    if not files:
        return []
    usual = median(f["size_bytes"] for f in files)
    return [f for f in files if f["size_bytes"] >= usual / 4]


def numbers_of(files: list[dict]) -> dict[str, tuple[int | None, int]]:
    """The season, if it is written, and the number of the episode by the name of every file; empty when unclear."""
    files = main_files(files)
    names = [PurePosixPath(f["name"]).stem for f in files]
    pairs = [SEASON_EPISODE.search(name) for name in names]
    if names and all(pairs):
        return {f["name"]: (int(pair[1]), int(pair[2])) for f, pair in zip(files, pairs, strict=True)}
    numbers = [[int(n) for n in NUMBER.findall(NOISE.sub(" ", name.replace("_", " ")))] for name in names]
    if len(names) > 1 and len({len(row) for row in numbers}) == 1:
        # The number of the episode is the one that differs in every name.
        for column in zip(*numbers, strict=True):
            if len(set(column)) == len(column):
                return {f["name"]: (None, n) for f, n in zip(files, column, strict=True)}
    if len(names) == 1 and len(numbers[0]) == 1:
        return {files[0]["name"]: (None, numbers[0][0])}
    return {}


def episodes(files: list[dict]) -> tuple[str | None, int]:
    """The numbers of the episodes by the names of the files, and how many files there are."""
    seasons: dict[int | None, set[int]] = {}
    for season, number in numbers_of(files).values():
        seasons.setdefault(season, set()).add(number)
    found = [(f"S{s}: " if s is not None else "") + ranges(sorted(n)) for s, n in sorted(seasons.items(), key=lambda i: i[0] or 0)]
    return "; ".join(found) or None, len(main_files(files))


def episodes_in_title(title: str) -> tuple[str | None, int]:
    """For a magnet link: the longest range written in the title."""
    found = [(int(a), int(b)) for a, b in RANGE_IN_TITLE.findall(title) if 0 < int(a) < int(b) < 2000 and int(b) < 1900]
    if not found:
        return None, 0
    first, last = max(found, key=lambda r: r[1] - r[0])
    return f"{first}-{last}", last - first + 1


def sound_inside(title: str, files_known: bool, separate_sound: bool) -> bool | None:
    """Whether the translation is inside the video; None when nothing tells."""
    if INSIDE.search(title):
        return True
    if separate_sound or OUTSIDE.search(title) or (ORIGINAL_ONLY.search(title) and not TRANSLATED.search(title)):
        return False
    return True if files_known else None


def without_empty(columns: list[dict[str, str]]) -> list[dict[str, str]]:
    """Drop a column that says nothing in every row; one known cell keeps it for all."""
    known = {name for cells in columns for name, value in cells.items() if value != UNKNOWN}
    return [{name: value for name, value in cells.items() if name in known} for cells in columns]


def row(release: dict, answer: dict) -> dict:
    """`release` is what the search gave, `answer` the files and the description. The rest is for the agent."""
    title, files = release["title"], answer.get("files") or []
    texts = (title, " ".join(f["name"] for f in files), answer.get("description") or "", release.get("quality") or "")
    video, lines = video_format(*texts), height(*texts)
    if HARDWARE_PLAYERS.search(title):
        video, lines = video or "XviD", lines or 480
    numbers, count = episodes(files) if files else episodes_in_title(title)
    if files and not numbers:
        numbers = plural(count, "file")
    elif numbers and not files:
        numbers += ", not verified"
    separate = any(t["kind"] == "audio" for t in answer.get("separate_tracks") or [])
    tracker, page = release["tracker"], release.get("page")
    link = page if page and page.startswith(("http://", "https://")) and not re.search(r"[\s()<>|]", page) else None
    return {
        "columns": {
            "Tracker": f"[{tracker}]({link})" if link else tracker,
            "Format": video or UNKNOWN,
            "Resolution": f"{lines}p" if lines else UNKNOWN,
            "Size": answer.get("size") or release.get("size") or UNKNOWN,
            "Seeders": UNKNOWN if release.get("seeders") is None else str(release["seeders"]),
            "Episodes": numbers or UNKNOWN,
            "Translation": FOR_AGENT,
            "Subtitles": FOR_AGENT,
        },
        "sound_inside": sound_inside(title, bool(files), separate),
        "_order": (
            0 if (lines or 0) >= 1080 else 1,
            {"H.265": 0, "H.264": 1}.get(video, 2),
            {True: 0, None: 1, False: 2}[sound_inside(title, bool(files), separate)],
            -count,
            -(release.get("seeders") or 0),
        ),
    }
