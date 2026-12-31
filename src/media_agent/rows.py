"""One fixed look for releases: a row of the table with everything that can be read without understanding the text."""

import re
from collections import Counter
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
    r"(?i)\b(2160|1440|1080|720|576|540|480|360)[pi]\b|\b(3840|2560|1920|1440|1280|1024|854|848|720|640)\s?[x\u0445\u00d7]\s?(\d{3,4})\b"
)
# The width tells more than the height: 1920x800 and 1920x1088 are 1080p, 1280x960 is 720p.
BY_WIDTH = {3840: 2160, 2560: 1440, 1920: 1080, 1440: 1080, 1280: 720}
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
# One file may hold several: "S01E01E02", "S01E01-E03", "S01E01-03".
SEASON_EPISODE = re.compile(
    r"(?i)s(\d{1,2})[ ._-]*ep?[ ._-]*(\d{1,4})((?:[ ._]*-?[ ._]*ep?\d{1,4}|-\d{1,3}(?![\da-z]|\.\d\b))*)"
)
# "2x05", but not "704x396", not "1x02x03" and not "AAC 2x192".
SEASON_X_EPISODE = re.compile(r"(?i)(?<![\dx])(\d{1,2})x(\d{2})(?![\dx])")
# "S01-03", "Seasons 1-5", "1-5 seasons", in Russian too: seasons, not episodes.
SEASONS_BEFORE = re.compile(r"(?i)(\bs|\bseasons?|\u0441\u0435\u0437\u043e\u043d\w*)[\s:(\[]*$")
SEASONS_AFTER = re.compile(r"(?i)^\s*(seasons?|\u0441\u0435\u0437\u043e\u043d)")
RANGE_IN_TITLE = re.compile(r"(?<![\d.])(\d{1,4})\s*[-\u2013]\s*(\d{1,4})(?![\d.pi])")


def video_format(*texts: str) -> str | None:
    """The first text that names a format decides: the title and the files are worth more than the description."""
    for text in texts:
        for name, pattern in FORMATS:
            if pattern.search(text):
                return name
    return None


def height(*texts: str) -> int | None:
    """The first text is the title: only there a bare "1080" is a resolution, elsewhere it may be a size in megabytes."""
    for text in texts:
        if match := RESOLUTION.search(text):
            if match[1]:
                return int(match[1])
            width, lines = int(match[2]), int(match[3])
            # A film of 848x360 is 360p, one of 720x400 is 480p: take the nearest usual height that is not lower.
            return BY_WIDTH.get(width) or min((h for h in HEIGHTS if lines <= h <= 720), default=720)
        if ULTRA_HD.search(text):
            return 2160
        if text is texts[0] and (match := BARE_HEIGHT.search(text)):
            return int(match[1])
    return None


def natural(text: str) -> list:
    """For sorting: "E2" goes before "E10"."""
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", text)]


def main_files(files: list[dict]) -> list[dict]:
    """Without samples, openings and other short extras."""
    if not files:
        return []
    usual = median(f["size_bytes"] for f in files)
    return [f for f in files if f["size_bytes"] >= usual / 4]


def season_and_episodes(name: str) -> tuple[int, tuple[int, ...]] | None:
    """What a name like "S01E01-E03" or "2x05" states by itself."""
    if match := SEASON_EPISODE.search(name):
        first = int(match[2])
        numbers = [first, *(int(n) for n in re.findall(r"\d+", match[3]))]
        if "-" in match[3] and len(numbers) == 2:
            # "S01E05-2" and "S01E05-264" are not ranges, the tail means something else.
            numbers = list(range(first, numbers[1] + 1)) if 0 < numbers[1] - first < 30 else [first]
        return int(match[1]), tuple(dict.fromkeys(numbers))
    if match := SEASON_X_EPISODE.search(name):
        return int(match[1]), (int(match[2]),)
    return None


def numbers_of(files: list[dict]) -> dict[str, tuple[int | None, tuple[int, ...]]]:
    """The season, if it is written, and the episodes by the names of the files. A file with an unclear name is left out."""
    files = main_files(files)
    stems = {f["name"]: PurePosixPath(f["name"]).stem for f in files}
    stated = {name: found for name, stem in stems.items() if (found := season_and_episodes(stem))}
    if stated:
        return stated
    numbers = {name: [int(n) for n in NUMBER.findall(NOISE.sub(" ", s.replace("_", " ")))] for name, s in stems.items()}
    if len(numbers) == 1:
        return {name: (None, (row[0],)) for name, row in numbers.items() if len(row) == 1}
    # One odd file, "02.5" or "Special", must not hide the numbers of the others.
    usual = Counter(len(row) for row in numbers.values()).most_common(1)
    alike = {name: row for name, row in numbers.items() if usual and len(row) == usual[0][0]}
    if len(alike) > 1 and len(alike) * 2 > len(numbers):
        # The number of the episode is the one that differs in every name.
        for column in zip(*alike.values(), strict=True):
            if len(set(column)) == len(column):
                return {name: (None, (n,)) for name, n in zip(alike, column, strict=True)}
    return {}


def episodes(files: list[dict]) -> tuple[str | None, int]:
    """The numbers of the episodes by the names of the files, and how many files there are."""
    seasons: dict[int | None, set[int]] = {}
    known, count = numbers_of(files), len(main_files(files))
    for season, numbers in known.values():
        seasons.setdefault(season, set()).update(numbers)
    found = [(f"S{s}: " if s is not None else "") + ranges(sorted(n)) for s, n in sorted(seasons.items(), key=lambda i: i[0] or 0)]
    if found and count > len(known):
        found.append(f"not recognised: {plural(count - len(known), 'file')}")
    return "; ".join(found) or None, count


def episodes_in_title(title: str) -> tuple[str | None, int]:
    """For a magnet link: the longest range written in the title."""
    found = [
        (int(m[1]), int(m[2]))
        for m in RANGE_IN_TITLE.finditer(title)
        if 0 < int(m[1]) < int(m[2]) < 1900
        and not SEASONS_BEFORE.search(title[: m.start()])
        and not SEASONS_AFTER.search(title[m.end() :])
    ]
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
