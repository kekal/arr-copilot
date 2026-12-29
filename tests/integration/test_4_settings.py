"""Settings of Sonarr: preview, revision, untouched fields and keys."""

import pytest

from stand import JACKETT, RUSSIAN_DARK, topic


@pytest.fixture
async def indexer(stand, dark):
    return next(i for i in await stand.sonarr("GET", "/indexer") if i["name"] == "Chaos")


async def test_sections(agent, stand, dark):
    indexers = (await agent.call("sonarr_settings", section="indexers"))["items"]
    assert "Chaos" in [i["name"] for i in indexers]
    profiles = (await agent.call("sonarr_settings", section="quality_profiles"))["items"]
    hd = next(p for p in profiles if p["name"] == "HD-1080p")
    assert hd["cutoff"] in hd["allowed_worst_to_best"]
    trackers = (await agent.call("sonarr_settings", section="jackett_trackers"))["items"]
    assert {t["id"]: t["in_sonarr"] for t in trackers} == {"standtracker": False, "standbroken": False}
    await agent.fail("sonarr_settings", section="indexers", id=999)


async def test_format_and_score_in_a_profile(agent, stand, dark):
    changes = {
        "name": "Studio A",
        "specifications": [
            {
                "name": "studio",
                "implementation": "ReleaseTitleSpecification",
                "required": True,
                "fields": {"value": "Studio A"},
            }
        ],
    }
    preview = await agent.call("update_sonarr_settings", section="custom_formats", changes=changes)
    assert preview["status"] == "preview" and await stand.sonarr("GET", "/customformat") == []
    created = await agent.call(
        "update_sonarr_settings", section="custom_formats", changes=changes, apply=True, revision=preview["revision"]
    )
    assert created["status"] == "applied"

    profile = next(p for p in await stand.sonarr("GET", "/qualityprofile") if p["name"] == "HD-1080p")
    request = {"section": "quality_profiles", "id": profile["id"], "changes": {"formatItems": {"Studio A": 100}}}
    preview = await agent.call("update_sonarr_settings", **request)
    assert preview["changes"] == [{"field": "formatItems.Studio A", "old": 0, "new": 100}]
    needed = await agent.fail("update_sonarr_settings", **request, apply=True)
    assert needed["revision"] == preview["revision"]

    # Someone changes the profile in between.
    await stand.sonarr("PUT", f"/qualityprofile/{profile['id']}", json={**profile, "minUpgradeFormatScore": 5})
    stale = await agent.fail("update_sonarr_settings", **request, apply=True, revision=preview["revision"])
    assert "have changed" in stale["error"] and stale["revision"] != preview["revision"] and stale["changes"]
    applied = await agent.call("update_sonarr_settings", **request, apply=True, revision=stale["revision"])
    assert applied["changes"][0]["old"] == 0

    now = await stand.sonarr("GET", f"/qualityprofile/{profile['id']}")
    profile["minUpgradeFormatScore"] = 5
    profile["formatItems"][0]["score"] = 100
    assert now == profile
    same = await agent.call("update_sonarr_settings", **request)
    assert same["status"] == "no_changes"

    short = (await agent.call("sonarr_settings", section="custom_formats", id=created["id"]))["item"]["specifications"]
    short[0]["fields"]["value"] = "Studio B"
    request = {"section": "custom_formats", "id": created["id"], "changes": {"specifications": short}}
    preview = await agent.call("update_sonarr_settings", **request)
    await agent.call("update_sonarr_settings", **request, apply=True, revision=preview["revision"])
    saved = (await stand.sonarr("GET", f"/customformat/{created['id']}"))["specifications"][0]
    assert saved["fields"][0]["value"] == "Studio B" and saved["required"] is True


async def test_indexer_priority_keeps_the_key(agent, stand, dark, indexer):
    request = {"section": "indexers", "id": indexer["id"], "changes": {"priority": 7, "fields": {"minimumSeeders": 3}}}
    preview = await agent.call("update_sonarr_settings", **request)
    assert {c["field"]: c["new"] for c in preview["changes"]} == {"priority": 7, "fields.minimumSeeders": 3}
    await agent.call("update_sonarr_settings", **request, apply=True, revision=preview["revision"])
    now = await stand.sonarr("GET", f"/indexer/{indexer['id']}")
    indexer["priority"] = 7
    next(f for f in indexer["fields"] if f["name"] == "minimumSeeders")["value"] = 3
    assert now == indexer
    # The key is hidden even from us; the tracker still gets the real one.
    await stand.tracker()
    await agent.search(dark, source="sonarr")
    asked = [r for r in await stand.tracker_requests() if "/torznab" in r]
    assert asked and all("apikey=stand-indexer-key" in r for r in asked)


async def test_refused_changes(agent, stand, indexer):
    base = {"section": "indexers", "id": indexer["id"]}
    assert (
        "is hidden"
        in (await agent.fail("update_sonarr_settings", **base, changes={"fields": {"apiKey": "x"}}))["error"]
    )
    assert "priority" in (await agent.fail("update_sonarr_settings", **base, changes={"nosuch": 1}))["options"]
    await agent.fail("update_sonarr_settings", **base, changes={})
    moved = await agent.fail("update_sonarr_settings", **base, changes={"fields": {"baseUrl": "http://evil.example"}})
    assert "only by the owner" in moved["error"]
    # A value that cannot be written is refused at the preview already.
    assert "priority" in (await agent.fail("update_sonarr_settings", **base, changes={"priority": "high"}))["error"]
    await agent.fail("update_sonarr_settings", section="quality_profiles", changes={"name": "new"})
    missing = {"formatItems": {"No such format": 1}}
    failed = await agent.fail("update_sonarr_settings", section="quality_profiles", id=1, changes=missing)
    assert "custom_formats" in failed["next_step"]
    # The consent covers exactly what was shown.
    shown = await agent.call("update_sonarr_settings", **base, changes={"priority": 11})
    other = {"changes": {"priority": 12}, "apply": True, "revision": shown["revision"]}
    assert "changes have changed" in (await agent.fail("update_sonarr_settings", **base, **other))["error"]
    await agent.fail("update_sonarr_settings", section="indexers", changes={"jackett_tracker": "nosuch"})


async def test_connect_a_jackett_tracker(agent, stand, dark):
    request = {"section": "indexers", "changes": {"jackett_tracker": "standtracker", "priority": 10}}
    preview = await agent.call("update_sonarr_settings", **request)
    applied = await agent.call("update_sonarr_settings", **request, apply=True, revision=preview["revision"])
    saved = await stand.sonarr("GET", f"/indexer/{applied['id']}")
    fields = {f["name"]: f.get("value") for f in saved["fields"]}
    assert (saved["enableRss"], saved["enableAutomaticSearch"], saved["enableInteractiveSearch"]) == (
        True,
        True,
        True,
    )
    assert saved["priority"] == 10 and fields["baseUrl"] == f"{JACKETT}/api/v2.0/indexers/standtracker/results/torznab"
    assert fields["categories"] == fields["animeCategories"]
    assert {3000, 5000, 5070} < set(fields["categories"]) and max(fields["categories"]) > 100000
    trackers = (await agent.call("sonarr_settings", section="jackett_trackers"))["items"]
    assert next(t for t in trackers if t["id"] == "standtracker")["indexer_id"] == applied["id"]
    assert "already connected" in (await agent.fail("update_sonarr_settings", **request))["error"]

    # A release that Sonarr found through Jackett: the link carries the key of Jackett, the answer does not.
    job_id, _, found = await agent.search(dark, season=3, source="sonarr")
    release = topic(found, "the third one")
    details = (await agent.call("release_details", job_id=job_id, release_ids=[release["release_id"]]))["releases"][0]
    assert len(details["files"]) == 3 and details["description"]


async def test_sonarr_checks_a_new_indexer(agent, stand, dark):
    request = {"section": "indexers", "changes": {"jackett_tracker": "standbroken"}}
    preview = await agent.call("update_sonarr_settings", **request)
    before = len(await stand.sonarr("GET", "/indexer"))
    failed = await agent.fail("update_sonarr_settings", **request, apply=True, revision=preview["revision"])
    assert failed["service"] == "Sonarr" and "400" in failed["error"]
    assert len(await stand.sonarr("GET", "/indexer")) == before


async def test_failing_indexer_starts_jackett(agent, stand, dark):
    """Sonarr hides the failure of an indexer behind an empty answer."""
    for item in await stand.sonarr("GET", "/indexer"):
        if item["name"] != "Chaos":
            await stand.sonarr("DELETE", f"/indexer/{item['id']}")
    await stand.tracker(torznab="error")
    try:
        _, done, releases = await agent.search(dark, queries=[RUSSIAN_DARK])
        assert {r["source"] for r in releases} == {"jackett"}
    finally:
        await stand.tracker()
        await stand.add_indexer()
