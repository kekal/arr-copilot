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
    # The table also has the file on the disk and the number in the release, when the tests before have imported something.
    assert [{k: v for k, v in e.items() if k not in ("file", "file_minutes", "release")} for e in first[:2]] == [
        {"episode": 1, "title": "Lies", "minutes": 65, "sonarr": "S1E2"},
        {"episode": 2, "title": "Secrets", "minutes": 125, "sonarr": "S1E1"},
    ]
    # Nothing is made up for an episode that Sonarr does not know.
    assert first[2] == {"episode": 3, "title": "Never Seen by TheTVDB", "minutes": 185}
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


async def test_from_the_downloads_to_the_order_of_plex(agent, stand, dark):
    """An episode TheTVDB does not have: copied, its sound joined or left, numbered as in Plex, and the way back."""
    home, video = Path("/data/tv/Dark"), "/data/downloads/Orphan/Orphan - 08.mkv"
    job_id, _, found = await agent.search(dark, source="jackett", queries=["Orphan"])
    torrent = (await agent.call("grab_release", job_id=job_id, release_id=topic(found, "Orphan")["release_id"]))["hash"]
    await complete(stand, torrent)
    await stand.waiting(torrent)

    def disk():
        return {p: p.stat().st_size for p in home.rglob("*") if p.is_file()} if home.exists() else {}

    before = disk()
    home.mkdir(parents=True, exist_ok=True)
    for folder in [home, *(p for p in home.rglob("*") if p.is_dir())]:
        folder.chmod(0o777)
    asked = {"series_id": dark, "items": [{"path": video, "season": 7, "episode": 8, "hash": torrent}]}
    # The import comes first. Sonarr can import nothing of this release.
    assert "still waits for an import" in (await agent.fail("copy_episodes", **asked))["error"]
    asked["nothing_to_import"] = True
    shown = await agent.call("copy_episodes", **asked)
    assert shown["status"] == "preview" and shown["numbers"] == "of the release" and len(shown["plan"]) == 2
    new = next(Path(m["to"]) for m in shown["plan"] if m["to"].endswith(".mkv"))
    assert "S7E8" in new.name.replace("S07E08", "S7E8") and new.is_relative_to(home) and not new.exists()
    assert "nothing was done" in (await agent.fail("copy_episodes", **asked, apply=True, revision="0" * 16))["error"]
    done = await agent.finish_or(await agent.call("copy_episodes", **asked, apply=True, revision=shown["revision"]))
    assert done["status"] == "done" and new.read_bytes() == Path(video).read_bytes() and new.with_suffix(".mka").exists()
    assert (await agent.call("copy_episodes", **asked))["status"] == "no_changes"
    # A file in the way is replaced after one agreement to the whole table. The name from downloads is enough.
    new.write_bytes(b"worse")
    named = (await agent.call("downloads", hash=torrent))["files"]
    asked["items"][0]["path"] = next(f["name"] for f in named if f["name"].endswith("08.mkv"))
    assert "allow_replace=true" in (await agent.fail("copy_episodes", **asked))["next_step"]
    shown = await agent.call("copy_episodes", **asked, allow_replace=True)
    [row] = shown["replacements"]
    assert row["Deleted"] == f"{new.relative_to(home)}, 5 B" and new.read_bytes() == b"worse"
    await agent.finish_or(await agent.call("copy_episodes", **asked, allow_replace=True, apply=True, revision=shown["revision"]))
    assert new.read_bytes() == Path(video).read_bytes() and new.with_suffix(".mka").exists()
    asked["items"][0]["path"] = video

    # Sound that is not joined stops the last step until the person agrees.
    order = {"series_id": dark, "items": [{"path": str(new), "season": 7, "episode": 9}]}
    refused = await agent.fail("rearrange_episodes", **order)
    if "waits for an import" in refused["error"]:
        # Left by the tests before this one.
        waiting = {r["downloadId"] for r in await stand.queue() if r.get("seriesId") == dark}
        await agent.call("remove_from_queue", download_ids=sorted(waiting))
        refused = await agent.fail("rearrange_episodes", **order)
    assert "sound in separate files" in refused["error"] and new.name in refused["videos_with_separate_sound"]
    shown = await agent.call("rearrange_episodes", **order, leave_sound=True)
    done = await agent.finish_or(
        await agent.call("rearrange_episodes", **order, leave_sound=True, apply=True, revision=shown["revision"])
    )
    assert done["status"] == "done" and not new.exists()

    # The door is closed, also after a restart of the server.
    await stand.restart("media-agent")
    overview = await agent.call("series_overview", series_id=dark)
    assert overview["episodes_by_plex"] is True and "plex_order" in overview["missing"] and "Missing" not in overview["card"]
    library = await agent.call("series_overview")
    row = next(s["card"] for s in library["library"] if s["series_id"] == dark)
    assert "Dark" in library["episodes_by_plex"] and "Missing" not in row
    wanted = await agent.call("wanted")
    assert [s["series_id"] for s in wanted["by_plex"]] == [dark] and dark not in {s["series_id"] for s in wanted["wanted"]}
    assert "order of Plex" in (await agent.fail("join_audio", series_id=dark))["error"]
    refused = await agent.fail("import_files", download_id=torrent, series_id=dark, items=[{"path": video, "episode_ids": [1]}])
    assert "order of Plex" in refused["error"] and "undo=true" in refused["next_step"]
    job_id, _, found = await agent.search(dark, source="jackett", queries=["Orphan"])
    refused = await agent.fail("grab_release", job_id=job_id, release_id=topic(found, "Orphan")["release_id"])
    assert "Nothing was downloaded" in refused["error"] and "with_category=false" in refused["next_step"]
    table = await agent.finish_or(await agent.call("plex_order", url=SHOW, seasons=[1], series_id=dark))
    assert table["sonarr"]["episodes_by_plex"] is True

    back = await agent.finish_or(await agent.call("rearrange_episodes", series_id=dark, undo=True))
    assert back["status"] == "restored" and back["episodes_by_plex"] is False and new.exists() and Path(video).exists()
    assert (await agent.call("mark_plex_order", series_id=dark, by_plex=True))["episodes_by_plex"]
    assert not (await agent.call("mark_plex_order", series_id=dark, by_plex=False))["episodes_by_plex"]
    for path in (new, new.with_suffix(".mka")):
        path.unlink()
    assert disk() == before
