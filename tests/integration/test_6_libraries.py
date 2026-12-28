"""Every library function the server calls, on the real services: one success and one failure."""

import inspect
import os

import pytest

from media_agent.clients import sonarr as sonarr_module
from media_agent.clients.jackett import JackettClient
from media_agent.clients.qbittorrent import QbittorrentClient
from media_agent.clients.sonarr import SonarrClient
from media_agent.compact import Redactor
from media_agent.errors import ServiceError
from stand import JACKETT, QBITTORRENT, RUSSIAN_DARK, SONARR

HASH = "a" * 40

READS = {
    "status": {},
    "series": {},
    "series_by_id": {"series_id": 1},
    "lookup": {"term": "tvdb:334824"},
    "episodes": {"series_id": 1, "season": 1},
    "episode_files": {"series_id": 1},
    "series_history": {"series_id": 1, "season": 1},
    "download_history": {"download_id": HASH},
    "queue": {},
    "releases": {"timeout": 60, "episode_id": 1},
    "manual_import": {"download_id": HASH},
    "download_clients": {},
    "media_management": {},
    "wanted": {},
    "log_records": {"count": 5},
    "quality_definitions": {},
    "languages": {},
    "root_folders": {},
    "indexer_schema": {},
    "notifications": {},
    "tags": {},
    "settings": {"section": "indexers"},
}
WRITES = {
    "grab": {"body": {"guid": "x", "indexerId": 1}},
    "send_command": {"body": {"name": "RefreshMonitoredDownloads"}},
    "remove_queue_item": {"queue_id": 1},
    "add_series": {"body": {"tvdbId": 1, "title": "x"}},
    "add_tag": {"label": ""},
    "remove_tag": {"tag_id": 999999},
    "test_notification": {"body": {"name": "x"}, "timeout": 30},
    "update_setting": {"section": "quality_profiles", "body": {"id": 1, "name": "x"}},
    "create_setting": {"section": "custom_formats", "body": {"name": "x"}},
}


@pytest.fixture
def client(stand, dark):
    return SonarrClient(SONARR, stand.sonarr_key, Redactor())


def test_the_lists_are_complete():
    public = {n for n, f in inspect.getmembers(SonarrClient, inspect.iscoroutinefunction) if not n.startswith("_")}
    assert public == {*READS, *WRITES, "command", "setting"}


@pytest.mark.parametrize("name", READS)
async def test_sonarr_read(client, name):
    assert await getattr(client, name)(**READS[name]) is not None


@pytest.mark.parametrize("name", [*READS, *WRITES])
async def test_sonarr_wrong_key(stand, dark, name):
    wrong = SonarrClient(SONARR, "0" * 32, Redactor())
    with pytest.raises(ServiceError) as error:
        await getattr(wrong, name)(**{**READS, **WRITES}[name])
    assert error.value.status == 401 and "key" in error.value.reason


async def test_sonarr_missing_objects(client):
    for call in (client.series_by_id(9999), client.setting("indexers", 9999), client.setting("custom_formats", 9999)):
        with pytest.raises(ServiceError) as error:
            await call
        assert error.value.status == 404
    with pytest.raises(ServiceError) as error:
        await client.grab({"guid": "nosuch", "indexerId": 1, "seriesId": 1, "episodeIds": [1]})
    assert error.value.status == 404 and "cache" in error.value.reason
    with pytest.raises(ServiceError):
        await client.remove_queue_item(999999)


async def test_sonarr_unavailable():
    with pytest.raises(ServiceError) as error:
        await SonarrClient("http://172.17.0.1:1", "0" * 32, Redactor()).status()
    assert error.value.reason == "is unavailable"
    with pytest.raises(ServiceError):
        await SonarrClient("http://172.17.0.1:1", "", Redactor()).status()


async def test_manual_import_command_keeps_files(client, stand):
    """patches/sonarr-py/0001: without it Sonarr gets the command with no files."""
    file = {"path": "/data/nosuch.mkv", "seriesId": 1, "episodeIds": [1], "downloadId": HASH}
    sent = await client.send_command({"name": "ManualImport", "importMode": "copy", "files": [file]})
    seen = await client.command(sent["id"])
    assert seen["body"]["files"][0]["path"] == file["path"] and seen["body"]["importMode"] == "copy"


async def test_paging_reads_everything(client, stand, monkeypatch, bebop):
    """Pages of three records give the same as one big page."""
    records = (await stand.sonarr("GET", "/history", params={"pageSize": 1000}))["records"]
    by_download: dict[str, int] = {}
    for record in records:
        if record.get("downloadId"):
            by_download[record["downloadId"]] = by_download.get(record["downloadId"], 0) + 1
    download_id = max(by_download, key=by_download.get)
    assert by_download[download_id] > 10
    monkeypatch.setattr(sonarr_module, "PAGE", 3)
    assert len(await client.download_history(download_id.lower())) == by_download[download_id]
    assert {r["id"] for r in await client.queue()} == {r["id"] for r in await stand.queue()}


async def test_qbittorrent(stand):
    client = QbittorrentClient(QBITTORRENT, "admin", "adminadmin")
    assert await client.version() == "v4.2.5"
    torrents = await client.torrents()
    assert torrents and await client.torrents(category="nosuch") == []
    assert (await client.find(torrents[0]["hash"].upper()))["hash"] == torrents[0]["hash"]
    assert await client.find(HASH) is None
    with pytest.raises(ServiceError) as error:
        await client.comment(HASH)
    assert error.value.status == 404
    # Adding garbage is refused, whatever the text of the answer is.
    with pytest.raises(ServiceError):
        await client.add(b"not a torrent", HASH, "x")
    for url, password in ((QBITTORRENT, "wrong-password"), ("http://172.17.0.1:1", "adminadmin")):
        with pytest.raises(ServiceError):
            await QbittorrentClient(url, "admin", password).version()


async def test_jackett(stand):
    redactor = Redactor()
    client = JackettClient(JACKETT, "", redactor)
    assert {t["id"] for t in await client.trackers()} == {"standtracker", "standbroken"}
    assert 5070 in await client.categories("standtracker")
    rows, problem = await client.search("standtracker", RUSSIAN_DARK, 30)
    assert rows and problem is None
    assert "***" in redactor.text(rows[0]["Link"])
    rows, problem = await client.search("standbroken", RUSSIAN_DARK, 30)
    assert rows == [] and problem
    for bad in (
        JackettClient(JACKETT, "wrong-key-000", Redactor()),
        JackettClient("http://172.17.0.1:1", "", Redactor()),
    ):
        with pytest.raises(ServiceError):
            await bad.trackers()
    with pytest.raises(ServiceError):
        await client.search("nosuch", "x", 30)


def test_the_environment_is_the_stand():
    assert "172.17.0.1" in os.environ["SONARR_URL"]
