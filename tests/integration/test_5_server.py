"""Access, secrets, restarts."""

import asyncio
import io
import json
import os
import zipfile

import httpx

from stand import AGENT, RUSSIAN_DARK, TOKEN

CHANGING = {"add_series", "grab_release", "import_files", "remove_from_queue", "update_sonarr_settings", "set_site_cookie", "choose_files", "join_audio", "copy_episodes", "rearrange_episodes", "mark_plex_order"}


async def test_access(stand):
    async with httpx.AsyncClient() as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"Accept": "application/json, text/event-stream"}
        assert (await client.post(f"{AGENT}/mcp", json=body, headers=headers)).status_code == 401
        for wrong in ("Bearer wrong", f"Bearer {TOKEN}x", TOKEN, "Bearer cl\u00e9".encode()):
            answer = await client.post(f"{AGENT}/mcp", json=body, headers=headers | {"Authorization": wrong})
            assert answer.status_code == 401
        headers["Authorization"] = f"Bearer {TOKEN}"
        answer = await client.post(f"{AGENT}/mcp", json=body, headers=headers | {"Host": "evil.example"})
        assert answer.status_code == 421
        answer = await client.post(
            f"{AGENT}/mcp", json=body, headers=headers | {"Host": f"{os.environ['SERVER_ADDRESS']}:8765"}
        )
        assert answer.status_code == 200
        answer = await client.post(f"{AGENT}/mcp", json=body, headers=headers | {"Origin": "http://evil.example"})
        assert answer.status_code == 403
        health = await client.get(f"{AGENT}/health")
        assert (health.status_code, health.text) == (200, "ok")


async def test_extension_for_the_app(stand):
    """The server gives an installable file with its own address and without any key."""
    async with httpx.AsyncClient() as client:
        answer = await client.get(f"{AGENT}/media-agent.mcpb")
        assert (await client.get(f"{AGENT}/media-agent.mcpb", headers={"Host": "evil.example"})).status_code == 421
    archive = zipfile.ZipFile(io.BytesIO(answer.content))
    manifest = json.loads(archive.read("manifest.json"))
    assert manifest["user_config"]["url"]["default"] == f"{AGENT}/mcp"
    # Behind a proxy with a certificate the key must not go out in clear text.
    async with httpx.AsyncClient() as client:
        behind = await client.get(f"{AGENT}/media-agent.mcpb", headers={"X-Forwarded-Proto": "https"})
    outside = json.loads(zipfile.ZipFile(io.BytesIO(behind.content)).read("manifest.json"))
    assert outside["user_config"]["url"]["default"].startswith("https://")
    assert set(archive.namelist()) == {"manifest.json", "bridge.ps1", "bridge.sh"}
    config = manifest["server"]["mcp_config"]
    assert "${__dirname}/bridge.sh" in config["args"]
    assert "${__dirname}/bridge.ps1" in config["platform_overrides"]["win32"]["args"]
    assert TOKEN.encode() not in b"".join(archive.read(name) for name in archive.namelist())


async def test_texts_and_hints_for_the_agent(agent, stand):
    async with agent.client() as client:
        assert "guide" in client.instructions and len(client.instructions) <= 2000
        text = (await client.call_tool("guide")).content[0].text
        assert "Do not trust the numbers" in text and "Limits" in text and text.endswith("reread this answer.")
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert len(tools) == 23
    # Clients cut long texts without a warning.
    assert all(len(t.description) <= 2000 for t in tools.values())
    first = {"series_overview", "wanted", "search_start", "pending_imports", "downloads", "sonarr_settings"}
    assert {n for n, t in tools.items() if "call guide first" in t.description} == first
    assert {name for name, tool in tools.items() if not tool.annotations.read_only_hint} == CHANGING
    # Every step in the library tells the whole order of the work.
    steps = {"import_files", "copy_episodes", "join_audio", "rearrange_episodes", "mark_plex_order"}
    assert {n for n, t in tools.items() if "One of these commands works at a time" in t.description} == steps
    assert {n for n, t in tools.items() if t.annotations.destructive_hint} == {"import_files", "update_sonarr_settings", "rearrange_episodes", "copy_episodes"}
    assert all(
        t.description and t.output_schema is None and t.annotations.idempotent_hint is not None for t in tools.values()
    )


async def test_the_container_is_locked_down(stand):
    info = (await stand.docker.get(f"/containers/{stand.container('media-agent')}/json")).json()
    assert info["Config"]["User"] == "10001:10001"
    # A read-only root is also the reason why nothing is written outside of the two places below.
    assert info["HostConfig"]["ReadonlyRootfs"] and list(info["HostConfig"]["Tmpfs"]) == ["/tmp"]
    assert info["HostConfig"]["CapDrop"] == ["ALL"] and "no-new-privileges:true" in info["HostConfig"]["SecurityOpt"]
    # The only place that stays is for the cookies of sites and the Russian titles.
    assert [m["Destination"] for m in sorted(info["Mounts"], key=lambda m: m["Destination"]) if m["RW"]] == ["/data", "/state"]
    # The time zone is that of the machine.
    assert "/etc/localtime" in [m["Destination"] for m in info["Mounts"]]


async def test_restart_forgets_jobs_but_not_the_client(agent, stand, dark):
    job_id, _, _ = await agent.search(dark)
    async with agent.client() as client:
        assert not (await client.call_tool("job_status", {"job_id": job_id})).is_error
        await stand.restart("media-agent")
        lost = await client.call_tool("job_status", {"job_id": job_id})
        assert lost.is_error and "The job is not found" in lost.content[0].text
        assert not (await client.call_tool("series_overview", {"series_id": dark})).is_error


async def test_a_cookie_survives_a_restart(agent, stand, dark):
    site = "http://172.17.0.1:18000"
    await agent.call("set_site_cookie", site=site, cookie="session=stand-session-1")
    await stand.restart("media-agent")
    job_id, _, found = await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    closed = next(r["release_id"] for r in found if "closed" in r["title"])
    details = await agent.call("release_details", job_id=job_id, release_ids=[closed])
    assert "Released: 2017" in details["releases"][0]["description"]
    await agent.call("set_site_cookie", site=site, cookie="")


async def test_nothing_else_is_written(stand):
    listed = await stand.run("media-agent", "find", "/state", "/tmp", "-type", "f")
    known = {"/state/cookies.json", "/state/titles.json"}
    assert {name for name in listed.split() if not name.startswith("/state/orders/")} <= known


async def test_changed_key_of_sonarr_is_picked_up(agent, stand, dark):
    """Without SONARR_API_KEY the server asks Sonarr for its key, also after the key was changed."""
    await agent.call("series_overview", series_id=dark)
    old = stand.sonarr_key
    await stand.sonarr("POST", "/command", json={"name": "ResetApiKey"})
    await asyncio.sleep(3)
    await stand.restart("sonarr")
    stand.sonarr_key = (await stand._sonarr_key())["apiKey"]
    assert stand.sonarr_key != old
    assert (await agent.call("series_overview", series_id=dark))["title"] == "Dark"
    stand.old_key = old


async def test_every_command_is_in_the_log(agent, stand, dark):
    """The log is the only thing the owner can show when something went wrong."""
    await agent.call("series_overview", query="Dark")
    await agent.fail("series_overview", series_id=99999)
    await agent.raw("sonarr_settings", {"section": "nosuch"})
    lines = (await stand.log("media-agent")).splitlines()
    assert any('series_overview {"query": "Dark"} -> ok in ' in line and "INFO" in line for line in lines)
    assert any('series_overview {"series_id": 99999} -> error in ' in line and "WARNING" in line for line in lines)
    assert any('sonarr_settings {"section": "nosuch"} -> rejected: ' in line for line in lines)
    assert any("(series_overview) done in " in line for line in lines)


async def test_logs_of_every_service(agent, stand, dark):
    await agent.call("series_overview", query="Dark")
    await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    for source in ("media-agent", "sonarr", "jackett", "qbittorrent"):
        answer = await agent.call("logs", source=source, lines=5)
        assert answer["source"] == source and 0 < len(answer["lines"]) <= 5, answer
        assert answer["lines"] == sorted(answer["lines"], key=lambda text: text[:19]) and answer["found"] > 0
    own = await agent.call("logs", source="media-agent", contains='SERIES_OVERVIEW {"query"', lines=200)
    assert all("series_overview" in text for text in own["lines"]) and own["found"] < own["scanned"]
    # The second tracker of the stand is broken on purpose, and its log says so.
    problems = await agent.call("logs", source="jackett", problems_only=True)
    assert problems["lines"] and not any(" INFO " in text for text in problems["lines"])
    nothing = await agent.call("logs", source="sonarr", contains="no such text anywhere")
    assert nothing["found"] == 0 and nothing["lines"] == []


async def test_no_secrets_anywhere(agent, impatient, stand, dark):
    """Runs last: looks through every answer and the whole log, written at the DEBUG level."""
    await agent.search(dark, source="jackett")
    secrets = [stand.sonarr_key, stand.jackett_key, "adminadmin", TOKEN, "stand-passkey-1", "stand-session-1"]
    secrets.append(getattr(stand, "old_key", stand.sonarr_key))
    texts = {"answers": "\n".join(agent.answers + impatient.answers), "log": await stand.log("media-agent")}
    assert len(agent.answers) > 1 and "DEBUG" in texts["log"]
    for name, text in texts.items():
        assert [s for s in secrets if s in text] == [], name
    assert "Traceback" not in texts["log"]
