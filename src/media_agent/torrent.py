"""File list and hash of a .torrent file."""

import base64
import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlsplit

from bencode2 import BencodeDecodeError, bdecode, bencode

# What Sonarr takes for a video too, disc images included.
VIDEO = {
    ".divx",
    ".img",
    ".iso",
    ".mkv",
    ".mp4",
    ".avi",
    ".m4v",
    ".ts",
    ".m2ts",
    ".mov",
    ".wmv",
    ".mpg",
    ".mpeg",
    ".webm",
    ".vob",
    ".flv",
    ".ogm",
}
# The same list as in sonarr/join-audio.sh.
AUDIO = {
    ".mka", ".aac", ".ac3", ".eac3", ".ec3", ".dts", ".dtshd", ".thd", ".truehd", ".flac", ".mp3", ".mp2", ".m4a", ".ogg",
    ".oga", ".opus", ".wav", ".wma",
}  # fmt: skip
SUBTITLES = {".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt", ".mks"}
MAX_FOLDERS = 20


class TorrentError(ValueError):
    pass


@dataclass(frozen=True)
class Torrent:
    name: str
    files: tuple[tuple[str, int], ...]
    hash: str | None  # v1 hash; None when the torrent has only version 2 metadata

    def summary(self) -> dict:
        """Video files by name and size, separate sound and subtitles by folder, the rest as counters."""
        video, counts = [], {"audio": 0, "subtitles": 0, "other": 0}
        tracks: dict[tuple[str, str], dict] = {}
        for path, size in self.files:
            suffix = PurePosixPath(path).suffix.lower()
            if suffix in VIDEO:
                video.append({"name": path, "size_bytes": size})
            elif suffix in AUDIO or suffix in SUBTITLES:
                kind = "audio" if suffix in AUDIO else "subtitles"
                counts[kind] += 1
                # Trackers name the studio here: "RUS Sound [NDA Studio]/01.mka".
                folder = str(PurePosixPath(path).parent)
                track = tracks.setdefault((folder, kind), {"folder": folder, "kind": kind, "files": 0, "example": path})
                track["files"] += 1
            else:
                counts["other"] += 1
        video.sort(key=lambda item: item["name"])
        for track in tracks.values():
            track["example"] = PurePosixPath(track["example"]).name
        return {
            "files": video,
            "separate_tracks": sorted(tracks.values(), key=lambda t: (t["kind"], t["folder"]))[:MAX_FOLDERS],
            "other_files": {key: n for key, n in counts.items() if n},
        }


def parse_torrent(data: bytes) -> Torrent:
    try:
        root = bdecode(data)
        info = root[b"info"]
        name = _text(info.get(b"name.utf-8") or info[b"name"])
        if b"pieces" in info:
            # The hash must be taken from the very bytes that are sent on.
            raw_info = bencode(info)
            if raw_info not in data:
                raise TorrentError("the .torrent has a non-standard encoding")
            digest = hashlib.sha1(raw_info).hexdigest()
            if b"files" in info:
                files = tuple(
                    ("/".join(_text(part) for part in item.get(b"path.utf-8") or item[b"path"]), int(item[b"length"]))
                    for item in info[b"files"]
                    if b"p" not in item.get(b"attr", b"")
                )
            else:
                files = ((name, int(info[b"length"])),)
        else:
            digest = None
            files = tuple(_v2_files(info[b"file tree"]))
        return Torrent(name, files, digest)
    except TorrentError:
        raise
    except (BencodeDecodeError, KeyError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise TorrentError("the file does not look like a .torrent") from error


def _v2_files(tree: dict, prefix: str = ""):
    for name, node in tree.items():
        path = f"{prefix}{_text(name)}"
        if b"" in node:
            yield path, int(node[b""][b"length"])
        else:
            yield from _v2_files(node, path + "/")


def _text(value: bytes) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return value.decode("cp1251", "replace")


def magnet_hash(magnet: str) -> str | None:
    """The v1 hash of a magnet link in lower-case hex, or None."""
    for topic in parse_qs(urlsplit(magnet).query).get("xt", []):
        match = re.fullmatch(r"urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})", topic)
        if match:
            value = match[1]
            return value.lower() if len(value) == 40 else base64.b32decode(value.upper()).hex()
    return None
