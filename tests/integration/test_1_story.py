"""The scenarios of section 3 from the first request to the clean queue, in the order of real life."""

from stand import CATEGORY, RUSSIAN_DARK, TRANSLATION, episode_ids, topic

TOPIC = "Baran bo Odar"


async def test_a_series_outside_the_library_is_offered(agent, stand):
    found = await agent.call("series_overview", query=RUSSIAN_DARK)
    # Sonarr alone does not know every translated title, the guide knows which series it is.
    assert found["found_in_library"] is False and found["options"][0]["tvdb_id"] == 334824
    found = await agent.call("series_overview", query="Dark")
    option = next(o for o in found["options"] if o["tvdb_id"] == 334824)
    assert (option["title"], option["year"], option["seasons"], option["in_library"]) == ("Dark", 2017, 3, False)
    assert option["original_language"] == "German" and option["about"] and len(option["about"]) <= 200
    # Everything for one question to the owner instead of two.
    assert {"name": "HD-1080p", "series_with_it": 0} in found["quality_profiles"]
    assert len(found["options"]) <= 5


async def test_b_add_series_asks_when_there_is_a_choice(agent, stand):
    answer = await agent.call("add_series", tvdb_id=334824)
    assert answer["status"] == "not_added" and {"name": "HD-1080p", "series_with_it": 0} in answer["quality_profiles"]
    assert await stand.sonarr("GET", "/series") == []


async def test_c_add_series(agent, stand, dark):
    series = await stand.sonarr("GET", f"/series/{dark}")
    assert series["monitored"] and series["rootFolderPath"].rstrip("/") == "/data/tv"
    overview = await agent.call("series_overview", series_id=dark)
    profile = {"id": series["qualityProfileId"], "name": "HD-1080p", "series_with_it": 1}
    assert overview["quality_profile"] == profile
    commands = {c["name"] for c in await stand.sonarr("GET", "/command")}
    assert not commands & {"SeriesSearch", "MissingEpisodeSearch", "SeasonSearch"}
    again = await agent.call("add_series", tvdb_id=334824)
    assert (again["status"], again["series_id"], again["title"]) == ("already_exists", dark, "Dark")


async def test_d_first_episodes(agent, stand, dark):
    """Search, details, choice, download through Sonarr, import."""
    job_id, done, releases = await agent.search(dark, queries=[RUSSIAN_DARK, "Dark"])
    release = topic(releases, TOPIC)
    assert release["rejections"] == ["Unknown Series"] and "previous_release_seasons" not in release
    assert "page" not in release and "link" not in release

    details = (await agent.call("release_details", job_id=job_id, release_ids=[release["release_id"]]))["releases"][0]
    assert [f["name"] for f in details["files"]] == [f"{n:02d} chapter.mkv" for n in range(1, 5)]
    assert f"{TRANSLATION}: several voices, Studio A" in details["description"]
    assert "Released: 2017" in details["description"]

    episodes = await episode_ids(agent, dark, 1, range(1, 5))
    grabbed = await agent.call("grab_release", job_id=job_id, release_id=release["release_id"], episode_ids=episodes)
    assert grabbed["status"] == "sent"

    torrents = await stand.torrents(category=CATEGORY)
    assert len(torrents) == 1
    download_id = next(iter(torrents)).upper()
    await stand.waiting(download_id)

    pending = await agent.call("pending_imports")
    assert [d["download_id"] for d in pending["table"]] == [download_id]
    row = pending["table"][0]["columns"]
    names = ["Series", "Russian title", "Release", "In release", "In library", "New", "Overwrites", "Imported"]
    assert list(row) == names and row["Series"] == "Dark" and row["Russian title"] == RUSSIAN_DARK
    assert row["Release"].startswith("[Chaos](http") and row["In release"] == row["New"] == "S1: 1-4"
    assert (row["In library"], row["Overwrites"], row["Imported"]) == ("nothing", "nothing", "no")
    one = await agent.call("pending_imports", download_id=download_id)
    assert len(one["to_import"]) == 4 and one["series"]["card"]["Series"] == "Dark (2017)"

    items = [
        {"path": f["path"], "episode_ids": [e]}
        for f, e in zip(sorted(one["to_import"], key=lambda f: f["path"]), episodes, strict=True)
    ]
    result = await agent.finish_or(
        await agent.call("import_files", download_id=download_id, series_id=dark, items=items)
    )
    assert len(result["imported"]) == 4 and "not_imported" not in result
    assert (await agent.call("pending_imports"))["total"] == 0
    assert await stand.queue() == []
    assert download_id.lower() in await stand.torrents()


async def test_e_next_episode_of_the_same_topic(agent, stand, dark):
    """The topic got a fifth episode: it is marked, sizes match, only the new file is imported."""
    await stand.tracker(grown=[101])
    overview = await agent.call("series_overview", series_id=dark, season=1)
    past = overview["history"][0]
    assert past["tracker"] == "Chaos" and past["page"].endswith("/topic/101")
    assert past["events"] == ["grabbed", "imported"] and past["chosen_by_human"] is True
    assert past["episodes"] == [{"season": 1, "episodes": [1, 2, 3, 4]}]
    assert len(overview["files"]) == 4

    job_id, _, releases = await agent.search(dark)
    marked = [r for r in releases if r.get("previous_release_seasons")]
    assert [r["title"] for r in marked] == [topic(releases, TOPIC)["title"]]
    assert marked[0]["previous_release_seasons"] == [1]
    details = await agent.call("release_details", job_id=job_id, release_ids=[marked[0]["release_id"]])
    assert len(details["releases"][0]["files"]) == 5

    before = set(await stand.torrents())
    episodes = await episode_ids(agent, dark, 1, range(1, 6))
    await agent.call("grab_release", job_id=job_id, release_id=marked[0]["release_id"], episode_ids=episodes)
    download_id = (set(await stand.torrents()) - before).pop().upper()
    await stand.waiting(download_id)

    one = await agent.call("pending_imports", download_id=download_id)
    # A file the library has as another episode is asked about, not imported.
    known = one["size_matches"][0]["path"]
    skipped = [f["path"] for f in one["to_import"] if f["path"] != known]
    twice = await agent.fail(
        "import_files", download_id=download_id, series_id=dark, items=[{"path": known, "episode_ids": [episodes[4]]}],
        skip_paths=skipped,
    )  # fmt: skip
    assert twice["doubts"][0]["path"] == known and "of this very size" in twice["doubts"][0]["doubt"]
    assert len(one["to_import"]) == 5 and len(one["size_matches"]) == 4
    assert one["hint"] == "Files that match by size: 4 of 5. New files: 1"
    matched = {m["path"]: m["episodes"] for m in one["size_matches"]}
    assert sorted(matched.values()) == [[1], [2], [3], [4]]
    new = [f["path"] for f in one["to_import"] if f["path"] not in matched]

    result = await agent.finish_or(
        await agent.call(
            "import_files", download_id=download_id, series_id=dark,
            items=[{"path": new[0], "episode_ids": [episodes[4]]}],
        )
    )  # fmt: skip
    assert result["imported"] == [{"path": new[0], "episodes": ["S01E05"]}]
    assert len(result["already_in_library"]) == 4 and "skipped" not in result
    # The row after the import already has the new episode.
    assert result["series"]["card"]["Have"].startswith("S1E5, ")
    # Sonarr expected five episodes, so the record would stay without our request.
    assert result["queue"] == "the record was removed"
    await stand.refresh_queue()
    assert await stand.queue() == []
    assert download_id.lower() in await stand.torrents()
    files = await stand.sonarr("GET", "/episodefile", params={"seriesId": dark})
    assert len(files) == 5


async def test_f_imported_downloads_stay_away_after_a_restart(agent, stand, dark):
    await stand.restart("sonarr")
    await stand.refresh_queue()
    await stand.refresh_queue()
    assert await stand.queue() == []
    assert (await agent.call("pending_imports"))["total"] == 0


async def test_g_downloads(agent, stand):
    assert (await agent.call("downloads"))["total"] == 0
    everything = await agent.call("downloads", active_only=False)
    assert everything["category"] == CATEGORY and everything["total"] == 2
    assert {d["percent"] for d in everything["downloads"]} == {100}


async def test_h_anime_five_files_in_one_command(agent, stand, bebop):
    job_id, _, releases = await agent.search(bebop)
    release = topic(releases, "01-05 of 26")
    episodes = await episode_ids(agent, bebop, 1, range(1, 6))
    before = set(await stand.torrents())
    await agent.call("grab_release", job_id=job_id, release_id=release["release_id"], episode_ids=episodes,
                     quality="Bluray-1080p", languages=["Russian", "Japanese"])  # fmt: skip
    grabbed = await stand.sonarr("GET", "/history/series", params={"seriesId": bebop, "eventType": 1})
    assert {r["quality"]["quality"]["name"] for r in grabbed} == {"Bluray-1080p"}
    assert {tuple(sorted(x["name"] for x in r["languages"])) for r in grabbed} == {("Japanese", "Russian")}
    download_id = (set(await stand.torrents()) - before).pop().upper()
    await stand.waiting(download_id)
    one = await agent.call("pending_imports", download_id=download_id, series_id=bebop, season=1)
    paths = sorted(f["path"] for f in one["to_import"])
    result = await agent.finish_or(
        await agent.call(
            "import_files", download_id=download_id, series_id=bebop,
            items=[
                {"path": p, "episode_ids": [e], "quality": "Bluray-1080p", "languages": ["Russian"], "release_group": "V"}
                for p, e in zip(paths, episodes, strict=True)
            ],
        )
    )  # fmt: skip
    assert len(result["imported"]) == 5
    history = await stand.sonarr("GET", "/history/series", params={"seriesId": bebop, "eventType": 3})
    linked = {h["data"]["droppedPath"]: h["episodeId"] for h in history}
    assert linked == dict(zip(paths, episodes, strict=True))
    files = (await agent.call("series_overview", series_id=bebop, season=1))["files"]
    assert {(f["quality"], tuple(f["languages"]), f["group"]) for f in files} == {("Bluray-1080p", ("Russian",), "V")}


async def test_i_jackett_release(agent, stand, dark):
    """A release found by Jackett goes to qBittorrent with the category from Sonarr and is imported from there."""
    job_id, done, releases = await agent.search(dark, season=3, source="jackett", queries=[RUSSIAN_DARK])
    release = topic(releases, "the third one")
    before = set(await stand.torrents())
    grabbed = await agent.call("grab_release", job_id=job_id, release_id=release["release_id"])
    assert grabbed["status"] == "added" and grabbed["category"] == CATEGORY
    assert set(await stand.torrents(category=CATEGORY)) - before == {grabbed["hash"]}
    again = await agent.call("grab_release", job_id=job_id, release_id=release["release_id"])
    assert again["status"] == "already_exists" and again["category"] == CATEGORY

    await stand.waiting(grabbed["hash"])
    # Sonarr does not know the series here, so it could not remember the removal.
    kept = await agent.call("remove_from_queue", download_ids=[grabbed["hash"]])
    assert "did not find out the series" in kept["queue"][grabbed["hash"].upper()]
    blind = await agent.call("pending_imports", download_id=grabbed["hash"])
    assert "give series_id" in blind["hint"] and "library" not in blind
    assert blind["page"].endswith("/topic/301")
    read = await agent.call("pending_imports", download_id=grabbed["hash"], description=True)
    assert TRANSLATION in read["description"]
    one = await agent.call("pending_imports", download_id=grabbed["hash"], series_id=dark, season=3)
    assert len(one["to_import"]) == 3 and len(one["episodes"]) == 8

    episodes = await episode_ids(agent, dark, 3, range(6, 9))
    items = [
        {"path": f["path"], "episode_ids": [e]}
        for f, e in zip(sorted(one["to_import"], key=lambda f: f["path"]), episodes, strict=True)
    ]
    result = await agent.finish_or(
        await agent.call("import_files", download_id=grabbed["hash"], series_id=dark, items=items)
    )
    assert [i["episodes"] for i in result["imported"]] == [["S03E06"], ["S03E07"], ["S03E08"]]
    await stand.refresh_queue()
    assert await stand.queue() == []

    # No "grabbed" event exists for such a download: the page comes from the torrent comment.
    history = (await agent.call("series_overview", series_id=dark, season=3))["history"]
    assert history[0]["page"].endswith("/topic/301") and history[0]["events"] == ["imported"]
    _, _, releases = await agent.search(dark, season=3, source="jackett", queries=[RUSSIAN_DARK])
    assert [r["title"] for r in releases if r.get("previous_release_seasons")] == [release["title"]]
