import os

import pytest

if "AGENT_URL" not in os.environ:
    collect_ignore_glob = ["*"]
elif [os.environ[f"{name}_URL"].rpartition(":")[2] for name in ("SONARR", "JACKETT", "QBITTORRENT")] != ["18989", "19117", "18080"]:
    # The tests change settings and import files, and the real services differ only by their ports.
    pytest.exit("These are not the services of the stand, nothing was run", 2)
else:
    from stand import Agent, Stand

    @pytest.fixture(scope="session")
    async def stand():
        stand = Stand()
        await stand.set_up()
        yield stand
        await stand.close()

    @pytest.fixture(scope="session")
    def agent(stand):
        return Agent()

    @pytest.fixture(scope="session")
    def impatient(stand):
        return Agent(os.environ["IMPATIENT_URL"])

    @pytest.fixture(autouse=True)
    async def normal_tracker(request):
        """Every test starts with a tracker without faults."""
        if "stand" in request.fixturenames or "agent" in request.fixturenames:
            await request.getfixturevalue("stand").tracker()

    async def add(agent, title, year, **options):
        found = await agent.call("series_overview", query=title)
        if "series_id" in found:
            return found["series_id"]
        option = next(o for o in found["options"] if o["title"] == title and o["year"] == year)
        added = await agent.call("add_series", tvdb_id=option["tvdb_id"], quality_profile="HD-1080p", **options)
        assert added["status"] == "added" and added["episodes"] > 0
        return added["series_id"]

    @pytest.fixture(scope="session")
    async def dark(agent):
        """An ordinary series, three seasons."""
        return await add(agent, "Dark", 2017)

    @pytest.fixture(scope="session")
    async def bebop(agent):
        """An anime."""
        return await add(agent, "Cowboy Bebop", 1998, series_type="anime")
