"""Rules that need no services."""

import asyncio
import base64
import hashlib
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from bencode2 import bencode

from media_agent import jobs as jobs_module
from media_agent import pages as pages_module
from media_agent import web as web_module
from media_agent.cards import card, ranges
from media_agent.clients.guides import Site
from media_agent.clients.jackett import JackettClient, short_error
from media_agent.clients.sonarr import missing
from media_agent.compact import RedactingFormatter, Redactor, clean, human_size, human_time
from media_agent.config import Config, ConfigError, is_local
from media_agent.cookies import Cookies, site_of
from media_agent.errors import ServiceError
from media_agent.facts import comment_pages, page_key
from media_agent.jobs import Jobs
from media_agent.journal import Journal
from media_agent.main import Guard
from media_agent.pages import Descriptions, decode, describe
from media_agent.pending import cells, table
from media_agent.rows import episodes, episodes_in_title, height, row, sound_inside, video_format, without_empty
from media_agent.selection import all_but, find_files, with_tracks
from media_agent.titles import Names, base, from_releases, looks_like, originals, search_names
from media_agent.tools.logs import line
from media_agent.tools.search import EPISODE_SUFFIX, jackett_release, match_series, merge
from media_agent.tools.settings import difference
from media_agent.torrent import Torrent, TorrentError, magnet_hash, parse_torrent
from media_agent.web import Page, Web, shown

# "Dark" in Russian.
RUSSIAN_DARK = "\u0422\u044c\u043c\u0430"
ADDRESS = os.environ.get("SERVER_ADDRESS") or "192.168.0.10"
ENV = {
    "MCP_TOKEN": "t", "SONARR_URL": "http://a/", "JACKETT_URL": "http://b",
    "QBITTORRENT_URL": "http://c", "QBITTORRENT_USERNAME": "u", "QBITTORRENT_PASSWORD": "p",
}  # fmt: skip


def test_config():
    config = Config.from_env(ENV)
    assert config.sonarr_url == "http://a" and config.jackett_url_for_sonarr == "http://b"
    assert config.allowed_hosts == ()
    assert Config.from_env(ENV | {"ALLOWED_HOSTS": "NAS.example.com:8765, b.org,"}).allowed_hosts == (
        "nas.example.com",
        "b.org",
    )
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
    text = line({"time": datetime(2026, 1, 1, tzinfo=UTC), "level": "Warn", "from": "X", "message": message})
    assert text.startswith("2026-01-01 00:00:00 WARN X: GET http://t/announce/***?x=1 Cookie: ***")
    for secret in ("0123456789abcdef", "bb_session", "qwerty", "abc,"):
        assert secret not in text
    parts = line({"time": datetime(2026, 1, 1, tzinfo=UTC), "level": "Info", "from": "", "message": "hash " + "a" * 40})
    assert parts == "2026-01-01 00:00:00 INFO hash " + "a" * 40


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
    assert originals(skeleton) == ["Skeleton Knight in Another World", "Gaikotsu Kishi-sama, Tadaima Isekai"]
    # The original titles are added, a shorter title of the agent takes the place of a longer one.
    assert search_names(("Gaikotsu Kishi-sama",), skeleton) == [
        "Gaikotsu Kishi-sama",
        "Skeleton Knight in Another World",
    ]
    assert search_names((), {"title": "Dark"}) == ["Dark"]
    # Releases write "wo", "o" or "o (wo)", so the title is cut there; one word that is left would be too little.
    potion = {"title": "Suki na Hito ni Horegusuri wo Irai sareta Majo"}
    assert search_names((), potion) == ["Suki na Hito ni Horegusuri"]
    assert search_names(("Horegusuri",), potion) == ["Horegusuri"]
    assert search_names(("Horegusuri o (wo) Irai Sareta Majo",), {"title": "X"}) == ["Irai Sareta Majo", "X"]
    assert search_names((), {"title": "Hige wo Soru"}) == ["Hige wo Soru"]
    assert len(search_names(tuple("abcdefg"), skeleton)) == 5
    assert [base(t) for t in ("Name 2nd Season", "Name II", "Name S2", "Area 51", "II")] == [
        "Name",
        "Name",
        "Name",
        "Area 51",
        "II",
    ]


def test_releases_of_the_same_series():
    known = ["Hello, I Am a Witch!", "Suki na Hito ni Horegusuri wo Irai sareta Majo"]
    for title in ("X / Suki na Hito ni Horegusuri o Irai Sareta [TV]", "[G] hello i am a witch - 01-12", "Hello, I Am a Witch! S2"):
        assert looks_like(title, known)
    # Jackett has cut out the name.
    assert looks_like(" E1-12 - 2026  DUB (Studio), Sub WEBDL 1080p - RUSSIAN", known) and looks_like(" / S2E1-8 - 2025 MVO", known)
    assert not any(looks_like(t, known) for t in ("Suki na Hito", "Escape S01", "E.R. 1994", "Hello, I Am a Witcher", "")) and not looks_like("X", [""])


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


async def test_a_guide_is_asked_with_care():
    asked = []

    def answer(request):
        asked.append(time.monotonic())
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

    def row(files=release, sizes=None, imported=None, season=1, expected=(), own=library):
        found = cells(files, episodes, own, sizes or {}, imported or {}, season, list(expected))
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
    strange = row([{"name": "R/one.mkv", "size_bytes": 1}, {"name": "R/two.mkv", "size_bytes": 1}])
    assert strange == ["not recognised: 2 files", "S1: 1-3", *["not stated"] * 3]
    # A pack of a series with one season needs no season, with several it stays open.
    assert row(season=None)[0] == "S1: 1-4"


async def test_the_queue_without_qbittorrent():
    asked = []

    class Fake:
        def __getattr__(self, name):
            async def answer(*args):
                if name == "all_files":
                    asked.append(args)
                    raise ServiceError("qBittorrent", "has banned the login", "Wait an hour", status=status)
                return {"series_by_id": {"id": 1, "title": "Dark"}, "russian": {}, "comment": ""}.get(name, [])

            return answer

    fake = Fake()
    services = SimpleNamespace(sonarr=fake, qbittorrent=fake, names=fake)
    episode = {"seasonNumber": 1, "episodeNumber": 12}
    waiting = {"status": "completed", "trackedDownloadState": "importPending", "seriesId": 1, "episode": episode}
    queue = [waiting | {"downloadId": i, "title": i} for i in ("A", "B", "C")]
    status = None
    rows, problem = await table(services, queue)
    # Asked once, said aloud, and the guess of Sonarr is not called a new episode.
    assert len(asked) == 1 and "has banned the login" in problem and "Wait an hour" in problem and len(rows) == 3
    assert all("New" not in r["columns"] and "Overwrites" not in r["columns"] for r in rows)
    # A deleted torrent is an ordinary thing.
    status = 404
    rows, problem = await table(services, queue)
    assert len(asked) == 4 and problem is None and len(rows) == 3


async def test_russian_titles_are_kept(tmp_path):
    asked = []

    class Guide:
        async def by_tvdb_id(self, tvdb_id):
            asked.append(tvdb_id)
            return [RUSSIAN_DARK] if tvdb_id == 1 else []

    known, unknown = {"id": 7, "tvdbId": 1, "title": "Dark"}, {"id": 8, "tvdbId": 2, "title": "Light"}
    written = {"id": 9, "tvdbId": 3, "title": "Night"}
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
    assert expected == sorted(expected)


def test_what_titles_and_files_tell():
    assert [height(t) for t in ("1920x800", "4K HDR", "720p", "1280x720", "2026", "x265")] == [
        1080,
        2160,
        720,
        720,
        None,
        None,
    ]
    assert video_format("no", "a.h264.mkv", "HEVC") == "H.264" and video_format("AVI XviD") == "XviD"
    names = files("[Group] Name 2 - {:02d} [1080p x265 10bit][AABBCCDD].mkv", range(1, 4))
    assert episodes(names) == ("1-3", 3)
    # A short extra is not an episode.
    assert episodes([*names, {"name": "NCOP.mkv", "size_bytes": 10}]) == ("1-3", 3)
    assert episodes(files("S02E{:02d}.mkv", [1, 2, 5])) == ("S2: 1-2, 5", 3)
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
            case "/big":
                return httpx.Response(200, content=b"x" * (web_module.MAX_BYTES + 1))
        return httpx.Response(200, content=b"ok")

    async def internal(host):
        return not host.endswith(".example")

    monkeypatch.setattr(web_module, "is_internal", internal)
    web = Web("http://10.0.0.5:9117", ("http://10.0.0.5:8989",))
    web._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert (await web.fetch("http://t.example/x", 5)).content == b"ok"
    assert (await web.fetch("http://t.example/jackett", 5)).content == b"ok"
    assert (await web.fetch("http://10.0.0.5:8989/x", 5)).content == b"ok"
    assert await web.fetch("http://t.example/magnet", 5) == "magnet:?xt=urn:btih:1"
    for path in ("inside", "loop", "file", "big"):
        with pytest.raises(ServiceError):
            await web.fetch(f"http://t.example/{path}", 5)
    with pytest.raises(ServiceError):
        await web.fetch("http://192.168.1.1/x", 5)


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

    job, created = jobs.start("search", work, "key")
    assert created and jobs.start("search", work, "key") == (job, False)
    reports = []

    async def report(elapsed, message):
        reports.append(message)

    asyncio.get_running_loop().call_later(
        0.05, lambda: job.update("jackett_search", trackers_done=4, trackers_total=7, found=34)
    )
    await jobs.wait(job, 0.2, report)
    assert list(dict.fromkeys(reports)) == ["4 of 7 trackers answered, found 34"] and job.finished is None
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


def test_repeats_are_only_the_same_hash_or_page():
    def release(title, page, info_hash=None):
        return jackett_release({"Title": title, "Details": page, "InfoHash": info_hash})

    unique = {}
    for item in (
        release("A", "http://t/1"), release("A", "http://t/2"), release("B", "https://www.t/1/"),
        release("C", "http://t/3", "AA"), release("D", "http://u/9", "aa"), release("E", None), release("E", None),
    ):  # fmt: skip
        merge(unique, item)
    assert sorted(r.title for r in {id(r): r for r in unique.values()}.values()) == ["A", "A", "C", "E", "E"]
    assert page_key("http://t/v.php?b=2&a=1#c") == page_key("https://www.t/v.php?a=1&b=2")


def test_names():
    library = [
        {"title": "Dark", "alternateTitles": [{"title": RUSSIAN_DARK}]},
        {"title": "Dark Matter"},
        {"title": "\u0427\u0451\u0440\u043d\u043e\u0435 \u0437\u0435\u0440\u043a\u0430\u043b\u043e"},
    ]
    assert [s["title"] for s in match_series(library, RUSSIAN_DARK.lower())] == ["Dark"]
    assert [s["title"] for s in match_series(library, "Dark")] == ["Dark"]
    assert [s["title"] for s in match_series(library, "matter")] == ["Dark Matter"]
    assert (
        match_series(library, "\u0427\u0435\u0440\u043d\u043e\u0435  \u0417\u0435\u0440\u043a\u0430\u043b\u043e")
        and not match_series(library, "ark")
        and not match_series(library, "!")
    )
    assert [EPISODE_SUFFIX.sub("", n) for n in (f"{RUSSIAN_DARK} S02E05", "Dark s02", "Dark E5", "Area 51")] == [
        RUSSIAN_DARK, "Dark", "Dark", "Area 51",
    ]  # fmt: skip


def test_settings_helpers():
    assert difference({"a": 1, "f": {"x": 1, "y": 2}}, {"a": 1, "f": {"x": 3, "y": 2}}) == [
        {"field": "f.x", "old": 1, "new": 3}
    ]
    assert missing({"a": 1, "b": [{"c": 2, "d": None}]}, {"a": 1, "b": [{}]}) == ["b.c"]
    assert missing({"a": [1]}, {"a": [1]}) == []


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
