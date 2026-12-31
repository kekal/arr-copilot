"""The order of Plex and the titles on the screen."""

import base64
import json
from pathlib import Path

from stand import topic, until

SHOW = "http://172.17.0.1:18000/show/dark"


async def complete(stand, torrent: str) -> None:
    async def done():
        return (await stand.torrents()).get(torrent, {}).get("progress") == 1

    await until(done, 30)


async def test_the_order_of_plex(agent, stand, dark):
    await stand.tracker()
    found = await agent.finish_or(await agent.call("plex_order", url=f"{SHOW}/season/1", series_id=dark))
    first = next(s for s in found["seasons"] if s["season"] == 1)["episodes"]
    assert first[:2] == [
        {"episode": 1, "title": "Lies", "sonarr": "S1E2"},
        {"episode": 2, "title": "Secrets", "sonarr": "S1E1"},
    ]
    # Nothing is made up for an episode that Sonarr does not know.
    assert first[2] == {"episode": 3, "title": "Never Seen by TheTVDB"}
    assert found["all_seasons"] == [0, 1, 3] and "Season 3" in found["problems"][0]
    # One season could not be read, so nobody can say what is left without a pair.
    assert "without_a_pair" not in found["sonarr"] and "seasons that were read" in found["hint"]
    # A page is read once.
    await agent.finish_or(await agent.call("plex_order", url=SHOW, seasons=[1]))
    asked = [r for r in await stand.tracker_requests() if "/show/dark" in r]
    assert len(asked) == len(set(asked)) == 4
    assert (await agent.fail("plex_order", url=SHOW, seasons=[9]))["seasons"] == [0, 1, 3]
    for address in ("http://evil.example/show/dark", "http://172.17.0.1:18000/topic/101", "dark"):
        assert "not an address of a show" in (await agent.fail("plex_order", url=address))["error"]


async def test_frames_of_a_download(agent, stand, dark):
    job_id, _, found = await agent.search(dark, source="jackett", queries=["Joined"])
    grabbed = await agent.call("grab_release", job_id=job_id, release_id=topic(found, "Joined")["release_id"])
    await complete(stand, grabbed["hash"])
    answer = await agent.raw("episode_titles", {"hash": grabbed["hash"], "start": 0, "end": 9, "step": 1})
    text, picture = answer.content
    facts = json.loads(text.text)
    assert facts["paths"] == {"#1": "/data/downloads/Joined/Joined - 10.mkv"}
    assert facts["pictures"][0]["lines"] == ["#1: 0:00 0:01 0:02 0:03 0:04 0:05", "#1: 0:06 0:07 0:08 0:09"]
    assert picture.type == "image" and picture.mime_type == "image/jpeg"
    assert base64.b64decode(picture.data).startswith(b"\xff\xd8") and "_images" not in text.text
    # Noise instead of a video is said aloud, a file outside of the folders is not touched.
    noise = await agent.raw("episode_titles", {"paths": ["/data/downloads/Orphan/Orphan - 08.mkv"], "end": 4})
    assert "#1: " in json.loads(noise.content[0].text)["problems"][0]
    for path, reason in (("/etc/passwd.mkv", "no access"), ("/data/../etc/x.mkv", "no access"), ("/data/none.mkv", "does not see")):
        assert reason in (await agent.fail("episode_titles", paths=[path]))["error"]
    await agent.fail("episode_titles", series_id=dark)


async def test_an_episode_that_sonarr_cannot_import(agent, stand, dark):
    """From the downloads into the folder of the series, under a number that TheTVDB does not have, and back."""
    home, video = Path("/data/tv/Dark"), "/data/downloads/Orphan/Orphan - 08.mkv"
    job_id, _, found = await agent.search(dark, source="jackett", queries=["Orphan"])
    torrent = (await agent.call("grab_release", job_id=job_id, release_id=topic(found, "Orphan")["release_id"]))["hash"]
    await complete(stand, torrent)
    before = {p: p.stat().st_size for p in home.rglob("*") if p.is_file()} if home.exists() else {}
    home.mkdir(parents=True, exist_ok=True)
    for folder in [home, *(p for p in home.rglob("*") if p.is_dir())]:
        folder.chmod(0o777)
    asked = {"series_id": dark, "items": [{"path": video, "season": 7, "episode": 8, "hash": torrent}]}
    shown = await agent.call("place_files", **asked)
    assert shown["status"] == "preview" and [m["how"] for m in shown["plan"]] == ["copy", "copy"]
    new = Path(shown["plan"][0]["to"])
    assert "S7E8" in new.name.replace("S07E08", "S7E8") and new.is_relative_to(home) and not new.exists()
    assert "nothing was done" in (await agent.fail("place_files", **asked, apply=True, revision="0" * 16))["error"]
    done = await agent.finish_or(await agent.call("place_files", **asked, apply=True, revision=shown["revision"]))
    assert done["status"] == "done" and new.read_bytes() == Path(video).read_bytes() and new.with_suffix(".mka").exists()
    back = await agent.finish_or(await agent.call("place_files", series_id=dark, undo=done["work_id"]))
    assert back["status"] == "restored" and Path(video).exists()
    assert {p: p.stat().st_size for p in home.rglob("*") if p.is_file()} == before
