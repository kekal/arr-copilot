"""The stand seen from the tests: direct access to every service, and the server as an MCP client sees it."""

import asyncio
import json
import os
import time

import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

SONARR = os.environ["SONARR_URL"]
JACKETT = os.environ["JACKETT_URL"]
QBITTORRENT = os.environ["QBITTORRENT_URL"]
TRACKER = os.environ["TRACKER_URL"]
AGENT = os.environ["AGENT_URL"]
TOKEN = os.environ["MCP_TOKEN"]
# "Dark" and "Translation" in Russian: real trackers write in Russian, the escapes keep the tests in English.
RUSSIAN_DARK = "\u0422\u044c\u043c\u0430"
# A title only the guide of the stand knows: "Made-up name".
MADE_UP = "\u041f\u0440\u0438\u0434\u0443\u043c\u0430\u043d\u043d\u043e\u0435 \u0438\u043c\u044f"
TRANSLATION = "\u041f\u0435\u0440\u0435\u0432\u043e\u0434"
CATEGORY = "tv-sonarr"
PROJECT = "media-agent-stand"


async def until(check, timeout: float = 60, pause: float = 1):
    """Wait until the check returns something true; fails with the last value."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            value = await check()
        except httpx.HTTPError as error:
            value, last = None, error
        else:
            last = value
        if value:
            return value
        assert time.monotonic() < deadline, f"timed out, last value: {last!r}"
        await asyncio.sleep(pause)


class Stand:
    def __init__(self) -> None:
        self.http = httpx.AsyncClient(timeout=60)
        self.docker = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds="/var/run/docker.sock"), base_url="http://docker", timeout=90
        )
        self.sonarr_key = self.jackett_key = ""

    async def close(self) -> None:
        await self.http.aclose()
        await self.docker.aclose()

    # Services

    async def sonarr(self, method: str, path: str, **kwargs):
        response = await self.http.request(
            method, f"{SONARR}/api/v3{path}", headers={"X-Api-Key": self.sonarr_key}, **kwargs
        )
        response.raise_for_status()
        return response.json() if response.content else None

    async def torrents(self, **params) -> dict[str, dict]:
        response = await self.http.get(f"{QBITTORRENT}/api/v2/torrents/info", params=params)
        response.raise_for_status()
        return {t["hash"]: t for t in response.json()}

    async def tracker(self, **state) -> None:
        """Set the behaviour of the tracker; everything not named returns to normal."""
        (await self.http.post(f"{TRACKER}/control", json=state)).raise_for_status()

    async def tracker_requests(self) -> list[str]:
        return (await self.http.get(f"{TRACKER}/control/requests")).json()

    async def queue(self) -> list[dict]:
        answer = await self.sonarr("GET", "/queue", params={"pageSize": 500, "includeUnknownSeriesItems": True})
        return answer["records"]

    async def refresh_queue(self) -> None:
        await self.run_command("RefreshMonitoredDownloads")

    async def run_command(self, name: str, **body) -> None:
        command = await self.sonarr("POST", "/command", json={"name": name, **body})

        async def finished():
            return (await self.sonarr("GET", f"/command/{command['id']}"))["status"] == "completed"

        await until(finished)

    async def waiting(self, download_id: str) -> list[dict]:
        """Wait until Sonarr sees the finished download and cannot import it by itself."""

        async def check():
            await self.refresh_queue()
            return [
                r for r in await self.queue()
                if (r.get("downloadId") or "").upper() == download_id.upper()
                and r.get("trackedDownloadState") in ("importPending", "importBlocked")
                and any(m.get("messages") or m.get("title") for m in r.get("statusMessages") or [])
            ]  # fmt: skip

        return await until(check)

    # Containers

    def container(self, name: str) -> str:
        return PROJECT if name == "media-agent" else f"{PROJECT}-{name}-1"

    async def restart(self, name: str) -> None:
        response = await self.docker.post(f"/containers/{self.container(name)}/restart", params={"t": 10})
        assert response.status_code == 204, response.text
        await self.ready(name)

    async def ready(self, name: str) -> None:
        async def check():
            if name == "sonarr":
                return (await self.http.get(f"{SONARR}/ping")).status_code == 200
            url = os.environ["IMPATIENT_URL"] if name == "impatient" else AGENT
            return (await self.http.get(f"{url}/health")).text == "ok"

        await until(check, 90)

    async def log(self, name: str) -> str:
        response = await self.docker.get(f"/containers/{self.container(name)}/logs", params={"stdout": 1, "stderr": 1})
        return response.content.decode("utf-8", "replace")

    async def run(self, name: str, *command: str) -> str:
        """Run a program inside a container of the stand and return what it has printed."""
        body = {"Cmd": command, "AttachStdout": True, "AttachStderr": True, "Tty": True}
        made = (await self.docker.post(f"/containers/{self.container(name)}/exec", json=body)).json()
        return (await self.docker.post(f"/exec/{made['Id']}/start", json={"Detach": False, "Tty": True})).text

    async def recheck(self, torrent_hash: str) -> None:
        await self.http.post(f"{QBITTORRENT}/api/v2/torrents/recheck", data={"hashes": torrent_hash})
        await asyncio.sleep(1)

        async def complete():
            return (await self.torrents())[torrent_hash]["progress"] == 1

        await until(complete, 30)

    # First set-up

    async def set_up(self) -> None:
        """Configure the services like at home; does nothing on the second call."""
        self.sonarr_key = (await until(self._sonarr_key, 90))["apiKey"]
        await until(self._jackett_answers, 90)
        await until(self._log_in, 60)
        preferences = {
            "save_path": "/data/downloads",
            "dht": False,
            "queueing_enabled": False,
            "web_ui_max_auth_fail_count": 1000,
        }
        await self.http.post(f"{QBITTORRENT}/api/v2/app/setPreferences", data={"json": json.dumps(preferences)})
        await self._set_up_jackett()
        if await self.sonarr("GET", "/rootfolder"):
            return
        await self.sonarr("POST", "/rootfolder", json={"path": "/data/tv"})
        await self.rename_episodes(True)
        await self._add("downloadclient", "QBittorrent", "qBittorrent", {
            "host": "172.17.0.1", "port": int(QBITTORRENT.rsplit(":", 1)[1]), "username": "admin",
            "password": "adminadmin", "tvCategory": CATEGORY,
        }, enable=True)  # fmt: skip
        await self.add_indexer()

    async def add_indexer(self) -> None:
        """Added anew it also forgets the failures: Sonarr stops asking an indexer that failed."""
        for indexer in await self.sonarr("GET", "/indexer"):
            if indexer["name"] == "Chaos":
                await self.sonarr("DELETE", f"/indexer/{indexer['id']}")
        await self._add("indexer", "Torznab", "Chaos", {
            "baseUrl": f"{TRACKER}/torznab", "apiPath": "/api", "apiKey": "stand-indexer-key", "categories": [5000],
            "animeCategories": [5070],
        }, enableRss=False, enableAutomaticSearch=False, enableInteractiveSearch=True)  # fmt: skip

    async def rename_episodes(self, enabled: bool) -> None:
        naming = await self.sonarr("GET", "/config/naming")
        await self.sonarr("PUT", "/config/naming", json={**naming, "renameEpisodes": enabled})

    async def _sonarr_key(self):
        response = await self.http.get(f"{SONARR}/initialize.json")
        return response.json() if response.status_code == 200 else None

    async def _log_in(self):
        answer = await self.http.post(
            f"{QBITTORRENT}/api/v2/auth/login", data={"username": "admin", "password": "adminadmin"}
        )
        return answer.text == "Ok."

    async def _jackett_answers(self):
        return (await self.http.get(f"{JACKETT}/UI/Login")).status_code < 400

    async def _set_up_jackett(self) -> None:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30, base_url=JACKETT) as client:
            await client.get("/UI/Login")
            config = (await client.get("/api/v2.0/server/config")).json()
            self.jackett_key = config["api_key"]
            # The cache would hide every change in the behaviour of the tracker.
            await client.post("/api/v2.0/server/config", json={**config, "cache_enabled": False})
            for tracker in ("standtracker", "standbroken"):
                config = (await client.get(f"/api/v2.0/indexers/{tracker}/Config")).json()
                await client.post(f"/api/v2.0/indexers/{tracker}/Config", json=config)

    async def _add(self, kind: str, implementation: str, name: str, values: dict, **options) -> None:
        template = next(s for s in await self.sonarr("GET", f"/{kind}/schema") if s["implementation"] == implementation)
        for item in template["fields"]:
            item["value"] = values.get(item["name"], item.get("value"))
        await self.sonarr("POST", f"/{kind}", json={**template, "name": name, **options})


class Agent:
    """The server as Claude sees it: a new connection for every call, as after a restart."""

    def __init__(self, url: str = AGENT):
        self.url = url
        self.answers: list[str] = []

    def client(self, token: str = TOKEN):
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60)
        return Client(streamable_http_client(f"{self.url}/mcp", http_client=http))

    async def raw(self, name: str, arguments: dict, progress=None):
        async with self.client() as client:
            started = time.monotonic()
            result = await client.call_tool(name, arguments, progress_callback=progress)
            assert time.monotonic() - started < 40, f"{name} held the connection too long"
        assert result.structured_content is None
        # Pictures may follow the text.
        assert [part.type for part in result.content] == ["text", *["image"] * (len(result.content) - 1)]
        self.answers.append(result.content[0].text)
        return result

    async def call(self, name: str, **arguments) -> dict:
        result = await self.raw(name, arguments)
        value = json.loads(result.content[0].text)
        assert not result.is_error, value
        return value

    async def fail(self, name: str, **arguments) -> dict:
        result = await self.raw(name, arguments)
        value = json.loads(result.content[0].text)
        assert result.is_error, value
        assert value["error"] and value["service"] and value["next_step"], value
        return value

    async def finish(self, answer: dict, timeout: float = 240, failed: bool = False) -> dict:
        """Follow a job to its end, like the agent does."""
        deadline = time.monotonic() + timeout
        while answer.get("state") not in ("done", "failed"):
            assert time.monotonic() < deadline, answer
            result = await self.raw("job_status", {"job_id": answer["job_id"], "wait_seconds": 40})
            answer = json.loads(result.content[0].text)
        assert (answer["state"] == "failed") == failed, answer
        return answer

    async def finish_or(self, answer: dict) -> dict:
        """The answer itself, or the result of the job if the command went to the background."""
        return (await self.finish(answer))["result"] if answer.get("state") == "running" else answer

    async def search(self, series_id: int, season: int = 1, **options) -> tuple[str, dict, list[dict]]:
        started = await self.call("search_start", series_id=series_id, season=season, **options)
        done = await self.finish(started)
        return started["job_id"], done, done["result"]["releases"]


async def episode_ids(agent: Agent, series_id: int, season: int, numbers) -> list[int]:
    overview = await agent.call("series_overview", series_id=series_id, season=season)
    return [e["episode_id"] for e in overview["episodes"] if e["episode"] in numbers]


async def grab(stand: Stand, agent: Agent, series_id: int, words: str, season: int, numbers) -> tuple[str, list[int]]:
    """Find a release through Sonarr, download it and wait until it asks for an import."""
    job_id, _, releases = await agent.search(series_id, season)
    episodes = await episode_ids(agent, series_id, season, numbers)
    before = set(await stand.torrents())
    release_id = topic(releases, words)["release_id"]
    await agent.call("grab_release", job_id=job_id, release_id=release_id, episode_ids=episodes)
    download_id = (set(await stand.torrents()) - before).pop().upper()
    await stand.waiting(download_id)
    return download_id, episodes


def topic(releases: list[dict], words: str) -> dict:
    found = [r for r in releases if words in r["title"]]
    assert len(found) == 1, [r["title"] for r in releases]
    return found[0]
