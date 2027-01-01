"""Downloads and imports that must not go wrong quietly."""

from pathlib import Path

import pytest

from stand import RUSSIAN_DARK, episode_ids, grab, topic


async def test_expired_result_is_searched_again(agent, stand, dark):
    """A restart clears the memory of Sonarr just like the 30 minutes do."""
    job_id, _, found = await agent.search(dark, season=3)
    overview = await agent.call("series_overview", series_id=dark, season=3)
    first, second = (e["episode_id"] for e in overview["episodes"][:2])
    keep, stale = (topic(found, name)["release_id"] for name in ("KEEP", "STALE"))
    await stand.restart("sonarr")
    before = set(await stand.torrents())

    answer = await agent.call("grab_release", job_id=job_id, release_id=keep, episode_ids=[second])
    done = await agent.finish(answer)
    assert done["result"]["status"] == "sent"
    assert len(set(await stand.torrents()) - before) == 1

    # This search belongs to the memory of the server; Sonarr forgets everything once more.
    await stand.restart("sonarr")
    before = set(await stand.torrents())
    await stand.tracker(titles={"105": "Dark S03E01 2160p WEB-DL x265-STALE"})
    answer = await agent.call("grab_release", job_id=job_id, release_id=stale, episode_ids=[first])
    failed = await agent.finish(answer, failed=True)
    assert "has changed" in failed["error"] and "2160p" in failed["changes"][0]

    await stand.restart("sonarr")
    await stand.tracker(gone=[105])
    answer = await agent.call("grab_release", job_id=job_id, release_id=stale, episode_ids=[first])
    assert "has disappeared" in (await agent.finish(answer, failed=True))["error"]
    assert set(await stand.torrents()) == before


async def test_wrong_parameters_download_nothing(agent, stand, dark, bebop):
    job_id, _, found = await agent.search(dark)
    release_id = topic(found, "Secrets of Winden")["release_id"]
    foreign = (await agent.call("series_overview", series_id=bebop, season=1))["episodes"][0]["episode_id"]
    before = set(await stand.torrents())
    base = {"job_id": job_id, "release_id": release_id}
    assert "episode_ids" in (await agent.fail("grab_release", **base))["error"]
    assert "do not belong" in (await agent.fail("grab_release", **base, episode_ids=[foreign]))["error"]
    own = (await agent.call("series_overview", series_id=dark, season=2))["episodes"][0]["episode_id"]
    assert "WEBDL-1080p" in (await agent.fail("grab_release", **base, episode_ids=[own], quality="4K"))["options"]
    await agent.fail("grab_release", **base, episode_ids=[own], languages=["Russisch"])

    job_id, _, found = await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    for name, reason in (("version two", "version 2"), ("broken", "code 404")):
        failed = await agent.fail("grab_release", job_id=job_id, release_id=topic(found, name)["release_id"])
        assert reason in failed["error"]
    assert set(await stand.torrents()) == before


async def test_magnet(agent, stand, dark):
    job_id, _, found = await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    grabbed = await agent.call("grab_release", job_id=job_id, release_id=topic(found, "magnet")["release_id"])
    assert grabbed["status"] == "added"
    assert (await stand.torrents())[grabbed["hash"]]["category"] == grabbed["category"]
    active = await agent.call("downloads")
    assert [d["hash"] for d in active["downloads"]] == [grabbed["hash"]]
    # The list of files of a magnet link is not known yet, and that is not an empty release.
    alone = await agent.call("downloads", hash=grabbed["hash"])
    assert alone["hash"] == grabbed["hash"] and alone["files"] is None
    await agent.fail("downloads", hash="a" * 40)
    # Nothing waits for an import, but that does not mean that everything is imported.
    await stand.refresh_queue()
    pending = await agent.call("pending_imports")
    assert pending["not_ready"] == 1 and "importing: 1" in pending["hint"]
    assert "does not move: " in next(d["columns"]["State"] for d in pending["table"] if d["download_id"] == grabbed["hash"].upper())


async def test_without_a_category_sonarr_does_not_see_the_release(agent, stand, dark):
    """Found by Sonarr, but wanted apart from the library: no episodes are needed and nothing gets into the queue."""
    job_id, _, found = await agent.search(dark)
    release = {"job_id": job_id, "release_id": topic(found, "Dark Matter")["release_id"]}
    grabbed = await agent.call("grab_release", **release, with_category=False)
    assert grabbed["status"] == "added" and grabbed["category"] == "media-agent" and grabbed["past_sonarr"]
    assert (await stand.torrents())[grabbed["hash"]]["category"] == "media-agent"
    # It is found again without the hash, and so are those of Sonarr.
    listed = {d["hash"]: d for d in (await agent.call("downloads", active_only=False))["downloads"]}
    assert listed[grabbed["hash"]]["past_sonarr"] and any("past_sonarr" not in d for d in listed.values())
    assert (await agent.call("downloads", hash=grabbed["hash"]))["files"]
    await stand.refresh_queue()
    assert grabbed["hash"].upper() not in str(await agent.call("pending_imports"))
    # A repeat changes nothing and says how things are.
    again = await agent.call("grab_release", **release, with_category=False)
    assert again["status"] == "already_exists" and "category" not in again["hint"] and again["past_sonarr"]


async def test_category_from_the_settings_of_the_server(impatient, stand, dark):
    job_id, _, found = await impatient.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    release_id = topic(found, "soundtrack")["release_id"]
    grabbed = await impatient.finish_or(await impatient.call("grab_release", job_id=job_id, release_id=release_id))
    assert (await stand.torrents())[grabbed["hash"]]["category"] == "other-category"


async def test_unrecognised_title_and_replacement(agent, stand, dark):
    """The second season under another name; then a file of another size meets an existing one."""
    download_id, episodes = await grab(stand, agent, dark, "Secrets of Winden", 2, range(1, 9))
    # Sonarr cannot read the title, but the series and the season were named at the grab.
    one = await agent.call("pending_imports", download_id=download_id)
    assert (one["series"]["series_id"], one["series"]["season"]) == (dark, 2) and len(one["episodes"]) == 8
    paths = sorted(f["path"] for f in one["to_import"])
    assert len(paths) == 8 and not one.get("size_matches")
    assert [(t["kind"], t["example"]) for t in one["separate_tracks"]] == [
        ("audio", "rus.ac3"),
        ("subtitles", "rus.srt"),
    ]
    alone = await agent.call("downloads", hash=download_id)
    assert len(alone["files"]) == 8 and alone["separate_tracks"] == one["separate_tracks"]
    first = (await agent.call("series_overview", series_id=dark, season=1))["episodes"][0]["episode_id"]
    base = {"download_id": download_id, "series_id": dark}

    async def size():
        files = await stand.sonarr("GET", "/episodefile", params={"seriesId": dark})
        episode = await stand.sonarr("GET", f"/episode/{first}")
        return next(f["size"] for f in files if f["id"] == episode["episodeFileId"])

    old = await size()
    replacement = [{"path": paths[0], "episode_ids": [first]}]
    # A file nobody has decided about stops the import.
    open_question = await agent.fail("import_files", **base, items=[{"path": paths[1], "episode_ids": [episodes[1]]}])
    assert open_question["undecided"] == [paths[0], *paths[2:]]
    everything = base

    def rest_of(items):
        """The files that are not imported by this command are named too."""
        return everything | {"skip_paths": [p for p in paths if p not in {i["path"] for i in items}]}

    both = await agent.fail("import_files", **base, items=replacement, skip_paths=paths)
    assert both["paths"] == [paths[0]] and "skip_paths" in both["error"]
    refused = await agent.fail("import_files", **rest_of(replacement), items=replacement)
    assert refused["conflicts"][0]["library"][0]["size_bytes"] == old and await size() == old
    # One bad file stops the whole command: nothing is imported by halves.
    halves = [*replacement, {"path": paths[1], "episode_ids": [episodes[1]]}]
    await agent.fail("import_files", **rest_of(halves), items=halves)
    assert (await agent.call("series_overview", series_id=dark, season=2)).get("files") in (None, [])

    replaced = await agent.finish_or(
        await agent.call("import_files", **rest_of(replacement), items=replacement, allow_replace=True, remove_from_queue=False)
    )
    assert len(replaced["imported"]) == 1 and await size() != old
    assert [(f["size_bytes"], f["episodes"]) for f in replaced["replaced_files"]] == [(old, ["S01E01"])]

    for items, reason in (
        ([{"path": "/etc/passwd", "episode_ids": [first]}], "no such files"),
        (
            [{"path": paths[1], "episode_ids": [episodes[1]]}, {"path": paths[2], "episode_ids": [episodes[1]]}],
            "twice",
        ),
        ([{"path": paths[1], "episode_ids": [999999]}], "do not belong"),
    ):
        assert reason in (await agent.fail("import_files", **rest_of(items), items=items))["error"]

    rest = [{"path": p, "episode_ids": [e]} for p, e in zip(paths, episodes, strict=True)]
    # The first file is already in the library, as an episode of another season.
    stopped = await agent.fail("import_files", **rest_of(rest[:5]), items=rest[:5], remove_from_queue=False)
    assert [d["path"] for d in stopped["doubts"]] == [paths[0]] and "S01E01" in stopped["doubts"][0]["doubt"]
    assert (await agent.call("series_overview", series_id=dark, season=2)).get("files") in (None, [])
    result = await agent.finish_or(
        await agent.call("import_files", **rest_of(rest[:5]), items=rest[:5], remove_from_queue=False, doubts_settled=True)
    )
    assert len(result["imported"]) == 5 and "queue" not in result
    same = await agent.call("import_files", **rest_of(rest[:1]), items=rest[:1], remove_from_queue=False)
    assert same["already_in_library"] == [paths[0]] and not same.get("imported")
    # The same file over itself is hardly what anybody wants.
    stopped = await agent.fail("import_files", **rest_of(rest[1:2]), items=rest[1:2], allow_replace=True)
    assert "this very file" in stopped["doubts"][0]["doubt"]
    result = await agent.finish_or(await agent.call("import_files", **rest_of(rest[5:]), items=rest[5:]))
    assert len(result["imported"]) == 3
    await stand.refresh_queue()
    assert download_id not in {r.get("downloadId") for r in await stand.queue()}


async def test_partial_import_is_reported(agent, stand, bebop):
    """Without renaming Sonarr gives all files of a pack one name, keeps the first and still reports success."""
    download_id, _ = await grab(stand, agent, bebop, "FINALE", 1, [14])
    episodes = await episode_ids(agent, bebop, 1, range(14, 17))
    one = await agent.call("pending_imports", download_id=download_id, series_id=bebop, season=1)
    paths = sorted(f["path"] for f in one["to_import"])
    items = [{"path": p, "episode_ids": [e]} for p, e in zip(paths, episodes, strict=True)]
    await stand.rename_episodes(False)
    try:
        partial = await agent.finish_or(
            await agent.call("import_files", download_id=download_id, series_id=bebop, items=items)
        )
    finally:
        await stand.rename_episodes(True)
    assert len(partial["imported"]) == 1 and partial["not_imported"] == paths[1:]
    assert "renaming" in partial["hint"]
    # Sonarr considers the download finished and has dropped the record by itself.
    await stand.refresh_queue()
    assert download_id not in {r.get("downloadId") for r in await stand.queue()}

    # Old events of the same download do not pass for new ones.
    await stand.rename_episodes(False)
    try:
        repeat = {
            "skip_paths": paths[:1],
            "download_id": download_id,
            "series_id": bebop,
            "allow_replace": True,
            "remove_from_queue": False,
        }
        again = await agent.finish_or(await agent.call("import_files", **repeat, items=items[1:]))
    finally:
        await stand.rename_episodes(True)
    assert again["not_imported"] == paths[1:] and "imported" not in again
    retry = await agent.finish_or(await agent.call("import_files", **repeat, items=items[1:]))
    assert [i["path"] for i in retry["imported"]] == paths[1:]


async def test_long_queue_is_read_whole(agent, stand, bebop):
    """Sonarr gives ten records by default and writes one per episode."""
    download_id, _ = await grab(stand, agent, bebop, "whole", 1, range(1, 27))
    assert len([r for r in await stand.queue() if r["downloadId"] == download_id]) == 26
    waiting = next(d for d in (await agent.call("pending_imports"))["table"] if d["download_id"] == download_id)
    assert waiting["columns"]["In release"] == "S1: 1-26"
    one = await agent.call("pending_imports", download_id=download_id)
    assert len(one["to_import"]) == 26 and one["history"][0]["episodes"] == [
        {"season": 1, "episodes": list(range(1, 27))}
    ]


async def test_pack_leaves_the_queue_in_one_call(agent, stand, dark):
    """Sonarr takes the folder name for the whole season, so there are eight records for three files."""
    download_id, _ = await grab(stand, agent, dark, "PACK", 2, range(1, 4))
    assert len([r for r in await stand.queue() if r["downloadId"] == download_id]) == 8
    waiting = next(d for d in (await agent.call("pending_imports"))["table"] if d["download_id"] == download_id)
    # Not the eight episodes Sonarr supposes, but the three files there are.
    assert waiting["columns"]["In release"] == "S2: 1-3"
    removed = await agent.call("remove_from_queue", download_ids=[download_id.lower()])
    assert removed["queue"] == {download_id: "the record was removed"}
    assert download_id not in {r.get("downloadId") for r in await stand.queue()}
    torrent = (await stand.torrents())[download_id.lower()]
    assert torrent["progress"] == 1 and torrent["state"] in ("stalledUP", "uploading")
    again = await agent.call("remove_from_queue", download_ids=[download_id])
    assert again["queue"] == {download_id: "no record in the queue"}
    await stand.restart("sonarr")
    await stand.refresh_queue()
    assert download_id not in {r.get("downloadId") for r in await stand.queue()}


@pytest.mark.parametrize("enabled", [False, True])
async def test_separate_tracks_follow_the_video(agent, stand, dark, enabled):
    """Sonarr alone leaves the sound in the inner folder, because it cannot read the name of the release."""
    settings = await stand.sonarr("GET", "/config/mediamanagement")
    wanted = {**settings, "importExtraFiles": enabled, "extraFileExtensions": "srt,ass,mka"}
    await stand.sonarr("PUT", "/config/mediamanagement", json=wanted)
    job_id, _, found = await agent.search(dark, source="jackett", queries=["Apart"])
    release_id = topic(found, "Apart")["release_id"]
    grabbed = await agent.call("grab_release", job_id=job_id, release_id=release_id)
    if not enabled:
        await stand.waiting(grabbed["hash"])
    one = await agent.call("pending_imports", download_id=grabbed["hash"], series_id=dark, season=1)
    assert one["separate_tracks"][0]["folder"].endswith("RUS Sound [Studio E]")
    result = await agent.finish_or(
        await agent.call(
            "import_files", download_id=grabbed["hash"], series_id=dark, allow_replace=True,
            # The second time the library already has these files.
            doubts_settled=enabled,
            items=[
                {"path": f["path"], "episode_ids": [e]}
                for f, e in zip(one["to_import"], await episode_ids(agent, dark, 1, (9, 10)), strict=True)
            ],
        )
    )  # fmt: skip
    assert len(result["imported"]) == 2
    assert "foreign" not in (result["separate_tracks"] or {})
    tracks = result["separate_tracks"]
    files = await stand.sonarr("GET", "/episodefile", params={"seriesId": dark})
    videos = [Path(f["path"]) for f in files if f["size"] in {i["size_bytes"] for i in one["to_import"]}]
    assert len(videos) == 2
    beside = sorted(p.suffix for v in videos for p in v.parent.iterdir() if p.stem == v.stem and p != v)
    if enabled:
        assert len(tracks["for_library"]) == 4 and tracks["left_in_download"] == 1
        assert beside == [".ass", ".ass", ".mka", ".mka"]
    else:
        assert "for_library" not in tracks and tracks["left_in_download"] == 5 and "is off" in tracks["hint"]
        assert beside == []
    # The release is still complete and goes on being seeded.
    assert (await stand.torrents())[grabbed["hash"]]["progress"] == 1
    assert len(list(Path(one["to_import"][0]["path"]).parent.rglob("*.mka"))) == 3
    await stand.sonarr("PUT", "/config/mediamanagement", json=settings)


async def test_sound_is_joined_with_the_video_after_the_import(agent, stand, dark):
    """sonarr/join-audio.sh, started by Sonarr itself, and the server that has to recognise the file it has changed."""
    settings = await stand.sonarr("GET", "/config/mediamanagement")
    extra = {"importExtraFiles": True, "extraFileExtensions": "mka"}
    await stand.sonarr("PUT", "/config/mediamanagement", json={**settings, **extra})
    # An episode that takes the place of another file is an upgrade for Sonarr.
    events = {"onDownload": True, "onUpgrade": True}
    await stand._add("notification", "CustomScript", "Join", {"path": "/scripts/join-audio.sh"}, **events)
    try:
        job_id, _, found = await agent.search(dark, source="jackett", queries=["Joined"])
        release_id = topic(found, "Joined")["release_id"]
        download = (await agent.call("grab_release", job_id=job_id, release_id=release_id))["hash"]
        await stand.waiting(download)
        about = {"download_id": download, "series_id": dark}
        one = await agent.call("pending_imports", **about, season=1)
        [tenth] = await episode_ids(agent, dark, 1, [10])
        items = [{"path": one["to_import"][0]["path"], "episode_ids": [tenth]}]
        result = await agent.finish_or(
            await agent.call("import_files", **about, items=items, allow_replace=True, remove_from_queue=False)
        )
        assert len(result["imported"]) == 1

        async def file():
            episode = await stand.sonarr("GET", f"/episode/{tenth}")
            return await stand.sonarr("GET", f"/episodefile/{episode['episodeFileId']}")

        path = Path((await file())["path"])
        shown = "stream=codec_type:stream_tags=language:stream_disposition=default"
        streams = await stand.run("sonarr", "ffprobe", "-v", "error", "-show_entries", shown, "-of", "csv=p=0", str(path))
        # The new track is the first one and plays by default, the old one is still there.
        assert streams.split() == ["video,0", "audio,1,rus", "audio,0,jpn"]
        assert [p.name for p in path.parent.iterdir() if p.name.startswith(path.stem)] == [path.name]
        # The release is untouched, and the file in the library is recognised in spite of its new size.
        assert (await stand.torrents())[download]["progress"] == 1
        await stand.run_command("RescanSeries", seriesId=dark)
        source = Path(items[0]["path"]).stat().st_size
        assert (await file())["size"] == path.stat().st_size > source
        again = await agent.call("pending_imports", **about, season=1)
        assert [m["path"] for m in again["size_matches"]] == [items[0]["path"]]
        same = await agent.call("import_files", **about, items=items, remove_from_queue=False)
        assert same["already_in_library"] == [items[0]["path"]] and not same.get("imported")

        # The same on request, for a file that was imported before the script came. Nothing to join is not an error.
        for left in path.parent.parent.rglob("*.mka"):
            left.unlink()  # noise of another test
        nothing = await agent.finish_or(await agent.call("join_audio", series_id=dark, nothing_to_import=True))
        assert "joined" not in nothing and "No video" in nothing["hint"]
        path.write_bytes(Path(items[0]["path"]).read_bytes())
        path.with_suffix(".mka").write_bytes(Path(items[0]["path"]).with_suffix(".mka").read_bytes())
        await stand.run_command("RescanSeries", seriesId=dark)
        earlier = {c["id"] for c in await stand.sonarr("GET", "/command")}
        asked = await agent.finish_or(await agent.call("join_audio", series_id=dark, nothing_to_import=True))
        assert [j["episode"] for j in asked["joined"]] == ["S01E10"] and "problem" not in asked
        # Only this series is read again: a whole library takes minutes.
        ours = [c["body"] for c in await stand.sonarr("GET", "/command") if c["name"] == "RescanSeries" and c["id"] not in earlier]
        assert ours and all(body.get("seriesId") == dark for body in ours)
        assert "rus" in asked["joined"][0]["audio_languages"] and not path.with_suffix(".mka").exists()
        # What cannot be joined is reported and stays as it was.
        path.with_suffix(".mka").write_bytes(b"noise")
        broken = await agent.finish_or(await agent.call("join_audio", series_id=dark, nothing_to_import=True))
        assert "not joined" in broken["problem"] and path.with_suffix(".mka").read_bytes() == b"noise"
        path.with_suffix(".mka").unlink()
        assert not [t for t in await stand.sonarr("GET", "/tag") if t["label"].startswith("join-audio")]
    finally:
        for script in await stand.sonarr("GET", "/notification"):
            await stand.sonarr("DELETE", f"/notification/{script['id']}")
        await stand.sonarr("PUT", "/config/mediamanagement", json=settings)
    assert "no custom script" in (await agent.fail("join_audio", series_id=dark, nothing_to_import=True))["error"]


async def test_a_part_first_and_the_rest_later(agent, stand, dark):
    job_id, _, found = await agent.search(dark, source="jackett", queries=["Portion"])
    release = {"job_id": job_id, "release_id": topic(found, "Portion")["release_id"]}
    before = set(await stand.torrents())
    wrong = await agent.fail("grab_release", **release, only_files=["Portion - 09.mkv"])
    assert len(wrong["files"]) == 3 and set(await stand.torrents()) == before
    # The seventh episode has not been downloaded by anybody yet.
    folder = Path("/data/downloads/Portion")
    seventh = (folder / "Portion - 07.mkv").read_bytes()
    (folder / "Portion - 07.mkv").unlink()

    part = await agent.call("grab_release", **release, only_files=["Portion - 06.mkv"])
    names = [f"Portion/Portion - {n:02d}.mkv" for n in (6, 7, 8)]
    tracks = [f"Portion/Sound/Portion - {n:02d}.mka" for n in (6, 7, 8)]
    assert [f["name"] for f in part["files"]] == names[:1] and part["files_off"] == sorted([*names[1:], *tracks[1:]])
    download = part["hash"]
    six, seven, eight = await episode_ids(agent, dark, 1, (6, 7, 8))

    async def take(expected):
        """The tracked release is complete, and Sonarr sees only the files that are on."""
        one = await agent.call("pending_imports", download_id=download, series_id=dark, season=1)
        seen = {Path(f["path"]).name: f["path"] for f in one.get("to_import") or []}
        assert sorted(seen) == expected
        return seen

    await stand.waiting(download)
    seen = await take(["Portion - 06.mkv"])
    base = {"download_id": download, "series_id": dark, "allow_replace": True}
    item = {"path": seen["Portion - 06.mkv"], "episode_ids": [six]}
    assert len((await agent.finish_or(await agent.call("import_files", **base, items=[item])))["imported"]) == 1

    # Later the person wants the seventh one too.
    more = await agent.call("choose_files", hash=download, switch_on=["Portion - 07.mkv"])
    assert [f["name"] for f in more["files"]] == names[:2] and more["percent"] < 100 and "download_id" in more["hint"]
    assert download in {d["hash"] for d in (await agent.call("downloads"))["downloads"]}
    # An unfinished file is never imported.
    six_and_seven = [{"path": seen["Portion - 06.mkv"].replace("06", "07"), "episode_ids": [seven]}]
    early = await agent.fail("import_files", **base, items=six_and_seven)
    assert "nothing was imported" in early["error"] or "no such files" in early["error"]
    kept = await agent.call("remove_from_queue", download_ids=[download])
    assert "The record was kept" in kept["queue"][download.upper()] or "no record" in kept["queue"][download.upper()]
    # There is nobody to download from here: put the file in place and let qBittorrent find it.
    (folder / "Portion - 07.mkv").write_bytes(seventh)
    await stand.recheck(download)
    seen = await take(["Portion - 06.mkv", "Portion - 07.mkv"])
    items = [{"path": seen["Portion - 07.mkv"], "episode_ids": [seven]}]
    result = await agent.finish_or(await agent.call("import_files", **base, items=items))
    assert len(result["imported"]) == 1

    # And back: the file leaves the sight of Sonarr but not the disk.
    less = await agent.call("choose_files", hash=download, switch_off=[names[0]])
    assert names[0] in less["files_off"] and tracks[0] in less["files_off"]
    await take(["Portion - 07.mkv"])
    assert len(list(folder.rglob("Portion - 06.mkv"))) == 1
    assert "no video would be left" in (await agent.fail("choose_files", hash=download, switch_off=[names[1]]))["error"]
    await agent.fail("choose_files", hash=download)
    await agent.fail("choose_files", hash="a" * 40, switch_on=["x.mkv"])


async def test_a_part_needs_a_video(agent, stand, dark):
    job_id, _, found = await agent.search(dark, source="jackett", queries=["Portion"])
    release_id = topic(found, "Portion")["release_id"]
    failed = await agent.fail("grab_release", job_id=job_id, release_id=release_id, only_files=["Sound/Portion - 06.mka"])
    assert "names no video" in failed["error"] and len(failed["files"]) == 3


async def test_a_magnet_link_is_not_downloaded_in_part(agent, stand, dark):
    job_id, _, found = await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    magnet = topic(found, "magnet")["release_id"]
    failed = await agent.fail("grab_release", job_id=job_id, release_id=magnet, only_files=["m.mkv"])
    assert "nothing was downloaded" in failed["error"] and "choose_files" in failed["next_step"]


async def test_a_part_through_sonarr(agent, stand, dark):
    """Sonarr adds the torrent itself, the files are switched right after that."""
    job_id, _, found = await agent.search(dark, season=2)
    release_id = topic(found, "x264-SLICE")["release_id"]
    sixth = await episode_ids(agent, dark, 2, [6])
    part = await agent.call(
        "grab_release", job_id=job_id, release_id=release_id, episode_ids=sixth, only_files=["slice 06.mkv"]
    )
    assert part["status"] == "sent" and len(part["files"]) == 1 and len(part["files_off"]) == 2 and "problem" not in part
    # Asked for another part, the server leaves the one chosen before.
    seventh = await episode_ids(agent, dark, 2, [7])
    again = await agent.call(
        "grab_release", job_id=job_id, release_id=release_id, episode_ids=seventh, only_files=["slice 07.mkv"]
    )
    now = await agent.call("downloads", hash=part["hash"])
    assert again["status"] == "already_exists" and [f["name"].split("/")[-1] for f in now["files"]] == ["slice 06.mkv"]


async def test_unknown_download(agent, stand, dark):
    answer = await agent.call("pending_imports", download_id="A" * 40)
    assert "does not track" in answer["problem"]
    await agent.fail("import_files", download_id="A" * 40, series_id=dark, items=[{"path": "/x", "episode_ids": [1]}])
