"""Rules that need no services."""

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import os
import random
import re
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import av
import httpx
import pytest
import qbittorrentapi
import sonarr
import uvicorn
from bencode2 import bencode
from PIL import Image
from starlette.requests import Request
from starlette.responses import Response

from media_agent import frames, gate, orders
from media_agent import jobs as jobs_module
from media_agent import pages as pages_module
from media_agent import web as web_module
from media_agent.cards import card, ranges
from media_agent.clients.guides import Site
from media_agent.clients.jackett import JackettClient, short_error
from media_agent.clients.qbittorrent import File, QbittorrentClient
from media_agent.clients.sonarr import SonarrClient, lossless, missing
from media_agent.compact import RedactingFormatter, Redactor, clean, human_size, human_time
from media_agent.config import Config, ConfigError, is_local
from media_agent.cookies import Cookies, site_of
from media_agent.errors import ServiceError
from media_agent.facts import comment_pages, page_key
from media_agent.files import rename
from media_agent.jobs import Jobs
from media_agent.journal import Journal
from media_agent.main import Guard, LoggingServer
from media_agent.library import numbers, separate_sound
from media_agent.media import Media
from media_agent.orders import Orders
from media_agent.pages import Descriptions, decode, describe
from media_agent.plex import Plex, episodes_of, minutes_of, seasons_of
from media_agent.pending import cells, state, table
from media_agent.rows import episodes, episodes_in_title, height, row, sound_inside, video_format, without_empty
from media_agent.selection import all_but, find_files, with_tracks
from media_agent.titles import Names, base, from_releases, originals, search_names
from media_agent.tools.logs import line
from media_agent.tools import copying, rearranging
from media_agent.tools import grab as grab_module
from media_agent.tools import imports as imports_module
from media_agent.tools import order as order_module
from media_agent.tools import search as search_module
from media_agent.tools.grab import change_files
from media_agent.tools.imports import file_of, track_plan
from media_agent.tools.order import pair, titles
from media_agent.tools.search import EPISODE_SUFFIX, Unique, jackett_release, load_torrent, match_series
from media_agent.tools.settings import difference, set_fields, specification
from media_agent.torrent import Torrent, TorrentError, magnet_hash, parse_torrent
from media_agent.web import Page, Web, shown

# "Dark" in Russian.
RUSSIAN_DARK = "\u0422\u044c\u043c\u0430"
BRIDGE = Path(__file__).parents[2] / "bridge.sh"
ADDRESS = os.environ.get("SERVER_ADDRESS") or "192.168.0.10"
ENV = {
    "MCP_TOKEN": "t", "SONARR_URL": "http://a/", "JACKETT_URL": "http://b",
    "QBITTORRENT_URL": "http://c", "QBITTORRENT_USERNAME": "u", "QBITTORRENT_PASSWORD": "p",
}  # fmt: skip


def test_config():
    config = Config.from_env(ENV)
    assert config.sonarr_url == "http://a" and config.jackett_url_for_sonarr == "http://b"
    assert config.allowed_hosts == ()
    assert Config.from_env(ENV | {"ALLOWED_HOSTS": "https://NAS.example.com:8765, b.org,"}).allowed_hosts == (
        "nas.example.com",
        "b.org",
    )
    assert Config.from_env(ENV | {"INTERNAL_SITES": "http://a:1, http://b"}).internal_sites == ("http://a:1", "http://b")
    for host in (f"{ADDRESS}:8765", "10.0.0.2", "172.17.0.1:1", "127.0.0.1", "[::1]:8765", "[fd00::5]", "localhost:8765",
                 "nas", "NAS.local:8765", "nas.lan"):  # fmt: skip
        assert is_local(host), host
    for host in ("evil.example", f"{ADDRESS}.evil.example", "8.8.8.8:8765", "", "[", "local", "evil.example:192"):
        assert is_local(host) == (host == "local"), host
    assert (config.sonarr_search_timeout, config.jackett_tracker_timeout) == (1800, 120)
    for name in ENV:
        with pytest.raises(ConfigError, match=name):
            Config.from_env({**ENV, name: " "})
    for bad in (
        {"SONARR_URL": "a:1"},
        {"INTERNAL_SITES": "http://a, b"},
        {"SONARR_SEARCH_TIMEOUT": "x"},
        {"JACKETT_TRACKER_TIMEOUT": "0"},
        {"LOG_LEVEL": "x"},
    ):
        with pytest.raises(ConfigError):
            Config.from_env(ENV | bad)


def test_answers_are_short_and_without_secrets():
    assert clean({"a": None, "b": "", "c": [], "d": 0, "e": False, "files": None, "releases": []}) == {
        "d": 0, "e": False, "files": None, "releases": [],
    }  # fmt: skip
    redactor = Redactor()
    redactor.add("secret-key", "ab", None)
    text = redactor.dumps({"x": ["http://h/dl?jackett_apikey=1&path=2", "secret-key", "abc", "http://h/?passkey=q"]})
    assert text == '{"x":["http://h/dl?jackett_apikey=***&path=2","***","abc","http://h/?passkey=***"]}'
    record = logging.LogRecord("n", logging.INFO, "", 0, "key %s", ("secret-key",), None)
    assert "secret-key" not in RedactingFormatter(redactor).format(record)
    # The password may be a word of a path, so it is hidden only in logs. There all kinds of keys of trackers are hidden.
    redactor.add_for_logs("downloads")
    assert redactor.text("/data/downloads/x.mkv") == "/data/downloads/x.mkv"
    assert redactor.log_text("p downloads http://t/x?uk=S1&rsskey=S2") == "p *** http://t/x?uk=***&rsskey=***"


def test_words():
    assert [human_time(s) for s in (1, 22, 60, 300, 720)] == [
        "1 second",
        "22 seconds",
        "1 minute",
        "5 minutes",
        "12 minutes",
    ]
    assert human_size(24 * 1024**3) == "24.0 GB" and human_size(0) is None


def info(**extra):
    return {b"files": [{b"length": 5, b"path": [b"a", "\u0441\u0435\u0440\u0438\u044f.mkv".encode("cp1251")]}, {b"length": 1, b"path": [b"a.srt"]}],
            b"name": b"n", b"piece length": 1, b"pieces": b"", **extra}  # fmt: skip


def test_studios_are_read_from_the_folders_of_separate_tracks():
    names = [
        "01.mkv",
        "RUS Sound [Studio]/01.mka",
        "RUS Sound [Studio]/02.mka",
        "RUS Sound [Studio]/signs/01.ass",
        "02.ass",
    ]
    summary = Torrent("n", tuple((name, 1) for name in names), "h").summary()
    assert summary["other_files"] == {"audio": 2, "subtitles": 2}
    assert summary["separate_tracks"] == [
        {"folder": "RUS Sound [Studio]", "kind": "audio", "files": 2, "example": "01.mka"},
        {"folder": ".", "kind": "subtitles", "files": 1, "example": "02.ass"},
        {"folder": "RUS Sound [Studio]/signs", "kind": "subtitles", "files": 1, "example": "01.ass"},
    ]


def test_ranges():
    assert ranges([5, 1, 2, 3, 9, 8]) == "1-3, 5, 8-9" and ranges([7]) == "7" and ranges([]) == ""


def test_card_of_a_series():
    def episode(season, number, date, file=False):
        return {
            "seasonNumber": season, "episodeNumber": number, "airDate": date, "airDateUtc": f"{date}T10:00:00Z",
            "hasFile": file, "monitored": True, "seriesId": 1,
        }  # fmt: skip

    now = datetime(2026, 12, 20, 10, 10, tzinfo=UTC)
    series = {"id": 1, "title": "Series", "year": 2026, "runtime": 24}
    episodes = [
        episode(0, 1, "2026-12-01"), episode(1, 1, "2026-11-01", True), episode(1, 2, "2026-11-08"),
        episode(1, 3, "2026-11-15", True), episode(1, 4, "2026-12-13"), episode(1, 5, "2026-12-20"),
    ]  # fmt: skip
    wanted = [episodes[4], episodes[0], {**episodes[2], "seriesId": 2}]
    # The fifth episode is on the air at this moment, so it has not come out yet.
    assert card(series, episodes, wanted, now) == {
        "Series": "Series (2026)", "Have": "S1E3, 15.11.2026", "Aired": "S1E4, 13.12.2026",
        "Missing": "S0: 1; S1: 4",
    }  # fmt: skip
    assert card(series, episodes, wanted, now + timedelta(minutes=30))["Aired"] == "S1E5, 20.12.2026"
    # Gaps that Sonarr does not want are not mentioned.
    # By the numbers of Plex the gaps of Sonarr are made up: no value is better than a wrong one or a text that looks like one.
    by_plex = card(series, episodes, wanted, now, by_plex=True)
    assert list(by_plex) == ["Series", "Aired"] and by_plex["Aired"].endswith(", number of Sonarr")
    plain = card({**series, "title": "Series (2026)"}, episodes, [], now)
    assert plain["Series"] == "Series (2026)" and plain["Missing"] == "nothing"
    undated = {"seasonNumber": 2, "episodeNumber": 9, "hasFile": True}
    strange = card(series, [episode(1, 1, "2026-11-01"), undated], [], now)
    assert strange["Have"] == strange["Aired"] == "S2E9, date unknown"
    future = card(series, [episode(1, 1, "2027-01-01")], [], now)
    assert (future["Have"], future["Aired"]) == ("nothing", "nothing")


def test_log_lines_hide_the_keys_of_trackers():
    message = (
        "GET http://t/announce/0123456789abcdef0123456789abcdef?x=1\n Cookie: bb_session=1; uid=2\n"
        'password=qwerty&a=1 "token": "abc", hash 2fbef47540ed6c6ff6623479c7fa78bd66a668f5'
    )
    redactor = Redactor()
    text = line({"time": datetime(2026, 1, 1, tzinfo=UTC), "level": "Warn", "from": "X", "message": message}, redactor)
    # A cookie ends with its line, what follows is still readable.
    assert text == (
        "2026-01-01 00:00:00 WARN X: GET http://t/announce/***?x=1 Cookie: *** password=***&a=1 \"token\": \"***\", "
        "hash 2fbef47540ed6c6ff6623479c7fa78bd66a668f5"
    )
    parts = line({"time": datetime(2026, 1, 1, tzinfo=UTC), "level": "Info", "from": "", "message": "hash " + "a" * 40}, redactor)
    assert parts == "2026-01-01 00:00:00 INFO hash " + "a" * 40


def test_times_are_those_of_the_container(monkeypatch):
    """Our own times and numbers of seconds are local, what another service has written stays as it is."""
    monkeypatch.setenv("TZ", "CET-1CEST,M3.5.0,M10.5.0/3")
    time.tzset()
    try:
        assert grab_module.added_on(1_767_225_600) == "01.01.2026 01:00" and grab_module.added_on(1_782_864_000) == "01.07.2026 02:00"
        record = {"level": "Info", "from": "", "message": "m"}
        own = line(record | {"time": datetime.fromtimestamp(1_767_225_600).astimezone()}, Redactor())
        foreign = line(record | {"time": datetime(2026, 1, 1, tzinfo=UTC), "written": "2026-01-01T00:00:00Z"}, Redactor())
        assert own.startswith("2026-01-01 01:00:00 INFO") and foreign.startswith("2026-01-01T00:00:00Z INFO")
        journal = Journal(Redactor())
        journal.emit(logging.makeLogRecord({"name": "x", "levelname": "INFO", "msg": "x", "created": 1_767_225_600}))
        assert f"{journal.records[0]['time']:%H:%M}" == "01:00"
    finally:
        monkeypatch.undo()
        time.tzset()


def test_journal_keeps_the_error_without_keys():
    redactor = Redactor()
    redactor.add("secret-key")
    journal = Journal(redactor)
    logger = logging.getLogger("media_agent.x")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(journal)
    logger.debug("not kept")
    try:
        raise ValueError("secret-key is wrong")
    except ValueError:
        logger.exception("Failed with %s", "secret-key")
    logger.removeHandler(journal)
    [record] = journal.records
    assert (record["level"], record["from"]) == ("ERROR", "x") and "secret-key" not in record["message"]
    assert record["message"].startswith("Failed with ***") and "ValueError: *** is wrong" in record["message"]


def test_titles_to_search_for():
    skeleton = {
        "title": "Skeleton Knight in Another World (2022)",
        "alternateTitles": [
            {"title": t}
            for t in (
                "Gaikotsu Kishi-sama, Tadaima Isekai",
                "Gaikotsu Kishi-sama Tadaima Isekai S2",
                "Skeleton Knight in Another World II",
            )
        ],
    }
    assert originals(skeleton) == [
        "Skeleton Knight in Another World", "Gaikotsu Kishi-sama, Tadaima Isekai", "Gaikotsu Kishi-sama Tadaima Isekai S2",
        "Skeleton Knight in Another World II",
    ]  # fmt: skip
    # The titles of Sonarr are added unless a query of the agent finds the same and more.
    assert search_names(("Gaikotsu Kishi-sama",), skeleton) == [
        "Gaikotsu Kishi-sama",
        "Skeleton Knight in Another World",
    ]
    assert search_names((), {"title": "Dark"}) == ["Dark"]
    # Releases write "wo", "o" or "o (wo)", so the title is cut there; one word that is left would be too little.
    potion = {"title": "Suki na Hito ni Horegusuri wo Irai sareta Majo"}
    assert search_names((), potion) == ["Suki na Hito ni Horegusuri"]
    assert search_names(("Horegusuri",), potion) == ["Horegusuri"]
    # The queries of the agent are not touched, and a number that belongs to the name stays.
    asked = "Horegusuri o (wo) Irai Sareta Majo"
    assert search_names((asked,), {"title": "X"}) == [asked, "X"]
    for title in ("9-1-1", "Babylon 5", "Stargate SG-1"):
        assert search_names((), {"title": title}) == search_names((title,), {"title": title}) == [title]
    assert search_names((), {"title": "Hige wo Soru"}) == ["Hige wo Soru"]
    assert len(search_names(tuple("abcdefg"), skeleton)) == 5
    assert [base(t) for t in ("Name 2nd Season", "Name II", "Name S2", "Area 51", "II")] == [
        "Name",
        "Name",
        "Name",
        "Area 51",
        "II",
    ]


def test_translated_titles_are_taken_from_releases():
    first, second = "\u0415\u0451 \u043f\u043e\u0434\u0440\u0443\u0433\u0430", "\u0415\u0451 \u0434\u0440\u0443\u0433"
    titles = [
        f"{first} / Kanojo no Tomodachi / My Girlfriend's Friend / {second} [TV] [E12 of 12] [RUS(int), JAP+Sub]",
        f"Kanojo no Tomodachi | {first} [2026, TV, 3 of 12] WEBRip",
        f"{RUSSIAN_DARK} / Something Else [TV]",
        "Kanojo no Tomodachi - 01-12 [1080p HEVC]",
    ]
    assert from_releases(titles, ["My Girlfriend's Friend", "Kanojo no Tomodachi"]) == [first, second]
    assert from_releases(titles, ["Unknown"]) == []
    # The number of a season goes from both titles, a number of the name stays in both.
    assert from_releases([f"{RUSSIAN_DARK} 2 / Dark II [TV]"], ["Dark"]) == [RUSSIAN_DARK]
    assert from_releases([f"{RUSSIAN_DARK} 5 / Babylon 5 [TV]"], ["Babylon 5"]) == [f"{RUSSIAN_DARK} 5"]
    assert from_releases([f"{RUSSIAN_DARK} / Babylon [TV]"], ["Babylon 5"]) == []


async def test_a_guide_is_asked_with_care():
    asked = []

    def answer(request):
        asked.append(time.monotonic())
        if "wrong" in str(request.url):
            return httpx.Response(200, json={"error": {"code": "ratelimited"}})
        return httpx.Response(429 if "refuse" in str(request.url) else 200, json=[])

    site = Site("http://guide", pause=0.2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        # The same question, even at the same time, is asked once, and an empty answer is remembered too.
        assert await asyncio.gather(*(site.get(client, "/a", q="one") for _ in range(3))) == [[], [], []]
        assert await site.get(client, "/a", q="two") == [] and len(asked) == 2
        assert asked[1] - asked[0] >= 0.2
        # After a refusal the site is left alone, but what is already known stays.
        assert await site.get(client, "/a", q="refuse") is None and await site.get(client, "/a", q="three") is None
        assert len(asked) == 3 and await site.get(client, "/a", q="one") == []
        assert await Site("", 0).get(client, "/a") is None and len(asked) == 3
        # An error that comes with code 200 is a refusal too, not an empty answer.
        other = Site("http://guide", pause=0)
        assert await other.get(client, "/a", q="wrong") is None and await other.get(client, "/a", q="four") is None


def files(pattern, numbers, size=1000):
    return [{"name": pattern.format(n), "size_bytes": size} for n in numbers]


def test_row_of_a_release():
    release = {"title": "X [S01] (2026) WEB-DL 1080 H.265", "tracker": "T", "page": "https://t.example/1", "seeders": 5}
    found = row(release, {"files": files("X.S01E{:02d}.1080p.mkv", range(1, 13)), "size": "2.7 GB"})
    assert found["columns"] == {
        "Tracker": "[T](https://t.example/1)", "Format": "H.265", "Resolution": "1080p", "Size": "2.7 GB",
        "Seeders": "5", "Episodes": "S1: 1-12", "Translation": "fill in", "Subtitles": "fill in",
    }  # fmt: skip
    assert found["sound_inside"] is True
    empty = row({"title": "X", "tracker": "T"}, {})["columns"]
    assert list(empty) == list(found["columns"]) and list(empty.values()) == ["T", *["not stated"] * 5, *["fill in"] * 2]
    # Only a magnet link: everything comes from the title.
    magnet = row({"title": "X - S1E1-13 - 2026 DUB HEVC WEBRip 1080p", "tracker": "K", "size": "7.1 GB"}, {})
    assert magnet["columns"]["Episodes"] == "1-13, not verified" and magnet["columns"]["Tracker"] == "K"
    assert magnet["sound_inside"] is None and magnet["columns"]["Size"] == "7.1 GB"
    # HWP stands for XviD of a low resolution, but what is stated is worth more.
    old = row({"title": "X [RUS(int), JAP+Sub] [2026, WEBRip] [HWP]", "tracker": "T"}, {"files": files("{}.avi", [1, 2])})
    assert (old["columns"]["Format"], old["columns"]["Resolution"]) == ("XviD", "480p")
    stated = row({"title": "X [HWP] [720p] [H.264]", "tracker": "T"}, {})["columns"]
    assert (stated["Format"], stated["Resolution"]) == ("H.264", "720p")
    # An address that would break the table is not made a link.
    assert row(release | {"page": "javascript:x"}, {})["columns"]["Tracker"] == "T"
    assert row(release | {"page": "https://t.example/a|b"}, {})["columns"]["Tracker"] == "T"


def test_row_of_the_queue():
    episodes = [
        {"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "absoluteEpisodeNumber": n, "episodeFileId": n if n < 4 else 0}
        for n in range(1, 6)
    ]
    library = [{"id": n, "size": 1000 + n} for n in (1, 2, 3)]
    release = [{"name": f"R/x - {n:02d}.mkv", "size_bytes": 1000 + n} for n in (1, 2, 3, 4)]

    def row(files=release, sizes=None, imported=None, season=1, expected=(), own=library, certain=True):
        found = cells(files, episodes, own, sizes or {}, imported or {}, season, list(expected), certain)
        return [found[name] for name in ("In release", "In library", "New", "Overwrites", "Imported")]

    assert row() == ["S1: 1-4", "S1: 1-3", "S1: 4", "S1: 1-3, the library has the same files", "no"]
    past = {f"/d/R/x - {n:02d}.mkv": [100 + n] for n in (1, 2, 3)}
    assert row(imported=past)[-1] == "partly, S1: 1-3" and row(release[:3], imported=past)[-1] == "yes"
    # Sound joined after the import has changed the size, a different file has replaced another one.
    changed = [{"id": 1, "size": 5}, {"id": 2, "size": 6}, library[2]]
    assert row(release[:3], sizes={1: 1001}, imported=past, own=changed)[-2:] == [
        "S1: 1, 3, the library has the same files; S1: 2, the library has different files",
        "yes, but S1: 2 later replaced by another release",
    ]  # fmt: skip
    assert row(release[:3], imported=past, own=[])[-1] == "yes, but later deleted from the library"
    # The files are not known: only what Sonarr supposes.
    assert row([], expected=(3, 4)) == ["S1: 3-4, not verified", "S1: 1-3", "not stated", "not stated", "no"]
    assert row([], expected=(3, 4), imported=past)[-1] == "yes, S1: 1-3"
    # The season is only a guess of Sonarr. The library has the same files, so for this release it is proved.
    assert row(certain=False)[0] == "S1: 1-4"
    others = [{"name": f"R/x - {n:02d}.mkv", "size_bytes": 5} for n in (1, 2, 3, 4)]
    assert row(others, certain=False) == [
        "S1: 1-4, not verified", "S1: 1-3", "S1: 4, not verified",
        "S1: 1-3, the library has different files, not verified", "no",
    ]  # fmt: skip
    strange = row([{"name": "R/one.mkv", "size_bytes": 1}, {"name": "R/two.mkv", "size_bytes": 1}])
    assert strange == ["not recognised: 2 files", "S1: 1-3", *["not stated"] * 3]
    # A pack of a series with one season needs no season, with several it stays open.
    assert row(season=None)[0] == "S1: 1-4"


def test_numbers_through_all_seasons():
    episodes = [
        {"id": season * 100 + n, "seasonNumber": season, "episodeNumber": n, "absoluteEpisodeNumber": first + n}
        for season, first, count in ((1, 0, 12), (2, 12, 24))
        for n in range(1, count + 1)
    ]

    def read(numbers, season, certain=True):
        files = [{"name": f"R/{n:02d}.mkv", "size_bytes": 5} for n in numbers]
        return cells(files, episodes, [], {}, {}, season, [], certain)["In release"]

    # All the numbers are read in one way: 25 to 36 are not in the season, so 13 is not its episode 13 either.
    assert read(range(13, 37), 2) == "S2: 1-24"
    assert read(range(13, 37), 1, certain=False) == "S2: 1-24, not verified"
    # The library has the first season from this very pack, the second one is new all the same.
    pack = [{"name": f"R/{n:02d}.mkv", "size_bytes": 1000 + n} for n in range(1, 25)]
    have = [{**e, "episodeFileId": e["id"] if e["seasonNumber"] == 1 else 0} for e in episodes]
    row = cells(pack, have, [{"id": 100 + n, "size": 1000 + n} for n in range(1, 13)], {}, {}, 1, [], False)
    assert row["In release"] == "S1: 1-12; S2: 1-12, not verified" and row["New"] == "S2: 1-12, not verified"
    # Somebody has named the first season, and these files are not from there.
    assert read(range(13, 37), 1) == "not recognised: 24 files"
    # Both ways are possible, and that is said.
    assert read(range(13, 25), 2) == "S2: 13-24, not verified"
    assert read(range(1, 13), 1) == "S1: 1-12" and read(range(1, 13), 2) == "S2: 1-12"
    assert read(range(1, 13), 1, certain=False) == "S1: 1-12, not verified"
    assert read(range(40, 43), 1) == "not recognised: 3 files"
    # Nobody has named a season, and there are two of them.
    assert read(range(20, 25), None) == "S2: 8-12, not verified"


def test_state_of_a_download():
    record = {"size": 100, "sizeleft": 60, "trackedDownloadState": "downloading"}
    assert state([record | {"status": "downloading"}]) == "downloading, 40%"
    assert state([record | {"status": "paused"}]) == "paused, 40%"
    stalled = record | {"status": "warning", "errorMessage": "stalled with no connections"}
    assert state([stalled]) == "does not move, 40%: stalled with no connections"
    assert state([record | {"status": "completed", "trackedDownloadState": "importBlocked"}]) == "waits for an import"


async def test_the_queue_without_qbittorrent(tmp_path):
    asked = []

    class Fake:
        def __getattr__(self, name):
            async def answer(*args):
                if name == "all_files":
                    asked.append(args)
                    raise ServiceError("qBittorrent", "has banned the login", "Wait an hour", status=status)
                known = [{"id": 5, "seasonNumber": 1, "episodeNumber": 12}]
                answers = {"series_by_id": {"id": 1, "tvdbId": 7, "title": "Dark"}, "russian": {}, "comment": "", "episodes": known}
                return answers.get(name, [])

            return answer

    fake = Fake()
    services = SimpleNamespace(sonarr=fake, qbittorrent=fake, names=fake, orders=Orders(""))
    episode = {"seasonNumber": 1, "episodeNumber": 12}
    waiting = {"status": "completed", "trackedDownloadState": "importPending", "seriesId": 1, "episode": episode}
    queue = [waiting | {"downloadId": i, "title": i} for i in ("A", "B", "C")]
    status = None
    rows, problem = await table(services, queue)
    # Asked once, said aloud, and the guess of Sonarr is not called a new episode.
    assert len(asked) == 1 and "has banned the login" in problem and "Wait an hour" in problem and len(rows) == 3
    assert all("New" not in r["columns"] and "Overwrites" not in r["columns"] for r in rows)
    assert {r["columns"]["In release"] for r in rows} == {"S1: 12, not verified"}
    # A deleted torrent is an ordinary thing.
    status = 404
    rows, problem = await table(services, queue)
    assert len(asked) == 4 and problem is None and len(rows) == 3
    # With the order of Plex nothing counted by Sonarr is shown as a fact.
    services.orders = Orders(str(tmp_path))
    services.orders.put({"tvdb_id": 7, "series": "Dark", "by_plex": True, "work": None})
    rows, _ = await table(services, queue)
    assert all(r["columns"][name] == "order of Plex" for r in rows for name in ("In library", "New", "Overwrites", "Imported"))


async def test_russian_titles_are_kept(tmp_path):
    asked = []

    class Guide:
        async def by_tvdb_id(self, tvdb_id):
            asked.append(tvdb_id)
            return [RUSSIAN_DARK] if tvdb_id == 1 else []

    known, unknown = {"id": 7, "tvdbId": 1, "title": "Dark"}, {"id": 8, "tvdbId": 2, "title": "Light"}
    written = {"id": 9, "tvdbId": 3, "title": "Night"}
    # A Ukrainian title is not a Russian one.
    known["alternateTitles"] = [{"title": "\u041f\u0456\u0442\u044c\u043c\u0430"}]
    wanted = [(known, []), (unknown, []), (written, [f"{RUSSIAN_DARK} / Night [TV]"])]
    path = tmp_path / "titles.json"
    assert await Names(Guide(), path).russian(wanted) == {7: RUSSIAN_DARK, 9: RUSSIAN_DARK} and asked == [1, 2]
    # After a restart only the unknown one is asked for again.
    assert await Names(Guide(), path).russian(wanted) == {7: RUSSIAN_DARK, 9: RUSSIAN_DARK} and asked == [1, 2, 2]


def test_an_empty_column_is_dropped():
    rows = [{"A": "1", "B": "not stated", "C": "not stated"}, {"A": "not stated", "B": "not stated", "C": "2"}]
    assert without_empty(rows) == [{"A": "1", "C": "not stated"}, {"A": "not stated", "C": "2"}]


def test_files_of_a_part():
    names = ["A/01.mkv", "A/010.mkv", "A/02.mkv", "A/Sound/01.rus.mka", "A/Sound/010.mka", "A/subs/02.ass", "A/fonts.zip", "A/subs/all.srt"]
    assert find_files(names, ["01.mkv", "A/02.mkv"]) == {0, 2} and find_files(["01.mkv"], ["A/01.mkv"]) == {0}
    # The tracks go with the video, what belongs to no video stays on.
    assert with_tracks(names, {0}) == {0, 3} and all_but(names, ["01.mkv"]) == {1, 2, 4, 5}
    assert all_but(names, ["01.mkv", "010.mkv", "02.mkv"]) == set()
    for wrong in ("03.mkv", "mkv"):
        with pytest.raises(ServiceError, match="no single file"):
            find_files(names, [wrong])
    with pytest.raises(ServiceError, match="no single file"):
        find_files(["a/01.mkv", "b/01.mkv"], ["01.mkv"])
    # Before the download the names have no common folder, after it they do; the choice is the same.
    assert find_files(["01.mkv", "Extras/01.mkv"], ["01.mkv"]) == find_files(["R/01.mkv", "R/Extras/01.mkv"], ["01.mkv"]) == {0}
    # Seasons in folders: the track goes with the video of its own folder.
    seasons = ["R/S1/01.mkv", "R/S2/01.mkv", "R/S1/Sound/01.mka", "R/S2/Sound/01.mka"]
    assert all_but(seasons, ["S2/01.mkv"]) == {0, 2}
    # Nothing tells whose the track is, so it stays with both.
    assert all_but(["R/S1/01.mkv", "R/S2/01.mkv", "R/Sound/01.mka"], ["S2/01.mkv"]) == {0}


def test_order_of_releases():
    def order(title, count=12, seeders=1, **answer):
        release = {"title": title, "tracker": "T", "seeders": seeders}
        return row(release, {"files": files("{:02d}.mkv", range(1, count + 1)), **answer})["_order"]

    separate = [{"kind": "audio", "folder": "RUS Sound", "files": 12}]
    expected = [
        order("2160p HEVC", seeders=9), order("1080p x265", seeders=2), order("1080p HEVC", count=11, seeders=99),
        order("1080p HEVC [RUS(ext)]", count=24, separate_tracks=separate), order("1080p AVC", seeders=500),
        order("1080p", seeders=900), order("720p x265", seeders=999), order("720p H.264"), order("no resolution"),
    ]  # fmt: skip
    assert expected == sorted(expected) and len(set(expected)) == len(expected)
    assert order("1080p HEVC", seeders=5) < order("1080p HEVC", seeders=2)


def test_what_titles_and_files_tell():
    assert [height(t) for t in ("1920x800", "4K HDR", "720p", "1280x720", "2026", "x265")] == [
        1080,
        2160,
        720,
        720,
        None,
        None,
    ]
    assert [height(t) for t in ("1280x960", "1024x768", "1920x1088", "1440x1080", "1024x436")] == [720, 720, 1080, 1080, 480]
    # A bare number is a resolution only in the title: in a description it may be a size.
    assert height("X 1080", "a.mkv") == 1080 and height("X", "a.avi", "Size: 720 MB") is None
    assert video_format("no", "a.h264.mkv", "HEVC") == "H.264" and video_format("AVI XviD") == "XviD"
    names = files("[Group] Name 2 - {:02d} [1080p x265 10bit][AABBCCDD].mkv", range(1, 4))
    assert episodes(names) == ("1-3", 3)
    # A short extra is not an episode.
    assert episodes([*names, {"name": "NCOP.mkv", "size_bytes": 10}]) == ("1-3", 3)
    assert episodes(files("S02E{:02d}.mkv", [1, 2, 5])) == ("S2: 1-2, 5", 3)
    several = [{"name": n, "size_bytes": 9} for n in ("S01E01E02.mkv", "S01E03-E05.mkv", "S01E06-07.mkv", "S01E08-1080p.mkv")]
    assert episodes(several) == ("S1: 1-8", 4)
    dots = [{"name": n, "size_bytes": 9} for n in ("S01E01-02.1080p.mkv", "S01E03-5.1.mkv")]
    assert episodes(dots) == ("S1: 1-3", 2)
    tails = [{"name": n, "size_bytes": 9} for n in ("S01E05-2.mkv", "S01E06-264.mkv")]
    assert episodes(tails) == ("S1: 5-6", 2) and episodes(files("X [AAC 2x192] {:02d}.mkv", [5, 6])) == ("5-6", 2)
    assert episodes(files("Show 2x{:02d} 704x396.mkv", [5, 6])) == ("S2: 5-6", 2)
    # One strange file does not hide the others.
    odd = [*files("X - {:02d}.mkv", [1, 2, 3]), {"name": "X - 02.5.mkv", "size_bytes": 1000}]
    assert episodes(odd) == ("1-3; not recognised: 1 file", 4)
    assert episodes_in_title("X S01-03 1080p") == episodes_in_title("X Seasons 1-5") == (None, 0)
    assert episodes(files("Name \u2013 S01EP{:02d} [1080p][Group].mkv", [1, 2, 3])) == ("S1: 1-3", 3)
    assert episodes(files("same{}.mkv", ["", " a"])) == (None, 2)
    assert episodes(files("v{}.mkv", [2])) == (None, 1) and episodes(files("Name - ep {}.mkv", [7])) == ("7", 1)
    assert row({"title": "X", "tracker": "T"}, {"files": files("v{}.mkv", [2])})["columns"]["Episodes"] == "1 file"
    assert episodes_in_title("X (1998-2000) [01-05 of 26] 1080p") == ("1-5", 5) and episodes_in_title("X 1080p") == (
        None,
        0,
    )
    assert [sound_inside(t, True, False) for t in ("[RUS(int), JAP+Sub]", "[RUS(ext)]", "[JAP+Sub]", "raw", "Raw+Rus")] == [
        True, False, False, False, True,
    ]  # fmt: skip
    assert sound_inside("X", True, True) is False and sound_inside("X", False, False) is None


def test_torrent():
    data = bencode({b"announce": b"x", b"info": info()})
    torrent = parse_torrent(data)
    assert torrent.hash == hashlib.sha1(bencode(info())).hexdigest()
    assert torrent.summary()["files"] == [{"name": "a/\u0441\u0435\u0440\u0438\u044f.mkv", "size_bytes": 5}]
    single = parse_torrent(bencode({b"info": {b"length": 3, b"name": b"x.avi", b"pieces": b"", b"piece length": 1}}))
    assert single.files == (("x.avi", 3),)
    tree = {b"d": {b"x.mkv": {b"": {b"length": 7}}}}
    second = parse_torrent(bencode({b"info": {b"file tree": tree, b"meta version": 2, b"name": b"d"}}))
    assert second.hash is None and second.files == (("d/x.mkv", 7),)
    for bad in (b"<html>", b"", b"de", b"i1e", bencode({b"info": {}}), b"d" * 100_000):
        with pytest.raises(TorrentError):
            parse_torrent(bad)


def test_magnet():
    value = "aabbccddeeff00112233445566778899aabbccdd"
    short = base64.b32encode(bytes.fromhex(value)).decode()
    assert (
        magnet_hash(f"magnet:?xt=urn:btih:{value.upper()}&dn=x") == magnet_hash(f"magnet:?xt=urn:btih:{short}") == value
    )
    assert magnet_hash("magnet:?xt=urn:btmh:1220aa") is None


def test_pages():
    # "Translation: dubbing" in Russian.
    dubbing = "\u0434\u0443\u0431\u043b\u044f\u0436"
    russian = f"<p>\u041f\u0435\u0440\u0435\u0432\u043e\u0434: {dubbing}</p>"
    assert dubbing in decode(Page(200, russian.encode("cp1251"), "text/html"))
    assert dubbing in decode(Page(200, russian.encode("koi8-r"), "text/html; charset=koi8-r"))
    assert dubbing in decode(Page(200, b'<meta charset="windows-1251">' + russian.encode("cp1251"), "text/html"))
    assert dubbing in decode(Page(200, russian.encode(), "text/html; charset=nosuch"))
    # Only the first post, with every line of it and without menus, scripts and comments.
    page = (
        "<nav>Menu</nav><p>Forum</p><div class='post_body'><b>Translation:</b><br>* subtitles by <b>A</b><br>"
        "* dubbing by <b>Studio</b> (C)<hr>Notes<script>video</script></div><div class='post_body'>Thanks!</div>"
    )
    assert describe(Page(200, page.encode(), ""), False).splitlines() == [
        "Translation:", "* subtitles by A", "* dubbing by Studio (C)", "Notes",
    ]  # fmt: skip
    # Nothing like a post: the whole page.
    assert describe(Page(200, b"<h1>Name</h1><p>Audio: AC3</p>", ""), False) == "Name\nAudio: AC3"
    login = b"Login <form><input type='password'></form>"
    with pytest.raises(ServiceError, match="login"):
        describe(Page(200, login, ""), False)
    assert describe(Page(200, b"<div class='postbody'>Short</div>" + login, ""), False) == "Short"
    with pytest.raises(ServiceError, match="no text"):
        describe(Page(200, b"<div class='postbody'></div>", ""), True)
    many = "".join(f"<p>Audio {n}: AC3</p>" for n in range(1000)).encode()
    assert len(describe(Page(200, many, ""), False)) == 3000 and len(describe(Page(200, many, ""), True)) == 10000
    # A post is given whole, however long it is.
    long = b"<div class='post_body'>" + many + b"</div>"
    assert len(describe(Page(200, long, ""), False)) == 3000 and describe(Page(200, long, ""), True).endswith("Audio 999: AC3")
    # A captcha beside the post does not make it unreadable, nor does a form around it.
    captcha = b"<form><div class='g-recaptcha'></div></form>"
    assert describe(Page(200, b"<form><div class='post_body'>Text</div></form>" + captcha, ""), False) == "Text"
    with pytest.raises(ServiceError, match="robots"):
        describe(Page(200, b"<p>Wait</p>" + captcha, ""), False)
    with pytest.raises(ServiceError, match="code 302"):
        describe(Page(302, b"", ""), False)


async def test_a_page_is_read_once(monkeypatch):
    asked = []

    async def fetch(address, timeout):
        asked.append(address)
        await asyncio.sleep(0.01)
        return Page(403 if address == "closed" else 200, b"<p>" + b"x" * 5000 + b"</p>", "")

    pages = Descriptions(fetch)
    # At the same time, again later and in full: still one request.
    short, _ = await asyncio.gather(*(pages.read("a", 5, False) for _ in range(2)))
    assert len(short) == 3000 and len(await pages.read("a", 5, True)) == 5000 and asked == ["a"]
    # A failure may pass, so it is not remembered.
    for _ in range(2):
        with pytest.raises(ServiceError):
            await pages.read("closed", 5, False)
    assert asked == ["a", "closed", "closed"]
    monkeypatch.setattr(pages_module, "MAX_REMEMBERED", 1)
    await pages.read("b", 5, False)
    await pages.read("a", 5, False)
    assert asked[3:] == ["b", "a"]
    monkeypatch.setattr(pages_module, "REMEMBERED", 0)
    await pages.read("b", 5, False)
    await pages.read("b", 5, False)
    assert asked[5:] == ["b", "b"]


async def test_cookies_of_sites(tmp_path, monkeypatch):
    assert site_of("T.example") == site_of("https://t.example:443/a?b=1") == "https://t.example"
    assert site_of("http://t.example:81/") == "http://t.example:81" and site_of("file:///etc") == site_of("") == ""
    redactor = Redactor()
    path = tmp_path / "cookies.json"
    cookies = Cookies(redactor, path)
    assert cookies.put("https://t.example/topic?id=1", "Cookie: uid=7; pass=0123456789abcdef;") == ("https://t.example", True)
    assert "0123456789abcdef" not in redactor.text("x 0123456789abcdef x") and redactor.text("uid 7") == "uid 7"
    for bad in ("no pairs", "a=1\r\nHost: x", "a=\u0451"):
        with pytest.raises(ServiceError, match="not a cookie"):
            cookies.put("t.example", bad)
    # After a restart it is still there, and only for this site.
    again = Cookies(Redactor(), path)
    assert again.header("https://t.example/x") == {"Cookie": "uid=7; pass=0123456789abcdef"}
    assert again.header("http://t.example/x") == again.header("https://other.t.example/x") == {}

    sent = []

    def handler(request):
        sent.append((request.url.host, request.headers.get("cookie")))
        if request.url.path == "/away":
            return httpx.Response(302, headers={"location": "https://other.example/x"})
        return httpx.Response(200, content=b"ok", headers={"set-cookie": "uid=0"})

    async def public(host):
        return False

    monkeypatch.setattr(web_module, "is_internal", public)
    web = Web("http://10.0.0.5:9117", (), cookies=again)
    web._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    for page in ("a", "b", "away"):
        await web.fetch(f"https://t.example/{page}", 5)
    ours = ("t.example", "uid=7; pass=0123456789abcdef")
    assert sent == [ours, ours, ours, ("other.example", None)]
    assert again.put("t.example", "") == ("https://t.example", True) and Cookies(Redactor(), path).header("https://t.example") == {}
    # A name without a scheme is for both, brackets of PHP are allowed, and a broken address is refused with words.
    assert again.put("b.example", "phpbb[uid]=5")[0] == "https://b.example"
    assert again.header("http://b.example/1") == again.header("https://b.example/1") == {"Cookie": "phpbb[uid]=5"}
    again.put("https://b.example/topic/1", "")
    assert again.header("http://b.example/1") == again.header("https://b.example/1") == {}
    with pytest.raises(ServiceError, match="not an address"):
        again.put("http://[", "a=1")
    # What the site itself has set does not live longer than one page.
    sent.clear()
    for _ in range(2):
        await web.fetch("https://t.example/a", 5)
    assert sent == [("t.example", None)] * 2
    # A guest is told that there is no such topic and is offered to log in.
    with pytest.raises(ServiceError, match="login"):
        describe(Page(200, b"<a href='login.php'>Log in</a> No such topic", ""), False)


async def test_web_limits(monkeypatch):
    def handler(request):
        match request.url.path:
            case "/inside":
                return httpx.Response(302, headers={"location": "http://192.168.1.1/admin"})
            case "/jackett":
                return httpx.Response(302, headers={"location": "http://10.0.0.5:9117/dl/1"})
            case "/magnet":
                return httpx.Response(302, headers={"location": "magnet:?xt=urn:btih:1"})
            case "/loop":
                return httpx.Response(302, headers={"location": "/loop"})
            case "/file":
                return httpx.Response(302, headers={"location": "file:///etc/passwd"})
            case "/nowhere":
                return httpx.Response(302)
            case "/crooked":
                return httpx.Response(302, headers={"location": "http://t.example:99999/x"})
            case "/service":
                return httpx.Response(302, headers={"location": "http://10.0.0.5:8989/x"})
            case "/session":
                return httpx.Response(302, headers={"location": "/guest", "set-cookie": "sid=1"})
            case "/guest":
                return httpx.Response(200, content=(request.headers.get("cookie") or "").encode())
            case "/big":
                return httpx.Response(200, content=b"x" * (web_module.MAX_BYTES + 1))
        return httpx.Response(200, content=b"ok")

    async def internal(host):
        return not host.endswith(".example")

    monkeypatch.setattr(web_module, "is_internal", internal)
    web = Web("http://10.0.0.5:9117", ("http://10.0.0.5:8989",))
    web._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert (await web.fetch("http://t.example/x", 5)).content == b"ok"
    assert (await web.fetch("http://t.example/jackett", 5, download=True)).content == b"ok"
    assert (await web.fetch("http://10.0.0.5:8989/x", 5, download=True)).content == b"ok"
    assert (await web.fetch("http://t.example/session", 5)).content == b"sid=1"
    assert (await web.fetch("http://t.example/nowhere", 5)).status == 302
    assert await web.fetch("http://t.example/magnet", 5) == "magnet:?xt=urn:btih:1"
    for path in ("inside", "loop", "file", "big"):
        with pytest.raises(ServiceError):
            await web.fetch(f"http://t.example/{path}", 5)
    # Our services are only for downloads, by their own port, and never at the end of a redirect.
    for address, download in (
        ("http://192.168.1.1/x", True), ("http://10.0.0.5:8989/x", False), ("http://10.0.0.5:9000/x", True),
        ("http://t.example/service", True), ("http://t.example/jackett", False),
    ):  # fmt: skip
        with pytest.raises(ServiceError, match="internal network"):
            await web.fetch(address, 5, download=download)
    for address in ("http://t.example/crooked", "http://[t]/1"):
        with pytest.raises(ServiceError, match="broken"):
            await web.fetch(address, 5)
    local = Web("http://10.0.0.5:9117", (), internal_sites=("http://10.0.0.9:81",))
    local._client = web._client
    assert (await local.fetch("http://10.0.0.9:81/x", 5)).content == b"ok"
    # The name was public when it was checked, and the connection has gone inside.
    for address, inside in (("192.168.1.1", True), ("8.8.8.8", False)):
        stream = SimpleNamespace(get_extra_info=lambda _, found=address: (found, 80))
        assert web_module.reached_internal(httpx.Response(200, extensions={"network_stream": stream})) is inside


async def test_failures_of_pages_get_to_the_log_without_keys(caplog, monkeypatch):
    async def public(host):
        return False

    def handler(request):
        if request.url.path == "/down":
            raise httpx.ConnectError("no")
        return httpx.Response(404)

    key = "0123456789abcdef" * 2
    assert shown(f"https://t.example/{key}/viewtopic.php?t=12&passkey={key}") == "t.example/***/viewtopic.php?t=12"
    monkeypatch.setattr(web_module, "is_internal", public)
    web = Web("http://10.0.0.5:9117", ())
    web._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert (await web.fetch(f"http://t.example/dl?id=7&rsskey={key}", 5)).status == 404
    with pytest.raises(ServiceError):
        await web.fetch("http://t.example/down", 5)
    assert caplog.messages[-2:] == ["t.example/dl?id=7 answered with code 404", "t.example/down is unavailable: ConnectError"]


async def test_requests_without_the_access_key_get_to_the_log(caplog):
    async def app(scope, receive, send):
        raise AssertionError("not reached")

    transport = httpx.ASGITransport(Guard(app, "right-token", ()), client=("10.0.0.9", 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://10.0.0.2:8765") as client:
        assert (await client.post("/mcp")).status_code == 401
        assert (await client.post("/mcp", headers={"Authorization": "Bearer guessed-token"})).status_code == 401
    rejected = [m for m in caplog.messages if m.startswith("Rejected")]
    assert rejected == [f"Rejected a request from 10.0.0.9: {what} access key" for what in ("no", "wrong")]
    assert "token" not in " ".join(rejected)


async def test_internal_addresses():
    assert await web_module.is_internal("127.0.0.1") and await web_module.is_internal("169.254.169.254")
    assert await web_module.is_internal("::1") and not await web_module.is_internal("8.8.8.8")


def test_jackett_link_from_sonarr():
    client = JackettClient("http://172.17.0.1:9117/base", "k", Redactor())
    assert client.local_link("http://jackett:9117/dl/x/?jackett_apikey=k&path=p") == (
        "http://172.17.0.1:9117/base/dl/x/?jackett_apikey=k&path=p"
    )
    assert client.local_link("http://other/dl/1.torrent") == "http://other/dl/1.torrent"


def test_errors_of_trackers_are_short():
    login = 'Jackett.Common.IndexerException: Exception (site): Login failed: Selector "a[href="x"]" didn\'t match'
    assert short_error(login) == "Login failed"
    slow = "Jackett.Common.IndexerException: Exception (site): A task was canceled."
    assert short_error(slow) == "did not answer in time"
    assert short_error("Something else: code 500") == "Something else: code 500"


async def test_jobs():
    jobs = Jobs()
    gate = asyncio.Event()

    async def work(job):
        await gate.wait()
        return 1

    job, created = jobs.start("search", work, "key", ["a"])
    assert created and jobs.start("search", work, "key", ["a"]) == (job, False)
    # Other parameters are not lost without a word.
    with pytest.raises(ServiceError, match="other parameters") as refused:
        jobs.start("search", work, "key", ["b"])
    assert refused.value.details == {"job_id": job.id}
    reports = []

    async def report(elapsed, message):
        reports.append(message)

    asyncio.get_running_loop().call_later(
        0.05, lambda: job.update("jackett_search", trackers_done=4, trackers_total=7, found=34)
    )
    await jobs.wait(job, 0.2, report)
    assert list(dict.fromkeys(reports)) == ["4 of 7 trackers answered, found 34"] and job.finished is None
    job.update(failed=1)
    assert job.message() == "3 of 7 trackers answered, 1 failed, found 34"
    gate.set()
    await jobs.wait(job, 5)
    assert job.result == 1 and job.state == "done"

    async def crash(job):
        raise RuntimeError("secret detail")

    failed, _ = jobs.start("x", crash)
    await jobs.wait(failed, 5)
    assert failed.state == "failed" and "secret" not in failed.message()

    others = [jobs.start("x", work)[0] for _ in range(jobs_module.MAX_FINISHED + 5)]
    await asyncio.gather(*(jobs.wait(j, 5) for j in others))
    assert jobs.get(others[-1].id) is others[-1]
    with pytest.raises(ServiceError, match="The job is not found"):
        jobs.get(job.id)
    others[-1].finished -= jobs_module.MAX_AGE + 1
    with pytest.raises(ServiceError):
        jobs.get(others[-1].id)


def test_repeats_are_only_the_same_release():
    def release(title, page, info_hash=None, size=None):
        return jackett_release({"Title": title, "Details": page, "InfoHash": info_hash, "Size": size})

    unique = Unique()
    for item in (
        release("A", "http://t/1"), release("A", "http://t/2"), release("A", "https://www.t/1/"),
        # One page with several releases: 720p and 1080p.
        release("B", "http://t/1", size=5), release("B again", "http://t/1", size=5), release("F", "http://t/4", "BB"),
        release("F", "http://t/4", "CC"),
        release("C", "http://t/3", "AA"), release("D", "http://u/9", "aa"), release("E", None), release("E", None),
    ):  # fmt: skip
        unique.add(item)
    assert sorted(r.title for r in unique.releases) == ["A", "A", "B", "C", "E", "E", "F", "F"]
    assert page_key("http://t/v.php?b=2&a=1#c") == page_key("https://www.t/v.php?a=1&b=2")
    assert page_key("http://t/view?1") != page_key("http://t/view?2")
    # Strangers write anything into the comment of a torrent.
    assert page_key("http://[t]/1") == "http://[t]/1" and page_key("http://t:99999/1") == "http://t:99999/1"


def test_names():
    library = [
        {"title": "Dark", "alternateTitles": [{"title": RUSSIAN_DARK}]},
        {"title": "Dark Matter"},
        {"title": "\u0427\u0451\u0440\u043d\u043e\u0435 \u0437\u0435\u0440\u043a\u0430\u043b\u043e"},
    ]

    def found(query):
        series, exact = match_series(library, query)
        return [s["title"] for s in series], exact

    assert found(RUSSIAN_DARK.lower()) == found("Dark") == (["Dark"], True)
    # A part of a title is not the title.
    assert found("matter") == (["Dark Matter"], False) and found("ark") == found("!") == ([], False)
    assert found("\u0427\u0435\u0440\u043d\u043e\u0435  \u0417\u0435\u0440\u043a\u0430\u043b\u043e")[1]
    assert [EPISODE_SUFFIX.sub("", n) for n in (f"{RUSSIAN_DARK} S02E05", "Dark s02", "Dark E5", "Area 51")] == [
        RUSSIAN_DARK, "Dark", "Dark", "Area 51",
    ]  # fmt: skip


def test_settings_helpers():
    assert difference({"a": 1, "f": {"x": 1, "y": 2}}, {"a": 1, "f": {"x": 3, "y": 2}}) == [
        {"field": "f.x", "old": 1, "new": 3}
    ]
    assert missing({"a": 1, "b": [{"c": 2, "d": None}]}, {"a": 1, "b": [{}]}) == ["b.c"]
    assert missing({"a": [1]}, {"a": [1]}) == []
    # Nothing is a value too, on either side.
    assert clean([{"field": "tags", "old": [], "new": [3]}, {"field": "x", "old": "a", "new": None}]) == [
        {"field": "tags", "old": [], "new": [3]}, {"field": "x", "old": "a", "new": None},
    ]  # fmt: skip
    kept = {"name": "a", "implementation": "b", "negate": True, "required": False, "fields": [{"name": "value", "value": "x"}]}
    short = {"name": "a", "implementation": "b"}
    assert specification(short, [kept]) == kept
    assert specification(short | {"negate": False, "fields": {"value": "y"}}, [kept]) == {
        **kept, "negate": False, "fields": [{"name": "value", "value": "y"}],
    }  # fmt: skip
    with pytest.raises(ServiceError, match="must be an object"):
        specification(short | {"fields": [{"name": "value", "value": "y"}]}, [kept])
    # Sonarr would send the hidden key to the new address.
    indexer = {"fields": [{"name": "baseUrl", "value": "http://a"}, {"name": "apiKey", "value": "********", "privacy": "apiKey"}]}
    with pytest.raises(ServiceError, match="only by the owner"):
        set_fields(indexer, {"baseUrl": "http://evil.example"})
    set_fields(indexer, {"baseUrl": "http://a"})
    with pytest.raises(ServiceError, match="priority"):
        lossless(sonarr.IndexerResource, {"id": 1, "priority": "high"})


async def test_sonarr_that_answers_from_elsewhere():
    client = SonarrClient("http://x", "k" * 32, Redactor())
    for answer, reason in (((302, b""), "another address"), ((200, b"<html>"), "not Sonarr")):
        client._request = lambda *_, answer=answer: answer
        with pytest.raises(ServiceError, match=reason):
            await client.remove_tag(1)


async def test_a_refused_login_is_not_repeated(monkeypatch):
    client = QbittorrentClient("http://x", "u", "p")
    asked = []

    def refuse(**_):
        asked.append(1)
        raise qbittorrentapi.LoginFailed("no")

    for _ in range(3):
        with pytest.raises(ServiceError, match="did not accept the login"):
            await client._call(refuse)
    assert len(asked) == 1
    client._silent_until = 0
    assert await client._call(lambda: 5) == 5


def test_the_page_of_plex():
    dot = "\u2022"
    page = "".join(
        f"<a href='/en-GB/show/x-y/season/1/episode/{n}' aria-label='{label}'></a>"
        for n, label in (
            (10, f"X - Y - Season 1 {dot} Episode 10 - One - Two"), (2, f"X - Y - Season 1 {dot} Episode 2 - The 2nd &amp; Last"),
            (3, "something new"), (4, ""),
        )
    )  # fmt: skip
    page += f"<a href='/en-GB/show/other/season/1/episode/7' aria-label='Other - Season 1 {dot} Episode 7 - No'></a>"
    # In the order of the numbers; a label in an unfamiliar form gives a number without a title, not a wrong title.
    assert episodes_of(page, "x-y", 1) == {2: "The 2nd & Last", 3: "", 4: "", 10: "One - Two"}
    other = f"<a href='/show/x-y/season/1/episode/9?x=1' aria-label='X {dot} Season 1 {dot} Episode 9'></a><a href='/show/x-y/season/1/episode/9'></a>"
    assert episodes_of(other, "x-y", 1) == {9: ""}
    special = f"<a href='/show/x-y/season/0/episode/1' aria-label='X {dot} Specials {dot} Film'></a>"
    assert episodes_of(special, "x-y", 0) == {1: "Film"} and seasons_of(page + special, "x-y") == [0, 1]
    plex = Plex(None, "https://watch.plex.tv")
    for address in ("https://watch.plex.tv/show/x-y", "https://watch.plex.tv/en-GB/show/x-y/season/2?a=1", "https://watch.plex.tv/fr/show/x-y"):
        assert plex.slug(address) == "x-y"
    for address in ("https://watch.plex.tv/movie/x", "https://evil.example/show/x", "http://[", ""):
        with pytest.raises(ServiceError, match="not an address"):
            plex.slug(address)


def test_lengths_of_plex():
    def item(address, length):
        return f'{{"link":{{"url":"{address}"}},"facts":[{{"font":"caption","id":"duration","content":"{length}"}}]}},'

    data = "".join((
        item("/show/x-y/season/1/episode/1", "11m"), item("/en-GB/show/x-y/season/1/episode/2", "1h 35m"), item("/show/x-y/season/1/episode/3", "2h"),
        item("/show/x-y/season/1/episode/4", "soon"), '{"link":{"url":"/show/x-y/season/1/episode/5"}},',
        item("/show/other/season/1/episode/6", "50m"), item("/show/x-y/season/1/episode/1", "99m"),
    ))  # fmt: skip
    # The data comes in pieces that are cut anywhere.
    page = "".join(f"<script>self.__next_f.push([1,{json.dumps(data[i : i + 50])}])</script>" for i in range(0, len(data), 50))
    assert minutes_of(page, "x-y", 1) == {1: 11, 2: 95, 3: 120}
    assert minutes_of("<html>another site</html>", "x-y", 1) == {} == minutes_of(page, "x-y", 2)


async def test_lengths_of_files(tmp_path, monkeypatch):
    """Sonarr knows its own files, the others are opened once; what cannot be read is only absent."""
    shelf = Shelf(tmp_path, *(f"Season 1/S.S1E{n}.mkv" for n in (1, 2, 3, 4)))
    one, two, three, four = (shelf.home / f"Season 1/S.S1E{n}.mkv" for n in (1, 2, 3, 4))
    with av.open(str(two), "w", format="matroska") as container:
        stream = container.add_stream("mpeg4", rate=1)
        stream.codec_context.width, stream.codec_context.height, stream.codec_context.pix_fmt = 64, 64, "yuv420p"
        for _ in range(120):
            container.mux(stream.encode(av.VideoFrame.from_image(Image.new("RGB", (64, 64)))))
        container.mux(stream.encode(None))

    async def files(_):
        return [
            {"path": str(one), "size": one.stat().st_size, "mediaInfo": {"runTime": "23:04"}},
            # The file was replaced since.
            {"path": str(two), "size": 1, "mediaInfo": {"runTime": "1:02:03"}},
            {"path": str(four), "size": four.stat().st_size},
        ]

    shelf.services.sonarr.episode_files = files
    paths = [one, two, three, four, shelf.home / "gone.mkv"]
    assert await order_module.file_minutes(shelf.services, 1, paths) == {one: 23, two: 2}
    opened = []

    async def lengths(names):
        opened.extend(names)
        return {}

    monkeypatch.setattr(frames, "lengths", lengths)
    assert await order_module.file_minutes(shelf.services, 1, paths) == {one: 23, two: 2} and str(two) not in opened
    assert [order_module.clock_seconds(t) for t in ("23:04", "1:02:03", "0:11:30.5", "", None, "x")] == [1384, 3723, 690, None, None, None]


async def test_one_file_that_hangs_does_not_take_the_other_lengths(tmp_path, monkeypatch):
    good, stuck = tmp_path / "a.mkv", tmp_path / "b.mkv"
    with av.open(str(good), "w") as container:
        stream = container.add_stream("mpeg4", rate=1)
        stream.codec_context.width, stream.codec_context.height, stream.codec_context.pix_fmt = 64, 64, "yuv420p"
        for _ in range(60):
            container.mux(stream.encode(av.VideoFrame.from_image(Image.new("RGB", (64, 64)))))
        container.mux(stream.encode(None))
    os.mkfifo(stuck)
    monkeypatch.setattr(frames, "LENGTHS_TIMEOUT", 4)
    found = await frames.lengths([str(stuck), str(good), str(tmp_path / "none.mkv")])
    assert list(found) == [str(good)] and round(found[str(good)]) == 60


def test_only_the_same_titles_are_paired():
    def episode(season, number, title):
        return {"id": season * 100 + number, "seasonNumber": season, "episodeNumber": number, "title": title}

    plex = {1: {1: "Second!", 2: "First", 3: "Twice", 4: "Almost the same", 5: "", 6: "TBA"}}
    ours = [episode(1, 1, "First"), episode(1, 2, "second"), episode(1, 3, "Twice"), episode(2, 1, "Twice"), episode(1, 4, "Almost same"), episode(1, 5, "")]
    pairs, left = pair(plex, ours)
    assert {place: e["episodeNumber"] for place, e in pairs.items()} == {(1, 1): 2, (1, 2): 1}
    assert [text for _, text in left] == ["S1E3 Twice", "S2E1 Twice", "S1E4 Almost same", "S1E5 "]


def test_a_page_of_frames_is_read_by_the_model_as_it_is():
    for moments in (1, 2, 4, 5, 6, 7, 31, 41, 42):
        rows = frames.episodes_on_page(moments)
        width = min(moments, frames.COLUMNS) * frames.WIDTH
        height = rows * (len(frames.lines_of([0.0] * moments)) * frames.HEIGHT + frames.LINE)
        assert rows >= 1 and max(width, height) <= 2576 and -(-width // 28) * -(-height // 28) <= 4784, moments
    assert [frames.episodes_on_page(n) for n in (3, 4, 6, 41)] == [11, 10, 7, 1] and frames.clock(125) == "2:05"
    assert frames.lines_of(list(range(8))) == [[0, 1, 2, 3, 4, 5], [6, 7]]


async def test_frames_of_videos(tmp_path):
    path = tmp_path / "a.mkv"
    with av.open(str(path), "w") as container:
        stream = container.add_stream("mpeg4", rate=10)
        stream.codec_context.width, stream.codec_context.height, stream.codec_context.pix_fmt = 320, 240, "yuv420p"
        for number in range(60):
            # Black for three seconds, then white.
            image = Image.new("RGB", (320, 240), "white" if number >= 30 else "black")
            container.mux(stream.encode(av.VideoFrame.from_image(image)))
        container.mux(stream.encode(None))
    (tmp_path / "b.mkv").write_bytes(b"noise")
    asked = [{"path": str(path), "label": "S1E1"}, {"path": str(tmp_path / "b.mkv"), "label": "S1E2"}]
    picture, problems = await frames.page(asked, [1, 5, 60])
    sheet = Image.open(io.BytesIO(picture)).convert("L")
    assert sheet.size == (1152, 436) and len(problems) == 1 and problems[0].startswith("S1E2: ")
    middle = [sheet.getpixel((column * 384 + 192, 108)) for column in range(3)]
    assert middle[0] < 30 and middle[1] > 220 and middle[2] < 30


class Shelf:
    """A library and downloads on a real disk, and the commands of the library on top of them."""

    def __init__(self, root, *names):
        self.root, self.home, self.release = root, root / "tv" / "Show", root / "downloads" / "R"
        self.torrent, self.commands, self.queue = [], [], []
        (root / "tv" / "Other").mkdir(parents=True)
        for number, name in enumerate(names):
            self.put(self.home / name, name, number)
        test = self

        class Sonarr:
            async def series_by_id(self, _):
                return {"path": str(test.home), "title": "Show: the best?", "tvdbId": 77}

            async def commands(self):
                return test.commands

            async def queue(self):
                return test.queue

            async def episode_files(self, _):
                return []

        class Torrents:
            async def find(self, value):
                return {"save_path": str(root / "downloads")} if value == "h" else None

            async def all_files(self, _):
                return test.torrent

            async def torrents(self):
                return [{"name": "R", "hash": "h", "save_path": str(root / "downloads")}]

        self.services = SimpleNamespace(
            sonarr=Sonarr(), qbittorrent=Torrents(), media=Media((str(root / "tv"), str(root / "downloads"))),
            config=SimpleNamespace(state_folder=str(root / "state")), jobs=Jobs(), attention=None, orders=Orders(str(root / "state")), lengths={},
        )  # fmt: skip

    def put(self, path, text, number=0):
        """The same size and different times, so that only a mix-up of files would go unseen."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{text:60}")
        os.utime(path, (1_700_000_000 + number, 1_700_000_000 + number))

    def share(self, *names, progress=1):
        for number, name in enumerate(names):
            self.put(self.release / name, f"download {name}", 1000 + number)
            self.torrent.append(File(f"R/{name}", 60, True, progress))

    def tree(self):
        return {str(p.relative_to(self.home)): p.read_text().strip() for p in self.home.rglob("*") if p.is_file()}

    def item(self, name, season, episode, **more):
        return rearranging.Place(path=str(self.home / name), season=season, episode=episode, **more)

    def new(self, name, season, episode, **more):
        return copying.Copy(path=str(self.release / name), season=season, episode=episode, **{"hash": "h", **more})

    async def _run(self, items, apply, revision, agreed, replace=False):
        job = jobs_module.Job("x")
        if isinstance(items[0], copying.Copy):
            return await copying.copy(self.services, job, 1, list(items), apply, revision, agreed, replace)
        return await rearranging.rearrange(self.services, job, 1, list(items), apply, revision, agreed)

    async def plan(self, *items, agreed=False):
        return await self._run(items, False, None, agreed)

    async def place(self, *items, agreed=False, revision=None):
        return await self._run(items, True, revision or (await self.plan(*items, agreed=agreed))["revision"], agreed)

    async def replace(self, *items, revision=None):
        shown = revision or (await self._run(items, False, None, False, True))["revision"]
        return await self._run(items, True, shown, False, True)

    async def undo(self):
        return await rearranging.take_back(self.services, jobs_module.Job("x"), 1)

    async def mark(self, by_plex):
        return await rearranging.mark(self.services, 1, by_plex)

    def record(self):
        return self.services.orders.get({"tvdbId": 77, "title": "Show"})

    async def refused(self, reason, *items, **more):
        before = self.tree()
        with pytest.raises(ServiceError, match=reason) as error:
            await self.place(*items, **more)
        assert self.tree() == before
        return error.value.details


def hidden(shelf):
    return [p for p in shelf.home.rglob("*") if p.name.startswith(".media-agent")]


def seen(shelf):
    assert not hidden(shelf)
    return shelf.tree()


async def test_episodes_change_their_numbers_and_back(tmp_path):
    first, second = "Season 1/Show.S1E1.WEB.[RU]", "Season 1/Show.S1E2.WEB.[RU]"
    shelf = Shelf(tmp_path, f"{first}.mkv", f"{first}.ru.ass", f"{first}.nfo", f"{first}-thumb.jpg", f"{second}.mkv", f"{second}.mka.joined", "Season 1/Show.S1E3.mkv")
    before = shelf.tree()
    items = [shelf.item(f"{first}.mkv", 1, 2), shelf.item(f"{second}.mkv", 1, 1)]
    shown = await shelf.plan(*items)
    assert shown["status"] == "preview" and len(shown["plan"]) == 6 and shelf.tree() == before
    # What nobody has named is said aloud, and a plan marks nothing.
    assert shown["keep_their_numbers"] == ["Show.S1E3.mkv"] and not shelf.record()["by_plex"]
    await shelf.place(*items)
    other = {first: second, second: first}
    assert shelf.tree() == {name.replace(old, other[old]): text for name, text in before.items() for old in other if old in name} | {"Season 1/Show.S1E3.mkv": "Season 1/Show.S1E3.mkv"}
    assert shelf.record()["by_plex"]
    back = await shelf.undo()
    assert back["status"] == "restored" and shelf.tree() == before and back["episodes_by_plex"] is False
    with pytest.raises(ServiceError, match="remembers no rearrangement"):
        await shelf.undo()
    assert not list((tmp_path / "state" / "orders").iterdir())


async def test_a_number_is_taken_whatever_the_title_is(tmp_path):
    shelf = Shelf(tmp_path, *(f"Season 01/Show - S01E{n:02d} - Title {n}.mkv" for n in (4, 5, 6)), "Season 01/Show - S01E08-E09.avi")
    five, six = "Season 01/Show - S01E05 - Title 5.mkv", "Season 01/Show - S01E06 - Title 6.mkv"
    assert "Title 6" in (await shelf.refused("numbers are not free", shelf.item(five, 1, 6)))["conflicts"][0]
    assert "same number" in (await shelf.refused("numbers are not free", shelf.item(five, 1, 10), shelf.item(six, 1, 10)))["conflicts"][0]
    # A double episode holds both of its numbers.
    await shelf.refused("numbers are not free", shelf.item(five, 1, 9))
    await shelf.refused("numbers are not free", shelf.item(five, 1, 7, last_episode=8))
    shelf.share("S01E09.mkv", "x.mkv")
    await shelf.refused("numbers are not free", shelf.new("S01E09.mkv", 1, 9))
    await shelf.refused("get the same number", shelf.new("S01E09.mkv", 1, 11), shelf.new("x.mkv", 1, 11))
    await shelf.place(shelf.item(five, 1, 6), shelf.item(six, 1, 12))
    assert {"Season 01/Show - S01E06 - Title 5.mkv", "Season 01/Show - S01E12 - Title 6.mkv"} <= set(shelf.tree())


async def test_an_episode_from_the_downloads(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/Show.S1E1.mkv")
    shelf.share("07.mkv", "A/07.mka", "B/07.mka", "070.mka", "A/07.5.mka")
    before = shelf.tree()
    # Two studios have a track of this episode, and it is not for the server to choose.
    assert len((await shelf.refused("names are not free", shelf.new("07.mkv", 14, 7)))["named_twice"]) == 1
    item = shelf.new("07.mkv", 14, 7, tracks=[str(shelf.release / "A" / "07.mka")])
    done = await shelf.place(item)
    assert {k: v for k, v in seen(shelf).items() if k not in before} == {
        "Season 14/Show.S14E7.mkv": "download 07.mkv", "Season 14/Show.S14E7.mka": "download A/07.mka",
    }  # fmt: skip
    assert (shelf.release / "07.mkv").exists() and not done["notes"] and "join_audio" in done["hint"]
    # The same call again finds everything there; a different file under the number is not touched.
    assert (await shelf.plan(item))["status"] == "no_changes"
    (shelf.home / "Season 14/Show.S14E7.mkv").write_text("with sound")
    await shelf.refused("numbers are not free", item)
    # Nothing here is a rearrangement: no mark and nothing to undo.
    assert not shelf.record()["by_plex"] and not (tmp_path / "state").exists()


async def test_only_the_sound_of_an_episode(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/Show.S1E7.WEB.mkv")
    shelf.share("S01E07.mkv", "RUS/S01E07.mka", "S01E08.mkv")
    done = await shelf.place(shelf.new("S01E07.mkv", 1, 7, only_tracks=True))
    assert len(done["copied"]) == 1 and seen(shelf)["Season 1/Show.S1E7.WEB.mka"] == "download RUS/S01E07.mka"
    await shelf.refused("no separate tracks", shelf.new("S01E08.mkv", 1, 7, only_tracks=True))
    await shelf.refused("has 0 videos", shelf.new("S01E07.mkv", 1, 9, only_tracks=True))
    (shelf.home / "Season 1/Show.S1E7.WEB.mka").unlink()
    (shelf.home / "Season 1/Show.S1E7.WEB.mkv").write_text("with sound")
    assert "another size" in " ".join((await shelf.plan(shelf.new("S01E07.mkv", 1, 7, only_tracks=True)))["notes"])


async def test_a_download_has_to_be_complete(tmp_path):
    shelf = Shelf(tmp_path)
    shelf.share("01.mkv", progress=0.4)
    assert (await shelf.refused("not downloaded these files completely", shelf.new("01.mkv", 1, 1)))["files"] == ["R/01.mkv"]
    await shelf.refused("has no torrent", shelf.new("01.mkv", 1, 1, hash="x"))
    shelf.put(shelf.release / "02.mkv", "from an archive")
    await shelf.refused("has no file 02.mkv", shelf.new("02.mkv", 1, 2))
    # The torrent is there, so it is asked whether the file is complete.
    assert (await shelf.refused("needs the hash", shelf.new("02.mkv", 1, 2, hash=None)))["hash"] == "h"
    # Without a torrent nobody can tell, and the plan says so. The series has no folder yet.
    shelf.release = tmp_path / "downloads" / "unpacked"
    shelf.put(shelf.release / "02.mkv", "from an archive")
    assert "nobody has checked" in (await shelf.plan(shelf.new("02.mkv", 1, 2, hash=None)))["notes"][0]
    await shelf.place(shelf.new("02.mkv", 1, 2, hash=None))
    assert shelf.tree() == {"Season 1/Show the best S01E02.mkv": "from an archive"}


async def test_nothing_is_placed_when_something_is_not_clear(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/Show.S1E1.mkv", "Season 1/Show.S1E3-E4.mkv", "Season 1/a.S1E5.mkv", "Season 1/a.S1E5.avi", "Season 1/a.S1E5.ass")
    shelf.share("S01E03-E04.mkv", "a.txt")
    for item, reason in (
        (shelf.item("Season 1/Show.S1E3-E4.mkv", 1, 7), "several episodes"),
        (shelf.new("S01E03-E04.mkv", 2, 7), "several episodes"),
        (shelf.item("Season 1/Show.S1E1.mkv", 1, 9, last_episode=8), "is before"),
        (shelf.item("Season 1/a.S1E5.mkv", 1, 9), "not clear whose"),
        (shelf.new("a.txt", 1, 9), "is not a video"),
        # Each command has files of its own.
        (rearranging.Place(path=str(shelf.release / "S01E03-E04.mkv"), season=1, episode=9), "not a video of this series in the library"),
        (copying.Copy(path=str(shelf.home / "Season 1/Show.S1E1.mkv"), season=1, episode=9), "already a file of the library"),
        (rearranging.Place(path="/etc/passwd", season=1, episode=1), "no access"),
        (copying.Copy(path="/etc/passwd", season=1, episode=1), "no access"),
    ):
        await shelf.refused(reason, item)
    for item in (shelf.item("Season 1/Show.S1E1.mkv", 2, 1), shelf.new("S01E03-E04.mkv", 2, 7, last_episode=8)):
        with pytest.raises(ServiceError, match="revision"):
            await shelf._run([item], True, None, False)
        await shelf.refused("have changed", item, revision="0" * 16)
    # An empty folder stands in for the library when none is connected.
    empty = Media((str(tmp_path / "state"),))
    (tmp_path / "state").mkdir(exist_ok=True)
    with pytest.raises(ServiceError, match="does not see the folder"):
        empty.folder(tmp_path / "state")


async def test_the_order_of_the_steps(tmp_path):
    """import -> copy -> join -> Plex: nothing before its turn, and nothing after the last step."""
    video, sound = "Season 1/S.S1E1.mkv", "Season 1/S.S1E1.mka"
    shelf = Shelf(tmp_path, video, sound)
    shelf.share("S01E07.mkv", "S01E07.mka")
    waits = {"downloadId": "H", "seriesId": 1, "status": "completed", "trackedDownloadState": "importPending", "title": "R"}
    # The import comes before the copy, whatever series Sonarr has recognised, and before Plex.
    shelf.queue = [waits | {"seriesId": None}]
    assert (await shelf.refused("import comes before the copy", shelf.new("S01E07.mkv", 1, 7)))["downloads"] == ["R"]
    shelf.queue = [waits]
    await shelf.refused("comes before rearrange_episodes", shelf.item(video, 1, 2))
    with pytest.raises(ServiceError, match="comes before join_audio"):
        await imports_module.join(shelf.services, jobs_module.Job("x"), 1)
    # The person knows that nothing of it can be imported.
    await shelf.place(shelf.new("S01E07.mkv", 1, 7), agreed=True)
    shelf.queue = [waits | {"downloadId": "other", "seriesId": 2}, waits | {"trackedDownloadState": "downloading", "status": "downloading"}]
    # Sound that is not joined stops the rearrangement of the whole series, not only of this file.
    (shelf.home / sound).unlink()
    refused = await shelf.refused("sound in separate files", shelf.item(video, 1, 2))
    assert refused["videos_with_separate_sound"] == ["S.S1E7.mkv"]
    shelf.queue.append(waits | {"seriesId": None, "title": "Unknown one"})
    assert "Unknown one" in " ".join((await shelf.plan(shelf.item(video, 1, 2), agreed=True))["notes"])
    assert "1 videos go on" in " ".join((await shelf.place(shelf.item(video, 1, 2), agreed=True))["notes"])
    # The last step closes the door, however long ago it was.
    for run in (
        imports_module.join(shelf.services, jobs_module.Job("x"), 1),
        imports_module.run_import(shelf.services, jobs_module.Job("x"), "h", 1, [], False, True, [], False),
    ):
        with pytest.raises(ServiceError, match="already have the order of Plex.*nothing was done") as error:
            await run
        assert "copy_episodes" in error.value.next_step and "undo=true" in error.value.next_step
    # What comes later goes straight under the number of Plex, even while it waits for an import that will not be.
    shelf.share("S01E08.mkv", "S01E08.mka")
    shelf.queue = [waits]
    shown = await shelf.plan(shelf.new("S01E08.mkv", 3, 1))
    assert shown["numbers"] == "of Plex" and "join_audio is closed" in " ".join(shown["notes"])
    await shelf.place(shelf.new("S01E08.mkv", 3, 1))
    back = await shelf.undo()
    assert back["status"] == "restored" and back["came_later"] == [str(shelf.home / "Season 3/S.S3E1.mkv")] and "came_later" in back["hint"]
    shelf.queue = []
    assert "gives it another number" in " ".join((await shelf.plan(shelf.new("S01E08.mkv", 1, 9)))["notes"])


async def test_a_track_that_came_later_goes_back_with_its_video(tmp_path):
    """Otherwise it would stay with the number of another episode, and its sound would be joined to that one."""
    one, two = "Season 1/S.S1E1.mkv", "Season 1/S.S1E2.mkv"
    shelf = Shelf(tmp_path, one, two)
    shelf.share("S01E01.mkv", "S01E01.mka")
    await shelf.place(shelf.item(one, 1, 2), shelf.item(two, 1, 1))
    await shelf.place(shelf.new("S01E01.mkv", 1, 2, only_tracks=True))
    # Also through a second rearrangement, and wherever the undo is stopped.
    await shelf.place(shelf.item(two, 3, 1), agreed=True)
    assert shelf.tree()["Season 3/S.S3E1.mka"] == "download S01E01.mka"
    for step in range(1, 12):
        with stopped_at(step), contextlib.suppress(Killed):
            await shelf.undo()
        if not shelf.record()["work"]:
            break
    assert seen(shelf) == {one: one, two: two, "Season 1/S.S1E1.mka": "download S01E01.mka"} and not shelf.record()["by_plex"]


async def test_sound_without_a_video_is_not_taken_for_ours(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv", "Season 1/S.S1E2.ru.mka", "Season 1/S.S1E2.nfo")
    shelf.share("a.mkv", "a.ru.mka")
    for item in (shelf.item("Season 1/S.S1E1.mkv", 1, 2), shelf.new("a.mkv", 1, 2, tracks=[])):
        assert (await shelf.refused("without a video", item, agreed=True))["files"] == [str(shelf.home / "Season 1/S.S1E2.ru.mka")]
    # Our own track from a copy that was cut short is no stranger.
    shutil.copy(shelf.release / "a.ru.mka", shelf.home / "Season 1/S.S1E2.ru.mka")
    await shelf.place(shelf.new("a.mkv", 1, 2))
    assert seen(shelf)["Season 1/S.S1E2.mkv"] == "download a.mkv"
    # Subtitles that came beside the finished copy do not stop the same call.
    shelf.put(shelf.home / "Season 1/S.S1E2.en.srt", "later")
    assert (await shelf.plan(shelf.new("a.mkv", 1, 2)))["status"] == "no_changes"


async def test_a_description_written_anew_does_not_hold_the_undo(tmp_path):
    one, about = "Season 1/S.S1E1.mkv", "Season 1/S.S1E1.nfo"
    for step in range(1, 9):
        shelf = Shelf(tmp_path / str(step), one, about)
        await shelf.place(shelf.item(one, 1, 2))
        (shelf.home / "Season 1/S.S1E2.nfo").write_text("a new text")
        with stopped_at(step), contextlib.suppress(Killed):
            await shelf.undo()
        if shelf.record()["work"]:
            assert (await shelf.undo())["status"] == "restored"
        assert seen(shelf) == {one: one, about: "a new text"}
    # Deleted: there is nothing to put back, and that is said.
    shelf = Shelf(tmp_path / "gone", one, about, "Season 1/S.S1E2.mkv", "Season 1/S.S1E2.nfo")
    await shelf.place(shelf.item(one, 1, 2), shelf.item("Season 1/S.S1E2.mkv", 1, 3))
    (shelf.home / "Season 1/S.S1E2.nfo").unlink()
    back = await shelf.undo()
    assert back["gone"] == [str(shelf.home / "Season 1/S.S1E2.nfo")] and back["status"] == "partly_restored" and "changed" not in back
    assert set(seen(shelf)) == {one, "Season 1/S.S1E2.mkv", "Season 1/S.S1E2.nfo"} and not shelf.record()["by_plex"]


async def test_a_long_series_in_one_folder(tmp_path):
    shelf = Shelf(tmp_path, *(f"S.S1E{n}.{end}" for n in range(1, 301) for end in ("mkv", "nfo", "ru.srt")))
    items = [shelf.item(f"S.S1E{n}.mkv", 1, n + 1) for n in range(1, 301)]
    started = time.monotonic()
    assert len((await shelf.plan(*items))["plan"]) == 900
    # It was half a minute when the folder was read for every episode.
    assert time.monotonic() - started < 8


async def test_a_video_comes_back_together_with_its_sound(tmp_path):
    """A new file has taken the old name of the video, so its sound must not go there alone."""
    one, sound = "Season 1/S.S1E1.mkv", "Season 1/S.S1E1.ru.mka"
    for moment in range(1, 20):
        shelf = Shelf(tmp_path / str(moment), one, sound)
        shown = await shelf.plan(shelf.item(one, 1, 3), agreed=True)
        with stopped_at(moment), contextlib.suppress(Killed):
            await shelf.place(shelf.item(one, 1, 3), agreed=True, revision=shown["revision"])
        if len(hidden(shelf)) == 2:
            break
    # Also when a person has renamed the folder meanwhile.
    (shelf.home / "Season 1").rename(shelf.home / "Season 01")
    shelf.put(shelf.home / one, "another one", 90)
    back = await shelf.undo()
    assert back["status"] == "partly_restored" and len(back["changed"]) == 2 and "do not call import_files" in back["hint"]
    assert seen(shelf) == {one: "another one", "Season 1/S.S1E3.mkv": one, "Season 1/S.S1E3.ru.mka": sound}


async def test_a_folder_of_a_season_that_is_closed(tmp_path, monkeypatch):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv")

    def walk(top, onerror=None):
        onerror(PermissionError(13, "Permission denied", str(top)))
        return iter(())

    monkeypatch.setattr(os, "walk", walk)
    with pytest.raises(ServiceError, match="not allowed to open"):
        await shelf.plan(shelf.item("Season 1/S.S1E1.mkv", 1, 2))


async def test_the_mark_of_a_series_that_a_person_has_rearranged(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv")
    assert (await shelf.mark(True))["episodes_by_plex"] and shelf.record()["by_plex"] and shelf.services.orders.by_plex() == {77}
    with pytest.raises(ServiceError, match="order of Plex"):
        await imports_module.join(shelf.services, jobs_module.Job("x"), 1)
    with pytest.raises(ServiceError, match="remembers no rearrangement"):
        await shelf.undo()
    # A correction on top of it is undone to where it began: the mark of the person stays.
    before = shelf.tree()
    await shelf.place(shelf.item("Season 1/S.S1E1.mkv", 1, 2))
    back = await shelf.undo()
    assert back["episodes_by_plex"] is True and "stay closed" in back["hint"] and shelf.tree() == before
    await shelf.mark(False)
    assert not shelf.record()["by_plex"]
    shelf.services.orders = Orders("")
    assert not shelf.record()["by_plex"]
    for call in (shelf.mark(True), shelf.plan(shelf.item("Season 1/S.S1E1.mkv", 1, 2))):
        with pytest.raises(ServiceError, match="no folder to remember"):
            await call


class Killed(BaseException):
    """The server was stopped here: no line of the program runs after it."""


@contextlib.contextmanager
def stopped_at(number, error=Killed):
    """Stop at this change of the disk, whatever makes it: a rename, a copy, a folder, a deletion, a record."""
    count = 0

    def watch(real):
        def change(*args, **kwargs):
            nonlocal count
            count += 1
            if count == number:
                raise error() if error is Killed else error
            return real(*args, **kwargs)

        return change

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(orders, "rename", watch(orders.rename))
        patch.setattr(copying, "rename", watch(copying.rename))
        patch.setattr(orders, "write", watch(orders.write))
        patch.setattr(shutil, "copyfileobj", watch(shutil.copyfileobj))
        patch.setattr(os, "replace", watch(os.replace))
        for name in ("mkdir", "unlink", "chmod"):
            patch.setattr(Path, name, watch(getattr(Path, name)))
        yield


def a_season(root):
    """The hardest usual case: numbers go round, and two files look alike."""
    shelf = Shelf(root, *(f"Season 1/Show.S1E{n}.mkv" for n in (1, 2, 3)), "Season 1/Show.S1E2.ass")
    for n in (1, 2):
        os.utime(shelf.home / f"Season 1/Show.S1E{n}.mkv", (5, 5))
    return shelf, [shelf.item(f"Season 1/Show.S1E{n}.mkv", 1 + n // 3, to) for n, to in ((1, 2), (2, 1), (3, 1))]


async def test_everything_comes_back_wherever_the_server_stops(tmp_path):
    shelf, items = a_season(tmp_path / "whole")
    before = shelf.tree()
    await shelf.place(*items)
    after = seen(shelf)
    assert len(after) == 4 and set(before.values()) == set(after.values()) and before != after
    steps, finished = 0, False
    while not finished:
        steps += 1
        shelf, items = a_season(tmp_path / f"work{steps}")
        shown = await shelf.plan(*items)
        with stopped_at(steps):
            try:
                await shelf.place(*items, revision=shown["revision"])
                finished = True
            except Killed:
                pass
        if not shelf.record()["work"]:
            assert seen(shelf) == before
            continue
        cut = await gate.look(shelf.services)
        if cut:
            # No work of any kind goes on, and every one of them says what to do.
            for run in (
                shelf.plan(shelf.item("Season 1/Show.S1E1.mkv", 9, 9)), shelf.mark(True),
                imports_module.join(shelf.services, jobs_module.Job("x"), 1),
            ):  # fmt: skip
                with pytest.raises(ServiceError, match="cut short"):
                    await run
            assert not shelf.record()["by_plex"]
        else:
            # Only the last line was missing.
            assert seen(shelf) == after and shelf.record()["by_plex"]
        back = await shelf.undo()
        assert back["status"] == "restored" and seen(shelf) == before and not shelf.record()["by_plex"], (steps, back)
    assert steps > 10
    # The same for the undo, which is repeated after the stop.
    steps, finished = 0, False
    while not finished:
        steps += 1
        shelf, items = a_season(tmp_path / f"undo{steps}")
        await shelf.place(*items)
        with stopped_at(steps):
            try:
                await shelf.undo()
                finished = True
            except Killed:
                pass
        if shelf.record()["work"]:
            assert (await shelf.undo())["status"] == "restored", steps
        assert seen(shelf) == before and not shelf.record()["by_plex"], steps
    assert steps > 8


async def test_a_failure_changes_nothing_in_the_end(tmp_path):
    """A full disk instead of a stop: the command itself puts everything back, and a failed undo leaves the work done."""
    full, reached = OSError(28, "No space left on device"), set()
    for step in range(1, 25):
        shelf, items = a_season(tmp_path / f"work{step}")
        before, shown = shelf.tree(), await shelf.plan(*items)
        with stopped_at(step, full):
            try:
                await shelf.place(*items, revision=shown["revision"])
            except ServiceError as error:
                assert "back in its old place" in error.reason or "nothing was done" in error.reason, (step, error.reason, error.details)
                assert seen(shelf) == before and not shelf.record()["by_plex"] and not shelf.record()["work"], step
                continue
        reached.add("done")
        assert seen(shelf) != before and (await shelf.undo())["status"] == "restored" and seen(shelf) == before
    for step in range(1, 25):
        shelf, items = a_season(tmp_path / f"undo{step}")
        before = shelf.tree()
        await shelf.place(*items)
        after = seen(shelf)
        with stopped_at(step, full), contextlib.suppress(ServiceError, OSError):
            await shelf.undo()
        if shelf.record()["work"]:
            if not hidden(shelf):
                assert shelf.tree() in (after, before), step
            assert (await shelf.undo())["status"] == "restored"
        assert seen(shelf) == before, step
    assert reached


async def test_a_copy_that_was_cut_short(tmp_path):
    """The library never shows a part of a file, and the same call again brings the rest."""

    def fresh(root):
        shelf = Shelf(root, "Season 1/S.S1E1.mkv")
        shelf.share("07.mkv", "07.mka", "08.mkv")
        return shelf, [shelf.new("07.mkv", 14, 7), shelf.new("08.mkv", 1, 8)]

    shelf, items = fresh(tmp_path / "whole")
    before = shelf.tree()
    await shelf.place(*items)
    after = seen(shelf)
    assert len(after) == 4
    downloads = {p: p.read_bytes() for p in shelf.release.rglob("*") if p.is_file()}
    for error in (Killed, OSError(28, "No space left on device")):
        steps, finished = 0, False
        # A failure at the rights of a file is no failure, so there the end tells nothing.
        while not finished if error is Killed else steps < 25:
            steps += 1
            shelf, items = fresh(tmp_path / f"{error if error is Killed else 'full'}{steps}".replace("<", "").replace(">", ""))
            shown = await shelf.plan(*items)
            with stopped_at(steps, error):
                try:
                    await shelf.place(*items, revision=shown["revision"])
                    finished = True
                except Killed:
                    pass
                except ServiceError as failure:
                    assert "library is as it was" in failure.reason and seen(shelf) == before, (steps, failure.reason)
            visible_now = {k: v for k, v in shelf.tree().items() if ".media-agent" not in k}
            assert visible_now.items() <= after.items(), steps
            if (await shelf.plan(*items))["status"] == "preview":
                await shelf.place(*items)
                assert seen(shelf) == after, steps
        assert steps > 8 and {p.name: x for p, x in downloads.items()} == {p.name: p.read_bytes() for p in shelf.release.rglob("*") if p.is_file()}


def better(root):
    """New files for three episodes: one with another name, one with the very same name, one for a file with two episodes."""
    shelf = Shelf(
        root, "Season 1/S.S1E1.WEB.[RU].mkv", "Season 1/S.S1E1.WEB.[RU].mka", "Season 1/S.S1E1.WEB.[RU].nfo", "Season 1/S.S1E2.mkv",
        "Season 1/S.S1E2.mka",
        "Season 1/S.S1E3-E4.avi", "Season 1/S.S1E5.mkv",
    )  # fmt: skip
    shelf.share("S01E01.mkv", "S01E01.mka", "S01E02.mkv", "S01E02.mka", "S01E03.mkv", "S01E06.mkv")
    # Another size, otherwise it would be taken for the same file.
    for end in ("mkv", "mka"):
        (shelf.home / f"Season 1/S.S1E2.{end}").write_text(f"the old {end}")
    return shelf, [shelf.new(f"S01E0{n}.mkv", 1, n) for n in (1, 2, 3, 6)]


async def test_all_replacements_are_in_one_table(tmp_path):
    shelf, items = better(tmp_path)
    before = shelf.tree()
    refused = await shelf.refused("numbers are not free", *items)
    assert len(refused["conflicts"]) == 3
    with pytest.raises(ServiceError) as error:
        await shelf.plan(*items)
    assert "allow_replace=true" in error.value.next_step
    shown = await shelf._run(items, False, None, False, True)
    assert shown["replacements"] == [
        {"Number": "S1E1", "Deleted": "Season 1/S.S1E1.WEB.[RU].mkv, 60 B", "Put instead": "S01E01.mkv, 60 B, the same size, perhaps the same file",
         "Deleted with it": "Season 1/S.S1E1.WEB.[RU].mka; Season 1/S.S1E1.WEB.[RU].nfo", "Left without a file": "nothing"},
        {"Number": "S1E2", "Deleted": "Season 1/S.S1E2.mkv, 11 B", "Put instead": "S01E02.mkv, 60 B", "Deleted with it": "Season 1/S.S1E2.mka", "Left without a file": "nothing"},
        {"Number": "S1E3-4", "Deleted": "Season 1/S.S1E3-E4.avi, 60 B", "Put instead": "S01E03.mkv, 60 B, the same size, perhaps the same file",
         "Deleted with it": "nothing", "Left without a file": "S1E4"},
    ]  # fmt: skip
    assert "one table" in shown["hint"] and len(shown["plan"]) == 6 and seen(shelf) == before
    # The agreement is to this table: without allow_replace, or after a change of an old file, nothing happens.
    with pytest.raises(ServiceError, match="numbers are not free"):
        await shelf.place(*items, revision=shown["revision"])
    os.utime(shelf.home / "Season 1/S.S1E2.mkv", (7, 7))
    with pytest.raises(ServiceError, match="have changed"):
        await shelf.replace(*items, revision=shown["revision"])
    assert seen(shelf) == before
    done = await shelf.replace(*items)
    assert len(done["replaced"]) == 3 and seen(shelf) == {
        "Season 1/S.S1E1.mkv": "download S01E01.mkv", "Season 1/S.S1E1.mka": "download S01E01.mka", "Season 1/S.S1E2.mkv": "download S01E02.mkv",
        "Season 1/S.S1E2.mka": "download S01E02.mka",
        "Season 1/S.S1E3.mkv": "download S01E03.mkv", "Season 1/S.S1E5.mkv": "Season 1/S.S1E5.mkv", "Season 1/S.S1E6.mkv": "download S01E06.mkv",
    }  # fmt: skip
    assert (await shelf._run(items, False, None, False, True))["status"] == "no_changes"


@pytest.mark.parametrize("error", [Killed, OSError(5, "Input/output error")])
async def test_a_replacement_never_leaves_an_episode_without_a_file(tmp_path, error):
    shelf, items = better(tmp_path / "whole")
    await shelf.replace(*items)
    after = seen(shelf)
    for step in range(1, 40):
        shelf, items = better(tmp_path / str(step))
        before = shelf.tree()
        shown = await shelf._run(items, False, None, False, True)
        failed = None
        with stopped_at(step, error), contextlib.suppress(Killed):
            try:
                await shelf.replace(*items, revision=shown["revision"])
            except ServiceError as failure:
                failed = failure
        now = {k: v for k, v in shelf.tree().items() if ".media-agent" not in k}
        for number in (1, 2, 3, 5):
            whole = [n for n, text in now.items() if n.endswith(("mkv", "avi")) and f"S1E{number}" in n and text in {*before.values(), *after.values()}]
            assert whole, (step, number, now)
        # Whatever video is there, the sound beside it is its own.
        for sound, text in now.items():
            if sound.endswith("mka"):
                fresh = text.startswith("download")
                video = now.get("Season 1/S.S1E1.WEB.[RU].mkv" if "[RU]" in sound else sound.replace("mka", "mkv"), "")
                assert video.startswith("download") == fresh and video, (step, sound, now)
        if failed and "as it was" in failed.reason:
            assert seen(shelf) == before, step
        if (await shelf._run(items, False, None, False, True))["status"] == "preview":
            await shelf.replace(*items)
        assert seen(shelf) == after, (step, failed)


async def test_the_undo_after_a_replacement_that_was_cut_short(tmp_path):
    one, two = "Season 1/S.S1E1.mkv", "Season 1/S.S1E2.mkv"
    for step in range(1, 25):
        shelf = Shelf(tmp_path / str(step), one, two)
        for name in (one, two):
            (shelf.home / name).write_text(f"old {name}")
        shelf.share("a.mkv", "b.mkv", "b.mka")
        await shelf.place(shelf.item(one, 1, 2), shelf.item(two, 1, 1))
        items = [shelf.new("a.mkv", 1, 1), shelf.new("b.mkv", 1, 2)]
        shown = await shelf._run(items, False, None, False, True)
        with stopped_at(step), contextlib.suppress(Killed):
            await shelf.replace(*items, revision=shown["revision"])
        if (await shelf._run(items, False, None, False, True))["status"] == "preview":
            await shelf.replace(*items)
        assert (await shelf.undo())["status"] == "restored", step
        assert seen(shelf) == {two: "download a.mkv", one: "download b.mkv", one.replace("mkv", "mka"): "download b.mka"}, step


@pytest.mark.parametrize("error", [Killed, OSError(5, "Input/output error")])
async def test_the_undo_after_a_replacement_that_was_given_up(tmp_path, error):
    """Nobody repeats it: every episode goes back to its old number with the file it has now."""
    one, two = "Season 1/S.S1E1.WEB.mkv", "Season 1/S.S1E2.mkv"
    seen_states = set()
    for step in range(1, 25):
        shelf = Shelf(tmp_path / str(step), one, two, "Season 1/S.S1E1.WEB.mka", "Season 1/S.S1E3.mkv")
        for name in (one, two, "Season 1/S.S1E3.mkv"):
            (shelf.home / name).write_text(f"old {name}")
        shelf.share("a.mkv", "b.mkv", "c.mkv")
        await shelf.place(shelf.item(one, 1, 2), shelf.item(two, 1, 1), agreed=True)
        items = [shelf.new("a.mkv", 1, 1), shelf.new("b.mkv", 1, 2), shelf.new("c.mkv", 1, 3)]
        shown = await shelf._run(items, False, None, False, True)
        with stopped_at(step, error), contextlib.suppress(Killed, ServiceError):
            await shelf.replace(*items, revision=shown["revision"])
        now = {k: v for k, v in shelf.tree().items() if ".media-agent" not in k}
        videos = [k for k in now if k.endswith("mkv")]
        if len(videos) > 3:
            continue  # An old and a new file of one episode side by side: both are there, and the person decides.
        back = await shelf.undo()
        after = {k: v for k, v in shelf.tree().items() if ".media-agent" not in k}
        assert back["status"] in ("restored", "partly_restored") and "came_later" not in {k for k, v in back.items() if v}, (step, back)
        texts = {n: next(v for k, v in after.items() if f"S1E{n}." in k and k.endswith("mkv")) for n in (1, 2, 3)}
        assert texts[1] in (f"old {one}", "download b.mkv") and texts[2] in (f"old {two}", "download a.mkv"), (step, after)
        assert texts[3] in ("old Season 1/S.S1E3.mkv", "download c.mkv")
        seen_states.add(tuple(text.startswith("old") for text in texts.values()))
    assert len(seen_states) > 2


async def test_the_undo_when_files_without_an_heir_have_stayed(tmp_path):
    """A double episode for two files, two versions for one: the replacement stops, nobody repeats it, and the old numbers are not forgotten."""
    names = [f"Season 1/S.S1E{n}.mkv" for n in ("5-E6", "7.720p", "7.1080p")]
    left = set()
    for step in range(1, 25):
        shelf = Shelf(tmp_path / str(step), *names)
        for name in names:
            (shelf.home / name).write_text(f"old {name}")
        shelf.share("1.mkv", "2.mkv", "3.mkv")
        await shelf.place(shelf.item(names[0], 1, 1, last_episode=2), shelf.item(names[1], 1, 3), shelf.item(names[2], 1, 3))
        items = [shelf.new(f"{n}.mkv", 1, n) for n in (1, 2, 3)]
        shown = await shelf._run(items, False, None, False, True)
        with stopped_at(step, OSError(5, "Input/output error")), contextlib.suppress(ServiceError):
            await shelf.replace(*items, revision=shown["revision"])
        await shelf.undo()
        after = {k: v for k, v in shelf.tree().items() if ".media-agent" not in k}
        old = {k: v for k, v in after.items() if v.startswith("old ")}
        # Whatever old file is still there has the very name it had before Plex.
        assert all(v == f"old {k}" for k, v in old.items()), (step, after)
        left.add(len(old))
    assert {0, 3} <= left


async def test_versions_and_doubles_are_replaced(tmp_path):
    names = ("S.S1E1.720p.mkv", "S.S1E1.1080p.mkv", "S.S1E3-E4.mkv", "Subs/S.S1E1.720p.srt", "S.S1E5.mkv")
    shelf = Shelf(tmp_path, *(f"Season 1/{n}" for n in names))
    for name in names:
        (shelf.home / "Season 1" / name).write_text(f"old {name}")
    shelf.share("1.mkv", "3.mkv", "4.mkv")
    await shelf.place(shelf.item("Season 1/S.S1E5.mkv", 1, 6))
    items = [shelf.new("1.mkv", 1, 1), shelf.new("3.mkv", 1, 3), shelf.new("4.mkv", 1, 4)]
    shown = await shelf._run(items, False, None, False, True)
    rows = {r["Deleted"].split(",")[0].rpartition("/")[2]: r for r in shown["replacements"]}
    assert set(rows) == {"S.S1E1.720p.mkv", "S.S1E1.1080p.mkv", "S.S1E3-E4.mkv"}
    assert "3.mkv" in rows["S.S1E3-E4.mkv"]["Put instead"] and "4.mkv" in rows["S.S1E3-E4.mkv"]["Put instead"]
    assert rows["S.S1E1.720p.mkv"]["Deleted with it"] == "Season 1/Subs/S.S1E1.720p.srt"
    assert {r["Left without a file"] for r in rows.values()} == {"nothing"}
    # A track that came after the table was shown is not in it.
    shelf.put(shelf.home / "Season 1/S.S1E3-E4.ru.mka", "new here")
    with pytest.raises(ServiceError, match="have changed") as error:
        await shelf.replace(*items, revision=shown["revision"])
    assert "new agreement" in error.value.next_step and "S.S1E3-E4.ru.mka" in str(error.value.details["replacements"])
    await shelf.replace(*items)
    assert sorted(seen(shelf)) == [f"Season 1/S.S1E{n}.mkv" for n in (1, 3, 4, 6)]
    assert (await shelf.undo())["status"] == "restored" and "Season 1/S.S1E5.mkv" in seen(shelf)
    # A name that cannot be written is said aloud.
    (shelf.home / os.fsdecode(b"Season 1/S.S1E8.\xef\xf0.mkv")).write_text("x")
    shelf.share("8.mkv")
    with pytest.raises(ServiceError, match="UTF-8"):
        await shelf._run([shelf.new("8.mkv", 1, 8)], False, None, False, True)


async def test_replacements_that_would_mix_up_the_sound(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1-E2.mkv", "Season 1/S.S1E5.avi", "Season 1/S.S1E5.mka")
    shelf.share("1.mkv", "2.mkv", "2.mka", "5.mkv", "5.mka")
    items = [shelf.new("1.mkv", 1, 1), shelf.new("2.mkv", 1, 2, only_tracks=True)]
    for order in (items, items[::-1]):
        with pytest.raises(ServiceError, match="is replaced in the same plan"):
            await shelf._run(order, False, None, False, True)
    # The old track has the size of the new one and only another suffix of the video.
    await shelf.replace(shelf.new("5.mkv", 1, 5))
    assert seen(shelf) == {
        "Season 1/S.S1E1-E2.mkv": "Season 1/S.S1E1-E2.mkv", "Season 1/S.S1E5.mkv": "download 5.mkv", "Season 1/S.S1E5.mka": "download 5.mka",
    }  # fmt: skip


async def test_the_undo_after_a_replacement(tmp_path):
    """The new file gets the number of Sonarr that the old one had, and the undo is not closed by it."""
    one, two, three = (f"Season 1/S.S1E{n}.WEB.mkv" for n in (1, 2, 3))
    shelf = Shelf(tmp_path, one, two, three)
    shelf.share("a.mkv", "b.mkv", "c.mkv")
    for name in (one, two, three):
        (shelf.home / name).write_text(f"old {name}")
    await shelf.place(shelf.item(one, 2, 1), shelf.item(two, 1, 1))
    # One that was moved, one that kept its number, one that came later and is replaced too.
    await shelf.place(shelf.new("c.mkv", 1, 9))
    (shelf.home / "Season 1/S.S1E9.mkv").write_text("came later")
    await shelf.replace(shelf.new("a.mkv", 2, 1), shelf.new("b.mkv", 1, 3), shelf.new("c.mkv", 1, 9))
    back = await shelf.undo()
    assert back["status"] == "restored" and back["came_later"] == [str(shelf.home / "Season 1/S.S1E9.mkv")]
    assert seen(shelf) == {
        "Season 1/S.S1E1.mkv": "download a.mkv", two: f"old {two}", "Season 1/S.S1E3.mkv": "download b.mkv", "Season 1/S.S1E9.mkv": "download c.mkv",
    }  # fmt: skip


async def test_names_from_downloads_are_enough(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv")
    shelf.share("07.mkv", "A/07.mka", "B/07.mka")
    item = copying.Copy(path="R/07.mkv", season=1, episode=7, hash="h", tracks=["R/A/07.mka"])
    await shelf.place(item)
    assert seen(shelf)["Season 1/S.S1E7.mka"] == "download A/07.mka"
    await shelf.refused("does not know where this file is", item.model_copy(update={"hash": None}))
    await shelf.refused("already in the folder of the series", item.model_copy(update={"path": "../tv/Show/Season 1/S.S1E1.mkv"}))


async def test_a_file_changed_in_the_middle_does_not_hold_the_others(tmp_path):
    shelf, items = a_season(tmp_path)
    before, shown = shelf.tree(), await shelf.plan(*items)
    real, count = orders.first_step, []

    def step(move):
        count.append(move)
        if len(count) == 4:
            shelf.put(shelf.home / "Season 1" / "Show.S1E3.mkv", "with sound", 55)
        real(move)

    with pytest.MonkeyPatch.context() as patch, pytest.raises(ServiceError, match="Not every file") as error:
        patch.setattr(orders, "first_step", step)
        await shelf.place(*items, revision=shown["revision"])
    assert "Show.S1E3.mkv" in error.value.details["changed"][0]
    assert seen(shelf) == before | {"Season 1/Show.S1E3.mkv": "with sound"}
    # Nothing is left to undo, and new work is taken.
    assert (await shelf.plan(shelf.item("Season 1/Show.S1E1.mkv", 1, 9)))["status"] == "preview"


def test_numbers_in_names():
    def read(stem):
        found = numbers(stem)
        return found and (found.season, found.first, found.last)

    assert {name: read(name) for name in (
        "Dragons 2012.S2E1.WEBDL-1080p.[RU+EN]", "S01E01E02", "S01E01-E03 x", "S01E01-03", "S01E01.S01E02 - T", "S01E03-S01E04",
        "S01E05-720p", "S01E05-2", "S1E3v2", "S2019E01 - T", "S01E12.S02E01", "S01E01+E02", "S01E01 & E02", "S01E05-06.10.2012", "S1E3a", "1x05", "Show 05",
    )} == {
        "Dragons 2012.S2E1.WEBDL-1080p.[RU+EN]": (2, 1, 1), "S01E01E02": (1, 1, 2), "S01E01-E03 x": (1, 1, 3), "S01E01-03": (1, 1, 3),
        "S01E01.S01E02 - T": (1, 1, 2), "S01E03-S01E04": (1, 3, 4), "S01E05-720p": (1, 5, 5), "S01E05-2": (1, 5, 5), "S1E3v2": (1, 3, 3),
        "S2019E01 - T": (2019, 1, 1), "S01E12.S02E01": None, "S01E01+E02": None, "S01E01 & E02": None, "S01E05-06.10.2012": (1, 5, 5), "S1E3a": None, "1x05": None, "Show 05": None,
    }  # fmt: skip


def test_sound_that_the_script_would_join(tmp_path):
    shelf = Shelf(
        tmp_path, "Season 1/a.S1E1.mkv", "Season 1/a.S1E1.ru.mka", "Season 1/a.S1E1.part2.mkv", "Season 1/a.S1E1.part2.ac3",
        "Season 1/a.S1E2.mkv", "Season 1/a.S1E2.mka.joined", "Season 1/a.S1E2.ass", "Season 1/a.S1E20.mka", "@eaDir/b.mkv", "@eaDir/b.mka",
    )  # fmt: skip
    found = separate_sound(shelf.home)
    assert {p.name: tracks for p, tracks in found.items()} == {"a.S1E1.mkv": ["a.S1E1.ru.mka"], "a.S1E1.part2.mkv": ["a.S1E1.part2.ac3"]}


async def test_what_the_plan_says_aloud(tmp_path):
    one, two = "Season 1/a.S1E1.720p.mkv", "Season 1/a.S1E1.1080p.mkv"
    shelf = Shelf(tmp_path, one, two, "Season 1/a.S1E2.mkv", "Season 1/a.S1E2.HDTV.ass", "Season 1/a.S1E1.nfo", "Season 1/a - 1x07.mkv", "Season 2/a.S2E1.mkv", "Season 1/a.S2E9.mkv")
    # Two files of one episode move together, files that go with no video and unreadable numbers are named.
    shown = await shelf.plan(shelf.item(one, 1, 2), shelf.item(two, 1, 2), shelf.item("Season 1/a.S1E2.mkv", 1, 1))
    text = " ".join(shown["notes"])
    assert "two files of one episode" in text and "a - 1x07.mkv" in text and "a.S1E1.nfo" in text
    # A stray file of season 2 does not make "Season 1" its folder.
    assert (await shelf.plan(shelf.item("Season 1/a.S1E2.mkv", 2, 5)))["plan"][0]["to"].endswith("Season 2/a.S2E5.mkv")
    same = str(shelf.home) + "//" + one
    with pytest.raises(ServiceError, match="named twice"):
        await shelf.plan(shelf.item(one, 1, 8), rearranging.Place(path=same, season=1, episode=9))
    shelf.share("A/01.mkv", "B/01.mkv", "Sound/01.mka")
    assert len((await shelf.refused("not clear whether", shelf.new("A/01.mkv", 3, 1)))["possible"]) == 1


async def test_a_name_that_only_looks_double(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S01E12-13 Reasons.mkv", "Season 1/S01E01+E02.mkv")
    shown = await shelf.plan(shelf.item("Season 1/S01E12-13 Reasons.mkv", 1, 14, last_episode=14))
    assert shown["plan"][0]["to"].endswith("/S01E14 Reasons.mkv") and "S01E01+E02.mkv" in shown["notes"][0]
    await shelf.refused("for certain", shelf.item("Season 1/S01E01+E02.mkv", 1, 5))
    # "S01E05-2" is one episode, "S01E01-2" would be two.
    shelf = Shelf(tmp_path / "two", "Season 1/S01E05-2.mkv")
    await shelf.refused("read as another number", shelf.item("Season 1/S01E05-2.mkv", 1, 1))


async def test_files_of_inner_folders_go_along(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv", "Season 1/S.S1E2.mkv", "Season 1/Subs/S.S1E1.srt", "Season 1/Subs/S.S1E2.srt", "Season 1/Extra/S.S1E1.mkv", "Season 1/Extra/S.S1E1.srt")
    before = shelf.tree()
    await shelf.place(shelf.item("Season 1/S.S1E1.mkv", 1, 9), shelf.item("Season 1/S.S1E2.mkv", 2, 1), shelf.item("Season 1/Extra/S.S1E1.mkv", 1, 8))
    after = shelf.tree()
    assert after["Season 1/Subs/S.S1E9.srt"] == "Season 1/Subs/S.S1E1.srt" and after["Season 2/Subs/S.S2E1.srt"] == "Season 1/Subs/S.S1E2.srt"
    assert after["Season 1/Extra/S.S1E8.srt"] == "Season 1/Extra/S.S1E1.srt" and len(after) == 6
    assert (await shelf.undo())["status"] == "restored" and shelf.tree() == before
    assert not (shelf.home / "Season 2").exists()


async def test_only_one_works_in_the_library(tmp_path, monkeypatch):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv")
    shelf.share("07.mkv")
    item, new = shelf.item("Season 1/S.S1E1.mkv", 1, 2), shelf.new("07.mkv", 1, 7)
    fresh = shelf.home / "Season 1" / ".join-audio.17.tmp"
    fresh.write_text("the script is at work")
    every = (
        lambda: shelf.plan(item), lambda: shelf.plan(new), lambda: shelf.mark(True),
        lambda: imports_module.join(shelf.services, jobs_module.Job("x"), 1),
        lambda: imports_module.run_import(shelf.services, jobs_module.Job("x"), "h", 1, [], False, True, [], False),
    )  # fmt: skip
    for call in every:
        with pytest.raises(ServiceError, match="sound is being joined.*nothing was done"):
            await call()
    # What a stopped script has left does not hold anything.
    os.utime(fresh, (5, 5))
    assert (await shelf.plan(item))["status"] == "preview"
    # Sonarr: an import waits for the end of the script, what is done or only waits does not matter.
    monkeypatch.setattr(gate, "PATIENCE", 1)
    shelf.commands = [{"name": "ManualImport", "status": "completed"}, {"name": "RssSync", "status": "started"}]
    assert (await shelf.plan(item))["status"] == "preview"
    shelf.commands.append({"name": "ManualImport", "status": "started"})
    for call in every:
        with pytest.raises(ServiceError, match="ManualImport.*nothing was done"):
            await call()
    shelf.commands = []
    # An import that begins during a long copy: the copy gets no name and goes away.
    before, real = shelf.tree(), copying.copy_one

    def step(move):
        real(move)
        shelf.commands = [{"name": "ProcessMonitoredDownloads", "status": "started"}]

    shown = await shelf.plan(new)
    monkeypatch.setattr(copying, "copy_one", step)
    with pytest.raises(ServiceError, match="ProcessMonitoredDownloads.*library is as it was"):
        await shelf.place(new, revision=shown["revision"])
    assert seen(shelf) == before


async def test_works_of_the_library_do_not_start_together():
    jobs, gate_open = Jobs(), asyncio.Event()

    async def work(_):
        await gate_open.wait()

    first, _ = jobs.start("copy_episodes", work, 1, "a")
    # The same call again waits for the same work, anything else is refused, also for another series.
    assert jobs.start("copy_episodes", work, 1, "a") == (first, False)
    for kind in jobs_module.LIBRARY_WORKS:
        with pytest.raises(ServiceError, match="copy_episodes is working in the library now") as error:
            jobs.start(kind, work, 2, "b")
        assert error.value.details["job_id"] == first.id and first.shown
    # Reading goes on.
    other, created = jobs.start("series_overview", work)
    assert created
    gate_open.set()
    await jobs.wait(first, 5)
    await jobs.wait(other, 5)
    assert jobs.start("join_audio", work, 2)[1]


def cut_short(shelf, items, moment):
    """The disk as it is after the server was killed at this change."""

    async def run():
        shown = await shelf.plan(*items)
        with stopped_at(moment), contextlib.suppress(Killed):
            await shelf.place(*items, revision=shown["revision"])

    return run()


async def test_a_hidden_file_that_cannot_return_does_not_hold_the_others(tmp_path):
    # Everything is hidden: the plan is a chain, and a new file has taken the first name.
    for moment in range(1, 20):
        shelf = Shelf(tmp_path / str(moment), *(f"Season 1/S.S1E{n}.mkv" for n in (1, 2, 3)))
        await cut_short(shelf, [shelf.item(f"Season 1/S.S1E{n}.mkv", 1, n + 1) for n in (1, 2, 3)], moment)
        if len(hidden(shelf)) == 3:
            break
    shelf.put(shelf.home / "Season 1/S.S1E1.mkv", "a new download", 90)
    assert await gate.look(shelf.services) == ["Show: the best?"] and "undo=true" in shelf.services.attention
    back = await shelf.undo()
    # The other two are home. The first one can get neither of its names, so it is named, and the work is not forgotten.
    assert back["status"] == "partly_restored" and len(back["hidden"]) == 1 and "S.S1E1" in back["hidden"][0]
    assert shelf.tree()["Season 1/S.S1E2.mkv"] == "Season 1/S.S1E2.mkv" and shelf.tree()["Season 1/S.S1E3.mkv"] == "Season 1/S.S1E3.mkv"
    (shelf.home / "Season 1/S.S1E1.mkv").unlink()
    assert (await shelf.undo())["status"] == "restored" and shelf.services.attention is None
    assert seen(shelf)["Season 1/S.S1E1.mkv"] == "Season 1/S.S1E1.mkv"


async def test_two_rearrangements_are_undone_as_one(tmp_path):
    """The way back leads to the order of Sonarr, however many corrections there were."""
    names = {n: f"Season 1/S.S1E{n}.mkv" for n in (1, 2, 3, 5, 9)}
    shelf = Shelf(tmp_path, names[1], names[2], names[3])
    shelf.share("07.mkv")
    before = shelf.tree()
    await shelf.place(shelf.item(names[1], 1, 5), shelf.item(names[2], 1, 1))
    # It came later and has the old number of another file.
    await shelf.place(shelf.new("07.mkv", 1, 2))
    await shelf.place(shelf.item(names[5], 2, 1), shelf.item(names[3], 1, 9), shelf.item(names[2], 1, 7))
    assert len(shelf.record()["work"]["moves"]) == 3
    # A failed correction leaves the mark and the way back as they were.
    again = [shelf.item(names[9], 1, 3)]
    shown = await shelf.plan(*again)
    with stopped_at(4, OSError(5, "Input/output error")), pytest.raises(ServiceError, match="back in its old place"):
        await shelf.place(*again, revision=shown["revision"])
    assert shelf.record()["by_plex"] and len(shelf.record()["work"]["moves"]) == 3
    back = await shelf.undo()
    later = "Season 1/S.S1E7.mkv"
    assert back["came_later"] == [str(shelf.home / later)] and seen(shelf) == before | {later: "download 07.mkv"}
    assert not shelf.record()["by_plex"]


async def test_the_way_back_waits_for_the_library(tmp_path):
    for moment in range(1, 20):
        shelf = Shelf(tmp_path / str(moment), *(f"Season 1/S.S1E{n}.mkv" for n in (1, 2, 3)))
        before = shelf.tree()
        await cut_short(shelf, [shelf.item(f"Season 1/S.S1E{n}.mkv", 1, n + 1) for n in (1, 2, 3)], moment)
        if len(hidden(shelf)) == 2:
            break
    library, away = shelf.root / "tv", shelf.root / "away"
    # The disk is not mounted: an empty folder stands there.
    library.rename(away)
    library.mkdir()
    with pytest.raises(ServiceError, match="does not see the folder"):
        await shelf.undo()
    # The disk is there, the folder of the series is not.
    (library / "Other").mkdir()
    with pytest.raises(ServiceError, match="does not see the folder of the series"):
        await shelf.undo()
    (library / "Other").rmdir()
    library.rmdir()
    away.rename(library)
    # Nor while somebody else works there.
    fresh = shelf.home / "Season 1" / ".join-audio.1.tmp"
    fresh.write_text("x")
    with pytest.raises(ServiceError, match="being joined"):
        await shelf.undo()
    fresh.unlink()
    assert (await shelf.undo())["status"] == "restored" and seen(shelf) == before


async def test_a_track_that_is_switched_off(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv")
    shelf.share("07.mkv", "A/07.mka", "B/07.ac3")
    shelf.torrent[1] = File("R/A/07.mka", 60, False, 0)
    shown = await shelf.plan(shelf.new("07.mkv", 2, 7))
    assert sorted(Path(m["to"]).suffix for m in shown["plan"]) == [".ac3", ".mkv"] and "R/A/07.mka" in shown["notes"][0]
    shelf.torrent[2] = File("R/B/07.ac3", 60, True, 0.5)
    with pytest.raises(ServiceError, match="completely") as error:
        await shelf.plan(shelf.new("07.mkv", 2, 7))
    assert "tracks" in error.value.next_step


async def test_a_failure_that_hides_files_is_told_at_once(tmp_path, monkeypatch):
    shelf, items = a_season(tmp_path)
    before, shown, calls, real = shelf.tree(), await shelf.plan(*items), [], orders.rename

    def broken(old, new):
        calls.append(new)
        if len(calls) > 2:
            raise OSError(5, "Input/output error")
        real(old, new)

    monkeypatch.setattr(orders, "rename", broken)
    with pytest.raises(ServiceError, match="Not every file") as error:
        await shelf.place(*items, revision=shown["revision"])
    assert "undo=true" in shelf.services.attention and "Show.S1E" in error.value.details["hidden"][0]
    monkeypatch.setattr(orders, "rename", real)
    assert (await shelf.undo())["status"] == "restored" and shelf.services.attention is None and seen(shelf) == before


def test_a_folder_that_is_closed(monkeypatch):
    def refuse(*_, **__):
        raise PermissionError(13, "Permission denied")

    media = Media(("/tv",))
    monkeypatch.setattr(Path, "stat", refuse)
    monkeypatch.setattr(Path, "is_dir", refuse)
    for call in (lambda: media.check("/tv/a.mkv"), lambda: media.folder(Path("/tv"))):
        with pytest.raises(ServiceError, match="not allowed to open") as error:
            call()
        assert "FILES_USER" in error.value.next_step


async def test_a_record_that_cannot_be_read_stops_everything(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv")
    path = shelf.services.orders.path(77)
    path.parent.mkdir(parents=True)
    path.write_text("{")
    await shelf.refused("cannot read what it remembers", shelf.item("Season 1/S.S1E1.mkv", 1, 2))
    # At the start of the server this is told and stops nothing, and commands that only read go on.
    assert await gate.look(shelf.services, strict=False) == [] and "cannot be read" in shelf.services.attention
    assert shelf.services.orders.by_plex() == set()
    assert not (await gate.remembered(shelf.services, {"tvdbId": 77, "title": "S"}))["by_plex"] and await gate.by_plex(shelf.services) == []


@pytest.mark.parametrize("seed", range(int(os.environ.get("RANDOM_FROM", 0)), int(os.environ.get("RANDOM_TO", 150))))
async def test_random_works_and_stops(tmp_path, seed):
    """Any library, any order, one or two works, a stop anywhere: the contents are where the plan says, and the way back brings them home."""
    dice = random.Random(seed)
    # The first one tells how many digits the library writes.
    numbers_now = [1, *dice.sample(range(2, 30), dice.randint(1, 8))]
    names = [f"Season 1/S.S1E{n}.mkv" for n in numbers_now] + [f"Season 1/S.S1E{n}.ru.ass" for n in numbers_now if dice.random() < 0.4]
    shelf = Shelf(tmp_path, *names)
    if dice.random() < 0.4:
        for name in names:
            os.utime(shelf.home / name, (5, 5))
    before = shelf.tree()

    def shuffled():
        """Some of the videos that are there now, their new places, and what the library has to be afterwards."""
        now = shelf.tree()
        videos = sorted(n for n in now if n.endswith(".mkv"))
        moving = dice.sample(videos, dice.randint(1, len(videos)))
        taken = {(int(m[1]), int(m[2])) for v in videos if v not in moving and (m := re.search(r"S(\d+)E(\d+)", v))}
        free = [place for place in [(1, n) for n in range(1, 35)] + [(s, n) for s in (2, 14) for n in range(1, 4)] if place not in taken]
        after, items = dict(now), []
        for video, (season, number) in zip(moving, dice.sample(free, len(moving)), strict=True):
            items.append(shelf.item(video, season, number))
            for old in [n for n in now if n.startswith(video.removesuffix("mkv"))]:
                after.pop(old, None) if after.get(old) == now[old] else None
        for item in items:
            video = str(Path(item.path).relative_to(shelf.home))
            for old in [n for n in now if n.startswith(video.removesuffix("mkv"))]:
                after[f"Season {item.season}/S.S{item.season}E{item.episode}{old.removeprefix(video.removesuffix('.mkv'))}"] = now[old]
        return items, after

    if dice.random() < 0.4:
        items, after = shuffled()
        if (await shelf.plan(*items))["status"] == "preview":
            await shelf.place(*items)
            assert seen(shelf) == after
    items, after = shuffled()
    middle, marked = shelf.tree(), shelf.record()["by_plex"]
    if (await shelf.plan(*items))["status"] == "no_changes":
        return
    if seed % 3 == 0:
        await shelf.place(*items)
        assert seen(shelf) == after and shelf.record()["by_plex"]
        with stopped_at(dice.randint(1, 25)), contextlib.suppress(Killed):
            await shelf.undo()
    else:
        await cut_short(shelf, items, dice.randint(1, 40))
        if await gate.look(shelf.services):
            for _ in range(2):
                with stopped_at(dice.randint(1, 25)), contextlib.suppress(Killed):
                    if await gate.look(shelf.services):
                        await shelf.undo()
            if await gate.look(shelf.services):
                await shelf.undo()
            # A work that was cut short leads back only to where it began, with the mark and the way back of the one before.
            assert seen(shelf) == middle and shelf.record()["by_plex"] == marked
    if shelf.record()["work"]:
        assert (await shelf.undo())["status"] == "restored"
    assert seen(shelf) == before and not shelf.record()["by_plex"]


async def test_undo_changes_everything_or_nothing(tmp_path):
    names = {n: f"Season 1/Show.S1E{n}.mkv" for n in (1, 2, 5, 9)}
    shelf = Shelf(tmp_path, names[1], names[2], names[5])
    # Something has taken the old name meanwhile: the file stays where it is seen.
    await shelf.place(shelf.item(names[1], 1, 2), shelf.item(names[2], 1, 1), shelf.item(names[5], 1, 9))
    shelf.put(shelf.home / names[5], "a new one", 77)
    now = shelf.tree()
    with pytest.raises(ServiceError, match="nothing was changed") as error:
        await shelf.undo()
    assert shelf.tree() == now and error.value.details["names_taken"] == [str(shelf.home / names[5])]
    # Another file with the same name and size is not taken for ours, and the old numbers are named.
    (shelf.home / names[5]).unlink()
    (shelf.home / names[9]).unlink()
    shelf.put(shelf.home / names[9], names[5], 99)
    now = shelf.tree()
    with pytest.raises(ServiceError, match="nothing was changed") as error:
        await shelf.undo()
    assert shelf.tree() == now and len(error.value.details["names"]) == 3 and "mark_plex_order" in error.value.next_step
    assert shelf.record()["by_plex"]


async def test_names_are_like_in_the_library(tmp_path):
    async def new(*names, item, season, episode):
        shelf = Shelf(tmp_path / str(len(list(tmp_path.iterdir()))), *names)
        return [str(Path(m["to"]).relative_to(shelf.home)) for m in (await shelf.plan(shelf.item(item, season, episode)))["plan"]]

    ten = "Season 01/Show - S01E10 - Ten.mkv"
    assert await new("Season 1/S1E27.mkv", item="Season 1/S1E27.mkv", season=1, episode=5) == ["Season 1/S1E5.mkv"]
    assert await new("Season 01/Show - S01E01 - One.mkv", ten, item=ten, season=2, episode=5) == ["Season 02/Show - S02E05 - Ten.mkv"]
    assert await new(ten, item=ten, season=1, episode=5) == ["Season 01/Show - S01E05 - Ten.mkv"]
    assert await new("Season 1/S1E1.mkv", "Movie 2019/Film.mkv", item="Season 1/S1E1.mkv", season=2, episode=2) == ["Season 2/S2E2.mkv"]
    assert await new("Season 1/Disc 1/S1E1.mkv", item="Season 1/Disc 1/S1E1.mkv", season=1, episode=2) == ["Season 1/Disc 1/S1E2.mkv"]
    assert await new("S01E01.mkv", "@eaDir/S01E01.mkv/x.mkv", item="S01E01.mkv", season=2, episode=1) == ["S02E01.mkv"]
    assert await new("Season 2019/S2019E01 - T.mkv", item="Season 2019/S2019E01 - T.mkv", season=2019, episode=2) == ["Season 2019/S2019E02 - T.mkv"]
    # A track goes with the longest name that fits.
    names = ("S01E01.mkv", "S01E01.ass", "S01E01.5.mkv", "S01E01.5.ass")
    assert sorted(await new(*names, item="S01E01.mkv", season=1, episode=3)) == ["S01E03.ass", "S01E03.mkv"]


async def test_the_table_of_an_order(tmp_path):
    """Plex, Sonarr, the disk and the release side by side, before the rearrangement and after it."""
    shelf = Shelf(tmp_path, *(f"Season 1/S.S1E{n}.mkv" for n in (1, 2, 4, 9)), "Season 1/x.mkv")
    episodes = [{"id": n, "seasonNumber": 1, "episodeNumber": n, "title": t} for n, t in ((1, "One"), (2, "Two"), (3, "Three"), (4, "Fore"))]

    async def every(*_):
        return episodes

    async def history(_):
        return [
            {"eventType": "downloadFolderImported", "date": date, "episodeId": n, "data": {"droppedPath": f"/d/R/{name}.mkv"}}
            for date, n, name in (("2", 1, "Show S01E05"), ("1", 1, "Show S01E77"), ("1", 4, "Show 1x08"), ("1", 3, "no number"))
        ]

    shelf.services.sonarr.episodes, shelf.services.sonarr.series_history = every, history

    async def files(_):
        return [{"path": str(p), "size": p.stat().st_size, "mediaInfo": {"runTime": "22:40"}} for p in shelf.home.rglob("S.*")]

    shelf.services.sonarr.episode_files = files
    plex = {1: {1: "Two", 2: "One", 3: "Three", 4: "Four", 9: "Extra"}}
    rows, about = await order_module.compare(shelf.services, 1, plex, True)
    assert rows[1, 1] == {"sonarr": "S1E2", "file": "S1E2", "release": None, "file_minutes": 23}
    assert rows[1, 2] == {"sonarr": "S1E1", "file": "S1E1", "release": "S1E5", "file_minutes": 23}
    assert rows[1, 3] == {"sonarr": "S1E3", "file": None, "release": "no number"}
    # The number says nothing about an episode that Sonarr does not have.
    assert rows[1, 9] == {"sonarr": None, "file": None, "release": None}
    assert about["without_a_pair"] == ["S1E4 Fore, in the release S1E8"] and about["files_without_a_pair"] == "S.S1E4.mkv; S.S1E9.mkv; x.mkv"
    assert about["files_sonarr_did_not_import"] == "S1: 2" and about["episodes_by_plex"] is False
    await shelf.place(shelf.item("Season 1/S.S1E1.mkv", 1, 2), shelf.item("Season 1/S.S1E2.mkv", 1, 1))
    rows, about = await order_module.compare(shelf.services, 1, plex, True)
    assert rows[1, 1] == {"sonarr": "S1E2", "file": "S1E1", "release": None, "file_minutes": 23} and rows[1, 9]["file"] == "S1E9"
    assert about["episodes_by_plex"] and about["files_without_a_pair"] == "x.mkv"
    # A file of several episodes is one file, and what Sonarr has imported may have been replaced by another one.
    await shelf.undo()
    (shelf.home / "Season 1/S.S1E1.mkv").rename(shelf.home / "Season 1/S.S1E1-E2.mkv")
    (shelf.home / "Season 1/S.S1E2.mkv").unlink()
    deleted = {"eventType": "episodeFileDeleted", "date": "3", "episodeId": 1, "data": {"reason": "MissingFromDisk"}}
    records = [*await history(1), deleted]

    async def longer(_):
        return records

    shelf.services.sonarr.series_history = longer
    rows, about = await order_module.compare(shelf.services, 1, plex, True)
    assert rows[1, 1]["file"] == rows[1, 2]["file"] == "S1E1-2" and about["files_sonarr_did_not_import"] == "S1: 1-2"
    # Without the disk the rest is still there, and the gap is said aloud.
    shelf.services.media = Media(())
    rows, about = await order_module.compare(shelf.services, 1, plex, False)
    assert rows[1, 2]["release"] == "S1E5" and "TV_FOLDER" in about["problem"] and about["files_without_a_pair"] is None


async def test_the_report_of_joined_sound_is_read_from_the_disk(tmp_path):
    shelf = Shelf(tmp_path, "Season 1/S.S1E1.mkv", "Season 1/S.S1E1.mka", "Season 7/S.S7E8.mkv", "Season 7/S.S7E8.mka", "Season 1/S.S1E3.vob", "Season 1/S.S1E3.mka")
    sonarr = shelf.services.sonarr

    def answer(value):
        async def call(*_):
            return value

        return call

    async def script(*_):
        for name in ("Season 1/S.S1E1.mka", "Season 7/S.S7E8.mka"):
            (shelf.home / name).unlink()

    # The script has taken the request, so the tag is gone. Sonarr does not know S7E8.
    file = {"id": 5, "size": 60, "path": str(shelf.home / "Season 1/S.S1E1.mkv"), "mediaInfo": {"audioLanguages": "rus/eng"}}
    notification = {"implementation": "CustomScript", "fields": [{"name": "path", "value": "/config/join-audio.sh"}]}
    for name, value in {
        "notifications": [notification], "episode_files": [file], "episodes": [], "tags": [], "add_tag": {"id": 1, "label": "x"},
        "send_command": {"id": 1, "status": "completed"},
    }.items():  # fmt: skip
        setattr(sonarr, name, answer(value))
    sonarr.test_notification = script
    found = await imports_module.join(shelf.services, jobs_module.Job("x"), 1)
    assert found["joined"] == [{"episode": "S01E01", "audio_languages": "rus/eng"}, {"episode": "S07E08", "audio_languages": None}]
    assert found["still_separate"] == [{"episode": "S01E03", "tracks": ["S.S1E3.mka"]}] and "still_separate" in found["hint"]


def test_a_name_is_never_written_over(tmp_path):
    for name in ("a", "b"):
        (tmp_path / name).write_text(name)
    with pytest.raises(FileExistsError):
        rename(tmp_path / "a", tmp_path / "b")
    rename(tmp_path / "a", tmp_path / "c")
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {"b": "b", "c": "a"}


async def test_a_sample_is_from_the_middle(monkeypatch, tmp_path):
    drawn = []

    async def page(files, moments):
        drawn.append(([f["label"] for f in files], moments))
        return b"jpeg", []

    monkeypatch.setattr(frames, "page", page)
    # The season is read from the disk: Sonarr may not know some of its episodes.
    shelf = Shelf(tmp_path, *(f"Season 2/S.S2E{n}.mkv" for n in range(1, 26)), "Season 1/S.S1E1.mkv", "Season 2/film.mkv")
    services = shelf.services

    async def ask(**options):
        asked = {"start": 0, "end": 120, "step": 3, "offset": 0, "sample": None} | options
        return await titles(services, jobs_module.Job("x"), 1, 2, None, None, **asked)

    found = await ask(sample=2)
    assert [labels for labels, _ in drawn] == [["S2E12"], ["S2E13"]] and len(drawn[0][1]) == 41 and "next_offset" in found
    assert found["next_offset"] is None and found["files_total"] == 25 and found["without_a_number_in_the_name"] == [str(shelf.home / "Season 2/film.mkv")]
    assert found["pictures"][0]["lines"][0] == "S2E12: 0:00 0:03 0:06 0:09 0:12 0:15" and len(found["pictures"][0]["lines"]) == 7
    drawn.clear()
    found = await ask(start=26, end=41)
    assert [len(labels) for labels, _ in drawn] == [7, 7, 7, 4] and drawn[0][0][:2] == ["S2E1", "S2E2"]
    assert found["paths"]["S2E25"] == str(shelf.home / "Season 2/S.S2E25.mkv") and found["pictures"][3]["lines"][3] == "S2E25: 0:26 0:29 0:32 0:35 0:38 0:41"
    # A library whose names have no numbers of this kind: the paths are given, so the way goes on.
    with pytest.raises(ServiceError, match="season 5") as error:
        await titles(services, jobs_module.Job("x"), 1, 5, None, None, 0, 120, 3, 0, None)
    assert error.value.details["files"] == [str(shelf.home / "Season 2/film.mkv")]
    for wrong in ({"end": 126}, {"start": 5, "end": 4}):
        with pytest.raises(ServiceError, match="1 to 42"):
            await ask(**wrong)


async def test_series_by_plex_are_a_work_and_not_a_row(tmp_path):
    """Sonarr sees gaps in one of them and none in the other, and neither says anything about the files."""

    class Fake:
        async def wanted(self):
            return [{"seriesId": n, "seasonNumber": 1, "episodeNumber": 2, "airDateUtc": f"2026-0{n}-01T00:00:00Z"} for n in (1, 2)]

        async def series(self):
            return [{"id": n, "tvdbId": n * 10, "title": f"Series {n}", "path": str(tmp_path / "tv" / str(n))} for n in (1, 2, 3, 4)]

        async def episodes(self, _):
            return []

    orders_now = Orders(str(tmp_path / "state"))
    services = SimpleNamespace(sonarr=Fake(), orders=orders_now, media=Media((str(tmp_path / "tv"),)))
    for name in ("2/Season 14/S.S14E5-E6.mkv", "2/Season 2/S.S2E40.mkv", "2/Specials/S.S0E99.mkv"):
        (tmp_path / "tv" / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "tv" / name).write_text("x")
    usual = await search_module.wanted_list(services)
    assert [r["series_id"] for r in usual["wanted"]] == [2, 1] and usual["by_plex"] == [] and usual["how"] is None
    for tvdb in (20, 30):
        orders_now.put({"tvdb_id": tvdb, "series": "x", "by_plex": True, "work": None})
    found = await search_module.wanted_list(services)
    assert [r["series_id"] for r in found["wanted"]] == [1] and found["episodes_total"] == 1
    assert [r["series_id"] for r in found["by_plex"]] == [2, 3] and not any("Missing" in r["card"] for r in found["by_plex"])
    assert "plex_order" in found["how"] and "not complete yet" in found["hint"]
    # Sonarr does not know the files of season 14, the disk does.
    assert [r["card"]["Have"] for r in found["by_plex"]] == ["S14E6", "nothing"]
    # Videos without readable numbers are not "nothing".
    (tmp_path / "tv/3").mkdir()
    (tmp_path / "tv/3/Show 1x02.mkv").write_text("x")
    assert "Have" not in (await search_module.wanted_list(services))["by_plex"][1]["card"]
    services.media = Media(())
    assert "Have" not in (await search_module.wanted_list(services))["by_plex"][0]["card"]


def test_every_parameter_is_explained():
    from mcp.server.mcpserver import MCPServer

    from media_agent import main as main_module
    from media_agent.services import Services

    services = Services.create(Config.from_env(ENV))
    mcp = MCPServer("texts")
    for module in (main_module.search, main_module.grab, main_module.imports, main_module.copying, main_module.order,
                   main_module.rearranging, main_module.settings, main_module.logs, main_module.sites):  # fmt: skip
        module.register(mcp, services)
    tools = asyncio.run(mcp.list_tools())
    bare = []
    for tool in tools:
        assert len(tool.description) <= 2000, tool.name
        for owner, schema in ((tool.name, tool.input_schema), *tool.input_schema.get("$defs", {}).items()):
            bare += [f"{owner}.{name}" for name, about in schema.get("properties", {}).items() if not about.get("description")]
    assert not bare and len(tools) == 23


async def test_similar_series_do_not_wait_for_the_internet(monkeypatch):
    monkeypatch.setattr(search_module, "LOOKUP_WAIT", 0.05)
    lookups = {"slow": 5, "down": 0}

    class Fake:
        def __getattr__(self, name):
            async def answer(*args):
                if name == "lookup":
                    await asyncio.sleep(lookups[mode])
                    raise ServiceError("Sonarr", "is unavailable")
                return [{"id": 7, "title": "Dark Matter", "tvdbId": 1}] if name == "series" else []

            return answer

    for mode, reason in (("slow", "did not answer in time"), ("down", "is unavailable")):
        found = await search_module.overview(SimpleNamespace(sonarr=Fake(), orders=Orders("")), "Dark", None, None)
        assert [s["series_id"] for s in found["similar_in_library"]] == [7] and reason in found["hint"]


async def test_a_magnet_link_is_used_when_the_file_does_not_come():
    async def fetch(*_, **__):
        return Page(404, b"", "")

    services = SimpleNamespace(
        web=SimpleNamespace(fetch=fetch), jackett=SimpleNamespace(local_link=str), config=SimpleNamespace(jackett_tracker_timeout=1)
    )
    both = jackett_release({"Title": "A", "Link": "http://t/1", "MagnetUri": "magnet:?xt=urn:btih:" + "a" * 40})
    assert await load_torrent(services, both) is None
    with pytest.raises(ServiceError, match="code 404"):
        await load_torrent(services, jackett_release({"Title": "A", "Link": "http://t/1"}))


async def test_tracks_of_other_episodes():
    async def media_management():
        return {"importExtraFiles": True, "extraFileExtensions": "mka,ac3"}

    services = SimpleNamespace(sonarr=SimpleNamespace(media_management=media_management))
    names = ["R/1.mkv", "R/10.mkv", "R/Sound/1.mka", "R/Sound/1.ac3", "R/Sound/10.mka"]
    plan = await track_plan(services, [File(n, 1, True, 1) for n in names], ["/d/R/1.mkv", "/d/R/10.mkv"])
    # Sonarr would take the sound of the tenth episode for the first one.
    assert plan["foreign"] == {"/d/R/1.mkv": ["R/Sound/10.mka"]}
    assert plan["for_library"] == ["1.mka", "1.ac3", "10.mka"] and "same extension" not in plan["hint"]
    # Without the inner folders nothing of this is taken, and the report must not say otherwise.
    plan = await track_plan(services, [File(n, 1, True, 1) for n in names], ["/d/R/1.mkv", "/d/R/10.mkv"], inner=False)
    assert plan["for_library"] == [] and plan["foreign"] == {} and plan["left_in_download"] == 3
    # The same season and episode is enough for Sonarr, whatever the rest of the name is.
    named = [File(n, 1, True, 1) for n in ("R/X.S01E01.1080p.mkv", "R/A/X.S01E01.mka", "R/B/S01E01.mka", "R/A/X.S01E02.mka")]
    plan = await track_plan(services, named, ["/d/R/X.S01E01.1080p.mkv"])
    assert plan["for_library"] == ["X.S01E01.mka", "S01E01.mka"] and "same extension" in plan["hint"] and not plan["foreign"]
    # Sonarr does not look into the folder of another season.
    apart = [File(n, 1, True, 1) for n in ("R/A/1.mkv", "R/B/10.mkv", "R/B/10.mka")]
    assert (await track_plan(services, apart, ["/d/R/A/1.mkv", "/d/R/B/10.mkv"]))["foreign"] == {}


async def test_a_track_of_two_videos_stays_with_the_one_that_is_left():
    switched = {}

    class Fake:
        files = [File(n, 1, True, 1) for n in ("R/S1/01.mkv", "R/S2/01.mkv", "R/Sound/01.mka", "R/S1/01.ass")]

        async def find(self, _):
            return {"name": "R", "hash": "a", "progress": 1}

        async def all_files(self, _):
            return self.files

        async def switch_files(self, _, positions, wanted):
            switched[wanted] = positions

    services = SimpleNamespace(qbittorrent=Fake())
    await change_files(services, "a", ["S2/01.mkv"], ["S1/01.mkv"])
    assert switched == {True: {1, 2}, False: {0, 3}}
    await change_files(services, "a", ["Sound/01.mka"], ["S1/01.mkv"])
    assert switched == {True: {2}, False: {0, 3}}
    await change_files(services, "a", [], ["S1/01.mkv", "Sound/01.mka"])
    assert switched[False] == {0, 2, 3}


def test_files_of_the_torrent_behind_the_paths_of_sonarr():
    files = [File("01.mkv", 1, True, 1), File("R/01.mkv", 1, True, 0.5)]
    assert file_of("/downloads/R/01.mkv", files) is files[1] and file_of("D:\\dl\\R\\01.mkv", files) is files[1]
    assert file_of("/downloads/02.mkv", files) is None


async def test_a_cookie_under_any_name_stays_out_of_the_log(caplog):
    caplog.set_level(logging.INFO)
    server = LoggingServer("x")
    with pytest.raises(Exception):  # noqa: B017 - any refusal will do
        await server.call_tool("set_site_cookie", {"site": "t.example", "value": "uid=secret"})
    assert "secret" not in caplog.text and "t.example" in caplog.text


async def test_bridge_answers_every_request():
    """bridge.sh with a real server: answers side by side, a key with quotes, errors under the right id."""
    key, seen = 'a"b\\c', []

    async def app(scope, receive, send):
        request = Request(scope, receive)
        message = json.loads(await request.body())
        seen.append(request.headers["authorization"])
        if message["method"] == "slow":
            await asyncio.sleep(1)
        if message["method"] == "moved":
            answer = Response(status_code=302, headers={"location": "/"})
        elif message["method"] == "refused":
            answer = Response(status_code=401)
        else:
            text = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"protocolVersion": "1"}}, separators=(",", ":"))
            answer = Response(f"event: message\ndata: {text}\n\n", media_type="text/event-stream")
        await answer(scope, receive, send)

    server = uvicorn.Server(uvicorn.Config(app, port=18999, log_config=None, lifespan="off"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"method": "slow", "id": 2, "params": {"id": 77}},
        {"method": "quick", "params": {"a": {"id": 78}}, "id": "three"},
        {"jsonrpc": "2.0", "method": "moved", "id": 4, "params": {}},
        {"jsonrpc": "2.0", "id": 5, "method": "refused"},
    ]
    process = await asyncio.create_subprocess_exec(
        "bash", str(BRIDGE), "http://127.0.0.1:18999/mcp", env={**os.environ, "MCP_TOKEN": key},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, _ = await asyncio.wait_for(process.communicate("\n".join(map(json.dumps, lines)).encode()), 20)
    server.should_exit = True
    await task
    answers = [json.loads(text) for text in out.decode().splitlines()]
    assert {a["id"]: "error" in a for a in answers} == {1: False, 2: False, "three": False, 4: True, 5: True}
    # The slow one was asked second and has answered last.
    assert answers[-1]["id"] == 2 and set(seen) == {f"Bearer {key}"}


async def test_comments_stop_when_qbittorrent_is_down():
    asked = []

    class Fake:
        async def comment(self, download_id):
            asked.append(download_id)
            if download_id == "gone":
                raise ServiceError("qBittorrent", "x", status=404)
            if download_id == "down":
                raise ServiceError("qBittorrent", "x")
            return "see http://t/1 here"

    services = SimpleNamespace(qbittorrent=Fake())
    assert await comment_pages(services, ["gone", "a", "down", "b"]) == {"a": "http://t/1"}
    assert asked == ["gone", "a", "down"]


async def test_a_release_kept_apart_is_not_offered_for_the_import():
    from media_agent.clients.qbittorrent import File
    from media_agent.tools.grab import change_files, leave_only

    files = [File("a/1.mkv", 5, True, 1.0), File("a/2.mkv", 5, False, 0.0)]
    torrent = {"name": "a", "hash": "h", "progress": 0.5, "category": ""}

    async def nothing(*_):
        return None

    async def refuse(*_):
        raise ServiceError("qBittorrent", "is busy", "")

    async def find(_):
        return torrent

    async def all_files(_):
        return files

    client = SimpleNamespace(find=find, all_files=all_files, switch_files=nothing)
    services = SimpleNamespace(qbittorrent=client, config=SimpleNamespace(sonarr_category="tv-sonarr"))
    assert "Sonarr does not see this torrent" in (await change_files(services, "h", ["a/2.mkv"], []))["hint"]
    torrent["category"] = "tv-sonarr"
    assert "pending_imports" in (await change_files(services, "h", ["a/2.mkv"], []))["hint"]
    torrent["category"] = "films"
    hint = (await change_files(services, "h", ["a/2.mkv"], []))["hint"]
    assert "category of the person" in hint and "pending_imports" not in hint
    assert grab_module.added_on(-1) is None
    services.config.sonarr_category, services.sonarr = "", SimpleNamespace(download_clients=refuse)
    assert "did not answer" in (await change_files(services, "h", ["a/2.mkv"], []))["hint"]
    # When Sonarr itself watches the name of our label, nothing is hidden from it.
    services.config.sonarr_category = "media-agent"
    with pytest.raises(ServiceError, match="Nothing was downloaded"):
        await grab_module.grab_directly(services, None, [], False)

    async def torrents(**_):
        return [torrent | {"category": "media-agent", "progress": 1}]

    client.torrents = torrents
    found = await grab_module.list_downloads(services, False)
    assert found["downloads"][0]["past_sonarr"] is None
    for category, own in (("", True), ("media-agent", True), ("tv-sonarr", None)):
        assert grab_module.download_fact(torrent | {"category": category})["past_sonarr"] is own
    # The files could not be chosen: the hash is named.
    client.switch_files = refuse
    failed = await leave_only(services, SimpleNamespace(hash="h"), ["a/1.mkv"], {})
    assert "problem" in failed and "its hash is h" in failed["hint"]
