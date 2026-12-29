"""Search, fallbacks to Jackett and reading of releases."""

import asyncio
import json

from stand import MADE_UP, RUSSIAN_DARK, topic


TOPIC = "Baran bo Odar"


async def site_queries(stand) -> list[str]:
    return [r for r in await stand.tracker_requests() if r.startswith("/site/")]


async def test_found_in_sonarr_does_not_start_jackett(agent, stand, dark):
    _, done, releases = await agent.search(dark)
    assert {r["source"] for r in releases} == {"sonarr"} and "rejections" in releases[0]
    assert await site_queries(stand) == []


async def test_empty_sonarr_starts_jackett(agent, stand, dark):
    await stand.tracker(torznab="empty")
    _, done, releases = await agent.search(dark, queries=[f"{RUSSIAN_DARK} S02E05", "Dark"])
    assert {r["source"] for r in releases} == {"jackett"} and len(releases) == 9
    assert done["hint"].startswith("Sonarr found nothing")
    # The other tracker does not answer; it does not stop the search.
    assert len(done["warnings"]) == 1 and done["warnings"][0].startswith("Tracker B: ")
    assert "Exception" not in done["warnings"][0]
    # The person sees what was asked and who has answered.
    assert done["series"] == "Dark" and done["season"] == 1 and RUSSIAN_DARK in done["searched_titles"]
    assert list(done["answered"].values()) == [9] and "waiting_for" not in done
    # The suffix would reach trackers as parameters they do not understand.
    assert all("S02E05" not in q and "season" not in q for q in await site_queries(stand))
    # TV first and newest first, the rest at the end.
    assert releases[-1]["category"] == "Audio"
    assert [r["date"] for r in releases[:-1]] == sorted((r["date"] for r in releases[:-1]), reverse=True)


async def test_only_sonarr_does_not_start_jackett(agent, stand, dark):
    await stand.tracker(torznab="empty")
    _, done, releases = await agent.search(dark, source="sonarr")
    assert releases == [] and "source=jackett" in done["hint"]
    assert await site_queries(stand) == []


async def test_sonarr_failure_starts_jackett(impatient, stand, dark):
    """Sonarr does not answer within the limit."""
    await stand.tracker(torznab="slow", slow_seconds=8, slow_pages=1)
    _, done, releases = await impatient.search(dark, queries=[RUSSIAN_DARK])
    assert {r["source"] for r in releases} == {"jackett"}
    assert "Sonarr: did not answer in time" in done["warnings"]
    started = await impatient.call("search_start", series_id=dark, season=1, source="sonarr")
    failed = await impatient.finish(started, failed=True)
    assert failed["service"] == "Sonarr" and failed["next_step"]


async def test_slow_tracker_is_dropped(impatient, stand, dark):
    await stand.tracker(site="slow", slow_seconds=6)
    started = await impatient.call(
        "search_start", series_id=dark, season=1, source="jackett", queries=["dark 77"], trackers=["standtracker"]
    )
    await asyncio.sleep(1)
    running = await impatient.call("job_status", job_id=started["job_id"])
    assert running["waiting_for"] == ["Tracker A"] and running["searched_titles"] == ["dark 77", "Dark"]
    failed = await impatient.finish(started, failed=True)
    assert "did not answer in 4 s" in failed["error"]


async def test_choice_of_trackers(agent, stand, dark):
    _, done, _ = await agent.search(dark, source="jackett", trackers=["standtracker", "nosuch"])
    assert done["warnings"] == ["Trackers not set up in Jackett: nosuch"]


async def test_the_same_search_is_not_started_twice(agent, stand, dark):
    await stand.tracker(torznab="slow", slow_seconds=5, slow_pages=1)
    first, second = await asyncio.gather(*(agent.call("search_start", series_id=dark, season=2) for _ in range(2)))
    other = await agent.call("search_start", series_id=dark, season=3)
    assert first["job_id"] == second["job_id"] != other["job_id"]
    waiting = await agent.call("job_status", job_id=first["job_id"])
    assert waiting["state"] == "running"
    await agent.finish(first)
    await agent.finish(other)


async def test_scopes(agent, stand, dark):
    for options, expected in (
        ({}, "ep=1"),
        ({"scope": "episode", "episode": 5}, "ep=5"),
        ({"scope": "season"}, "season=2"),
    ):
        await stand.tracker()
        await agent.search(dark, season=2, source="sonarr", **options)
        asked = [r for r in await stand.tracker_requests() if "t=tvsearch" in r]
        assert asked and all("season=2" in r for r in asked) and any(expected in r for r in asked), asked
        assert ("ep=" in "".join(asked)) == ("scope" not in options or options["scope"] == "episode")
    await agent.fail("search_start", series_id=dark, season=1, scope="episode")


async def test_pages_of_the_result(agent, stand, dark):
    job_id, done, releases = await agent.search(dark)
    part = (await agent.call("job_status", job_id=job_id, offset=2, limit=2))["result"]
    assert part["releases"] == releases[2:4] and part["next_offset"] == 4 and part["total"] == len(releases)


async def test_errors_of_a_search(agent, stand, dark):
    lost = await agent.fail("job_status", job_id="nosuch")
    assert "The job is not found" in lost["error"] and "pending_imports" in lost["next_step"]
    started = await agent.call("search_start", series_id=9999, season=1)
    assert "in the library" in (await agent.finish(started, failed=True))["error"]
    job_id, _, _ = await agent.search(dark)
    await agent.fail("release_details", job_id=job_id, release_ids=["s999"])


COLUMNS = ["Series", "Have", "Aired", "Missing"]


async def test_the_original_title_is_always_searched(agent, stand, dark):
    """A translation made up by the agent finds nothing by itself."""
    _, done, releases = await agent.search(dark, source="jackett", queries=["Some made up translation"])
    assert "Dark" in done["searched_titles"] and len(releases) >= 9
    # Here the trackers write only the translation, so the guide has to tell that it belongs to this series.
    assert done["result"]["translated_titles"] == {"from_guides": [RUSSIAN_DARK]}
    # A release found by Sonarr has both titles, and no guide is needed.
    _, done, _ = await agent.search(dark, source="sonarr")
    assert done["result"]["translated_titles"] == {"from_releases": [RUSSIAN_DARK]}


async def test_guides_to_titles(agent, stand, dark, bebop):
    # The answers may be known from other tests already.
    await stand.restart("media-agent")
    await stand.tracker(torznab="empty", site="empty")
    found = await agent.call("series_overview", query=MADE_UP)
    assert [m["series_id"] for m in found["matches"]] == [bebop] and "guide" in found["hint"]
    for _ in range(2):
        _, done, _ = await agent.search(dark)
        assert done["result"]["translated_titles"] == {"from_guides": [RUSSIAN_DARK]}
    # Everything was asked once, however often it is needed.
    asked = [r for r in await stand.tracker_requests() if r.startswith(("/api/animes", "/w/api.php"))]
    assert asked and len(asked) == len(set(asked)) and len(asked) <= 5


async def test_a_broken_guide_is_left_alone(impatient, stand, dark):
    await stand.restart("impatient")
    await stand.tracker(guides="error", torznab="empty", site="empty")
    for _ in range(2):
        _, done, releases = await impatient.search(dark)
        assert releases == [] and "translated_titles" not in done["result"]
    assert len([r for r in await stand.tracker_requests() if r.startswith("/w/api.php")]) == 1


async def test_every_command_shows_a_series_alike(agent, stand, dark):
    page = await agent.call("series_overview")
    rows = [
        next(s for s in page["library"] if s["series_id"] == dark),
        await agent.call("series_overview", series_id=dark),
        await agent.call("series_overview", query="Dark", season=1),
        next(s for s in (await agent.call("wanted"))["wanted"] if s["series_id"] == dark),
        await agent.call("add_series", tvdb_id=334824),
    ]
    assert page["total"] == len(page["library"]) and (await agent.call("series_overview", offset=100))["library"] == []
    first = rows[0]["card"]
    assert list(first) == COLUMNS and all(row["card"] == first for row in rows)
    assert first["Series"] == "Dark (2017)" and first["Aired"] == "S3E8, 27.06.2020"


async def test_wanted_is_the_section_of_sonarr(agent, stand, dark):
    page = await stand.sonarr("GET", "/wanted/missing", params={"pageSize": 1000, "monitored": True})
    answer = await agent.call("wanted")
    assert answer["episodes_total"] == page["totalRecords"] > 0 and answer["series_total"] == len(answer["wanted"])
    for row in answer["wanted"]:
        shown = {
            (int(season.removeprefix("S")), number)
            for season, text in (part.split(": ") for part in row["card"]["Missing"].split("; "))
            for piece in text.split(", ")
            for number in range(int(piece.split("-")[0]), int(piece.split("-")[-1]) + 1)
        }
        assert shown == {
            (e["seasonNumber"], e["episodeNumber"]) for e in page["records"] if e["seriesId"] == row["series_id"]
        }


async def test_releases_come_as_rows_of_a_sorted_table(agent, stand, dark):
    job_id, _, found = await agent.search(dark)
    ids = [r["release_id"] for r in found]
    answer = await agent.call("release_details", job_id=job_id, release_ids=ids[:12])
    titles = {r["release_id"]: r["title"] for r in found}
    rows = {titles[r["release_id"]]: r for r in answer["table"]}
    # Every row has every column, in the same order, also when nothing is known.
    names = ["Tracker", "Format", "Resolution", "Size", "Seeders", "Episodes", "Translation", "Subtitles"]
    assert all(list(r["columns"]) == names and all(r["columns"].values()) for r in answer["table"])
    first = next(row for title, row in rows.items() if TOPIC in title)
    assert first["columns"]["Tracker"].startswith("[Chaos](http") and first["columns"]["Tracker"].endswith(
        "/topic/101)"
    )
    assert (first["columns"]["Resolution"], first["columns"]["Format"]) == ("1080p", "H.264")
    assert first["columns"]["Episodes"] == "1-4" and first["sound_inside"] is True
    # The second season has its sound beside the video, so it goes below.
    order = list(rows)
    secrets = next(title for title in order if "Secrets of Winden" in title)
    assert rows[secrets]["sound_inside"] is False and "_order" not in rows[secrets]
    known = [row["columns"]["Resolution"] for row in rows.values()]
    heights = [r != "not stated" and int(r[:-1]) >= 1080 for r in known]
    assert heights == sorted(heights, reverse=True)
    # The same releases opened in parts give the same table, and the server names those that are still closed.
    job_id, _, _ = await agent.search(dark, scope="season")
    parts = [await agent.call("release_details", job_id=job_id, release_ids=[i]) for i in ids[:12]]
    assert [r["columns"] for r in parts[-1]["table"]] == [r["columns"] for r in answer["table"]]
    assert len(parts[0]["table"]) == 1
    jackett, _, there = await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    one, *others = [r["release_id"] for r in there if RUSSIAN_DARK in r["title"]]
    partly = await agent.call("release_details", job_id=jackett, release_ids=[one])
    # Everything that is not opened is named, whatever its title: what is of this series is for the agent to see.
    assert {r["release_id"] for r in partly["left_out"]} == {r["release_id"] for r in there} - {one}
    assert others and "left_out" in partly["hint"]


async def test_a_part_of_a_title_is_not_the_title(agent, stand, bebop):
    found = await agent.call("series_overview", query="Bebop")
    assert [s["series_id"] for s in found["similar_in_library"]] == [bebop] and "series_id" not in found


async def test_two_searches_give_one_table(agent, stand, dark):
    one, _, by_sonarr = await agent.search(dark)
    two, _, by_jackett = await agent.search(dark, source="jackett")
    third = topic(by_jackett, "the third one")["release_id"]
    first = topic(by_sonarr, TOPIC)["release_id"]
    answer = await agent.call("release_details", job_id=one, release_ids=[first], more={two: [third, third]})
    assert {(r["job_id"], r["release_id"]) for r in answer["releases"]} == {(one, first), (two, third)}
    # The same search twice finds the same release, and it is shown once.
    again, _, repeated = await agent.search(dark, scope="season")
    answer = await agent.call(
        "release_details", job_id=one, release_ids=[first], more={again: [topic(repeated, TOPIC)["release_id"]]}
    )
    assert len(answer["releases"]) == 1
    await agent.fail("release_details", job_id=one, release_ids=[first], more={"nosuch": ["s1"]})


async def test_details_survive_every_bad_page(agent, stand, dark):
    job_id, _, found = await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    names = ("only a magnet", "closed", "soundtrack", "redirect", "broken", "robot")
    ids = [topic(found, name)["release_id"] for name in names]
    answer = await agent.call("release_details", job_id=job_id, release_ids=ids)
    by_id = {r["release_id"]: r for r in answer["releases"]}
    magnet, login, music, redirect, broken, robot = (by_id[i] for i in ids)
    # A release without video is not for the table, so it is the last one.
    assert answer["releases"][-1] is music
    assert magnet["files"] is None and "magnet" in magnet["files_error"] and "not verified" in magnet["hint"]
    assert magnet["description"]
    assert login["description_error"] == "the page asks for a login" and len(login["files"]) == 1
    assert music["files"] is None and music["other_files"] == {"audio": 2}
    assert music["separate_tracks"][0]["files"] == 2 and "without video" in music["hint"]
    assert "internal network" in redirect["description_error"]
    # Jackett answers 404 when the tracker sends something else instead of a .torrent.
    assert broken["files"] is None and "code 404" in broken["files_error"]
    assert broken["description_error"] == "the page answered with code 404"
    # The owner can open the page in a browser, the server cannot.
    assert "robots" in robot["description_error"] and robot["page"] and "will not help" in robot["next_step"]


async def test_a_cookie_opens_a_page_behind_a_login(agent, stand, dark):
    job_id, _, found = await agent.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    release_id = topic(found, "closed")["release_id"]

    async def details():
        return (await agent.call("release_details", job_id=job_id, release_ids=[release_id]))["releases"][0]

    closed = await details()
    assert "set_site_cookie" in closed["next_step"]
    kept = await agent.call("set_site_cookie", site=closed["page"], cookie="Cookie: session=stand-session-1; a=1")
    assert kept["state"] == "kept" and kept["survives_a_restart"] is True
    assert "Released: 2017" in (await details())["description"]
    log = await agent.call("logs", source="media-agent", contains="set_site_cookie")
    assert log["lines"] and "stand-session" not in str(log)
    # Without the cookie the text it has opened is forgotten too.
    assert (await agent.call("set_site_cookie", site=closed["page"], cookie=""))["state"] == "forgotten"
    assert (await details())["description_error"] == "the page asks for a login"


async def test_full_text_and_other_files(agent, stand, dark):
    job_id, _, found = await agent.search(dark)
    release_id = topic(found, "Secrets of Winden")["release_id"]
    short = (await agent.call("release_details", job_id=job_id, release_ids=[release_id]))["releases"][0]
    full = (await agent.call("release_details", job_id=job_id, release_ids=[release_id], full_text=True))["releases"][0]
    assert len(short["files"]) == 8 and short["other_files"] == {"audio": 1, "subtitles": 1}
    assert [(t["folder"], t["kind"], t["example"]) for t in short["separate_tracks"]] == [
        ("sound", "audio", "rus.ac3"), ("subs", "subtitles", "rus.srt"),
    ]  # fmt: skip
    assert "Released: 2017" in short["description"] and short["description"].endswith("…")
    assert len(full["description"]) > 3000 and full["description"].startswith(short["description"][:-1])
    # The .torrent and the page were asked for once: trackers limit downloads and requests.
    asked = await stand.tracker_requests()
    assert len([r for r in asked if r.startswith("/dl/102")]) == 1
    assert len([r for r in asked if r.startswith("/topic/102")]) <= 1


async def test_slow_page_goes_to_the_background(impatient, stand, dark):
    """A command longer than its limit, two seconds here, leaves the connection and goes on; progress arrives meanwhile."""
    job_id, _, found = await impatient.search(dark, source="jackett", queries=[RUSSIAN_DARK])
    ids = [topic(found, name)["release_id"] for name in ("slow", "the third one")]
    seen = []

    async def progress(done, total, message):
        seen.append(message)

    result = await impatient.raw("release_details", {"job_id": job_id, "release_ids": ids}, progress)
    assert '"state":"running"' in result.content[0].text and "Read 1 of 2 releases" in result.content[0].text
    assert "Read 1 of 2 releases" in seen
    again = await impatient.call("release_details", job_id=job_id, release_ids=ids[1:])
    assert again["releases"][0]["description"]
    done = await impatient.finish(json.loads(result.content[0].text))
    assert all(r["description"] and r["files"] for r in done["result"]["releases"])
