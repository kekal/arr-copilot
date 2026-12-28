"""guide, series_overview, search_start, job_status, release_details."""

import asyncio
import re
from collections import Counter
from dataclasses import dataclass, field
from textwrap import shorten
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from .. import facts, instructions
from ..cards import card, cards
from ..compact import human_size
from ..errors import ServiceError
from ..jobs import MAX_WAIT, Job
from ..pages import LOGIN_ERROR
from ..rows import row, without_empty
from ..services import Services, reporter
from ..titles import base, from_guides, from_releases, known_titles, looks_like, search_names, simple
from ..torrent import Torrent, TorrentError, magnet_hash, parse_torrent

PARALLEL_TRACKERS = 4
LIBRARY_PAGE = 50
MAX_DETAILS = 12
MAX_LEFT_OUT = 30
# Sonarr does not see releases with unusual titles, so a short list from it is not the whole choice.
ENOUGH = 10
KEEP_ALL = "Drop only other series. Open every release of this one with release_details, the choice is up to the person"
NO_VIDEO = "the release has no video files"
READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)
# "Name S02E05" would be split by Jackett into parameters that trackers do not understand.
EPISODE_SUFFIX = re.compile(r"(?i)\s+(s\d{1,4}(e\d{1,4}[a-z]?)?|e\d{1,4}[a-z]?)$")

SeriesId = Annotated[int, Field(description="Id of the series from series_overview")]


@dataclass(eq=False)
class Release:
    id: str
    source: Literal["sonarr", "jackett"]
    raw: dict
    title: str
    tracker: str
    size: int | None = None
    seeders: int | None = None
    date: str | None = None
    page: str | None = None
    link: str | None = None
    hash: str | None = None
    category: str | None = None
    is_tv: bool = False
    previous: list[int] | bool | None = None
    # Downloaded once and reused by grab_release: trackers limit downloads.
    torrent: bytes | None = None
    magnet: str | None = None

    def fact(self) -> dict:
        result = {
            "release_id": self.id,
            "source": self.source,
            "title": self.title,
            "tracker": self.tracker,
            "category": self.category,
            "size": human_size(self.size),
            "seeders": self.seeders,
            "date": (self.date or "")[:10],
            "previous_release_seasons": self.previous,
        }
        if self.source == "sonarr":
            raw = self.raw
            episodes = raw.get("mappedEpisodeNumbers") or raw.get("episodeNumbers")
            guess = {
                "season": raw.get("mappedSeasonNumber") or raw.get("seasonNumber"),
                "episodes": episodes or raw.get("absoluteEpisodeNumbers"),
                "full_season": raw.get("fullSeason") or None,
            }
            result |= {
                "quality": facts.quality_name(raw),
                # For a title it could not read Sonarr sends season 0 without episodes.
                "sonarr_guess": guess if guess["episodes"] or guess["full_season"] else None,
                "rejections": raw.get("rejections"),
            }
        return result


@dataclass
class Search:
    """What was asked, so that an expired result can be asked for again, and what was found."""

    series_id: int
    season: int
    target: dict[str, int] = field(default_factory=dict)
    releases: dict[str, Release] = field(default_factory=dict)
    # The titles the trackers were asked for, and translated ones for another search.
    searched: list[str] = field(default_factory=list)
    translated: dict[str, list[str]] = field(default_factory=dict)
    # Every title of the series, and the rows of the releases opened so far.
    titles: list[str] = field(default_factory=list)
    rows: dict[str, dict] = field(default_factory=dict)

    def add(self, release: Release) -> None:
        self.releases[release.id] = release

    def pick(self, release_id: str) -> Release:
        if release_id not in self.releases:
            raise ServiceError("Server", f"this search has no release {release_id}", "Take release_id from job_status")
        return self.releases[release_id]


def get_search(services: Services, job_id: str) -> Search:
    job = services.jobs.get(job_id)
    if not isinstance(job.result, Search):
        if job.finished is None and job.kind == "search":
            raise ServiceError("Server", "the search is still running", "Wait for its end through job_status")
        raise ServiceError("Server", "this is not a search job with a result", "Pass job_id from search_start")
    return job.result


def register(mcp: MCPServer, services: Services) -> None:
    def tool(name: str, annotations: ToolAnnotations):
        return mcp.tool(name, description=instructions.TOOLS[name], annotations=annotations, structured_output=False)

    @tool("guide", READ)
    async def guide() -> CallToolResult:
        return CallToolResult(content=[TextContent(type="text", text=instructions.GUIDE)])

    @tool("series_overview", READ)
    async def series_overview(
        ctx: Context,
        query: Annotated[
            str | None,
            Field(
                description="Title. The English or the original one is safer: Sonarr does not know every translated title"
            ),
        ] = None,
        series_id: Annotated[int | None, Field(description="Id instead of the title")] = None,
        season: Annotated[
            int | None, Field(ge=0, description="Show the episodes, the files and the history of the season")
        ] = None,
        offset: Annotated[int, Field(ge=0, description="For the list of the library: the series to start from")] = 0,
    ) -> CallToolResult:
        return await services.run(
            ctx, "series_overview", lambda job: overview(services, query, series_id, season, offset)
        )

    @tool("wanted", READ)
    async def wanted(ctx: Context) -> CallToolResult:
        return await services.run(ctx, "wanted", lambda job: wanted_list(services))

    @tool("search_start", ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=False))
    async def search_start(
        series_id: SeriesId,
        season: Annotated[int, Field(ge=0)],
        source: Annotated[
            Literal["auto", "sonarr", "jackett"],
            Field(description="auto: Sonarr first, Jackett after an empty answer or an error"),
        ] = "auto",
        scope: Annotated[
            Literal["first_episode", "episode", "season"], Field(description="What to search for through Sonarr")
        ] = "first_episode",
        episode: Annotated[int | None, Field(ge=0, description="Number of the episode, only for scope=episode")] = None,
        queries: Annotated[
            list[str] | None,
            Field(
                max_length=4,
                description="Titles for the trackers, the original one first. The server adds the titles known to Sonarr by itself",
            ),
        ] = None,
        trackers: Annotated[
            list[str] | None,
            Field(
                description="Ids of the trackers in Jackett, all by default. They do not affect the search in Sonarr"
            ),
        ] = None,
    ) -> CallToolResult:
        if scope == "episode" and episode is None:
            error = ServiceError("Server", "scope=episode needs the number of the episode", "Pass episode")
            return services.answer(error.payload(), is_error=True)
        names = tuple(dict.fromkeys(EPISODE_SUFFIX.sub("", q.strip()) for q in queries or [] if q.strip()))
        key = (series_id, season, source, scope, episode, names, tuple(sorted(trackers or [])))
        job, created = services.jobs.start(
            "search", lambda job: search(services, job, series_id, season, source, scope, episode, names, trackers), key
        )
        hint = "Wait for the result: job_status with wait_seconds=40"
        return services.answer(
            {"job_id": job.id, "hint": hint if created else "Such a search is already running. " + hint}
        )

    @tool("job_status", READ)
    async def job_status(
        ctx: Context,
        job_id: str,
        wait_seconds: Annotated[int, Field(ge=0, le=40, description="How long to wait for changes")] = 0,
        offset: Annotated[int, Field(ge=0, description="The release to start the result from")] = 0,
        limit: Annotated[int, Field(ge=1, le=50)] = 50,
    ) -> CallToolResult:
        try:
            job = services.jobs.get(job_id)
        except ServiceError as error:
            return services.answer(error.payload(), is_error=True)
        await job.wait_change(min(wait_seconds, MAX_WAIT))
        await reporter(ctx)(job.elapsed, job.message())
        return services.answer(status(job, offset, limit), is_error=job.error is not None)

    @tool("release_details", READ)
    async def release_details(
        ctx: Context,
        job_id: Annotated[str, Field(description="The job from search_start")],
        release_ids: Annotated[list[str], Field(min_length=1, max_length=MAX_DETAILS)],
        full_text: Annotated[
            bool, Field(description="A longer piece of the description, when it ends with an ellipsis and data is missing")
        ] = False,
        more: Annotated[
            dict[str, list[str]] | None,
            Field(description='Releases of another search for the same table: {"job_id": ["release_id"]}'),
        ] = None,
    ) -> CallToolResult:
        wanted = {job_id: release_ids, **{k: v for k, v in (more or {}).items() if k != job_id}}
        return await services.run(ctx, "release_details", lambda job: details(services, job, wanted, full_text))


async def overview(
    services: Services, query: str | None, series_id: int | None, season: int | None, offset: int = 0
) -> dict:
    sonarr = services.sonarr
    if series_id is None:
        if not (query and query.strip()):
            library = sorted(await sonarr.series(), key=lambda s: s["title"])
            result: dict[str, Any] = {
                "total": len(library),
                "library": await cards(services, library[offset : offset + LIBRARY_PAGE]),
                "hint": None if library else "The library of Sonarr is empty",
            }
            if offset + LIBRARY_PAGE < len(library):
                result["next_offset"] = offset + LIBRARY_PAGE
            return result
        library = await sonarr.series()
        found = match_series(library, query)
        if not found:
            return await suggestions(services, query, library)
        if len(found) > 1:
            return {
                "matches": await cards(services, found[:10]),
                "total": len(found),
                "hint": "Several series fit, choose series_id",
            }
        series_id = found[0]["id"]
    series, every, missing = await asyncio.gather(
        sonarr.series_by_id(series_id), sonarr.episodes(series_id), sonarr.wanted()
    )
    result = {
        "series_id": series["id"],
        "card": card(series, every, missing),
        "tvdb_id": series.get("tvdbId"),
        "title": series["title"],
        "other_titles": list(dict.fromkeys(t["title"] for t in series.get("alternateTitles") or []))[:15],
        "year": series.get("year"),
        "type": series.get("seriesType"),
        "quality_profile": await profile_of(services, series),
        "seasons": season_counts(series),
    }
    if season is None:
        result["hint"] = "Give season to see the episodes, the files and the history"
        return result
    files, history = await asyncio.gather(sonarr.episode_files(series_id), sonarr.series_history(series_id, season))
    episodes = [e for e in every if e["seasonNumber"] == season]
    result["season"] = season
    result["episodes"] = [facts.episode_fact(e) for e in episodes]
    result["files"] = [facts.library_file(f, episodes) for f in files if f.get("seasonNumber") == season]
    result["history"] = await facts.download_facts(services, history, episodes)
    if not episodes:
        result["hint"] = "Sonarr has no such season"
    return result


def profile_usage(profiles: list[dict], library: list[dict]) -> list[dict]:
    """The profiles of the owner, the usual one first."""
    used = Counter(s["qualityProfileId"] for s in library)
    return [
        {"name": p["name"], "series_with_it": used[p["id"]]} for p in sorted(profiles, key=lambda p: -used[p["id"]])
    ]


async def wanted_list(services: Services) -> dict:
    """The section Wanted of Sonarr as it is, one row per series, the newest missing episode first."""
    records, library = await asyncio.gather(services.sonarr.wanted(), services.sonarr.series())
    latest: dict[int, str] = {}
    for record in records:
        latest[record["seriesId"]] = max(latest.get(record["seriesId"], ""), record.get("airDateUtc") or "")
    shown = sorted((s for s in library if s["id"] in latest), key=lambda s: latest[s["id"]], reverse=True)
    return {
        "episodes_total": len(records),
        "series_total": len(shown),
        "wanted": await cards(services, shown, records),
        "hint": "Show the whole table and ask which series to start with"
        if shown
        else "The section Wanted is empty: Sonarr has everything it monitors",
    }


async def profile_of(services: Services, series: dict) -> dict:
    """The profile with the number of series that share it: a change of the profile touches them all."""
    profiles, library = await asyncio.gather(services.sonarr.settings("quality_profiles"), services.sonarr.series())
    profile_id = series["qualityProfileId"]
    return {
        "id": profile_id,
        "name": next((p["name"] for p in profiles if p["id"] == profile_id), None),
        "series_with_it": sum(s["qualityProfileId"] == profile_id for s in library),
    }


def season_counts(series: dict) -> list[dict]:
    return [
        {
            "season": s["seasonNumber"],
            "files": (s.get("statistics") or {}).get("episodeFileCount", 0),
            "episodes": (s.get("statistics") or {}).get("totalEpisodeCount", 0),
        }
        for s in series.get("seasons") or []
    ]


def match_series(library: list[dict], query: str) -> list[dict]:
    """Exact titles first; otherwise every series that has the words in one of its titles."""
    wanted = simple(query)
    if not wanted:
        return []
    exact, partial = [], []
    for series in library:
        titles = {simple(t) for t in known_titles(series)}
        if wanted in titles:
            exact.append(series)
        elif any(f" {wanted} " in f" {title} " for title in titles):
            partial.append(series)
    return exact or partial


async def translated_query(services: Services, query: str, library: list[dict]) -> tuple[list[dict], list[dict]]:
    """Series the guides know under this title: those of the library, and records of Sonarr for the others."""
    by_name, anime = await asyncio.gather(services.guides.series(query), services.guides.anime(query))
    wanted = simple(query)
    # A guide also returns everything that merely looks alike.
    ids = [i["tvdb_id"] for i in by_name if any(wanted in simple(t) for t in i["translated"])]
    originals = [base(i["original"]) for i in anime if wanted in simple(i["translated"])]
    own = [s for s in library if s["tvdbId"] in ids]
    own += [s for title in dict.fromkeys(originals) for s in match_series(library, title) if s not in own]
    if own:
        return own[:5], []
    terms = [f"tvdb:{i}" for i in ids[:2]] + list(dict.fromkeys(originals))[:1]
    looked = await asyncio.gather(*(services.sonarr.lookup(term) for term in terms))
    return [], [series for found in looked for series in found[:1]]


async def suggestions(services: Services, query: str, library: list[dict]) -> dict:
    own = {s["tvdbId"]: s["id"] for s in library}
    looked = await services.sonarr.lookup(query)
    in_library: list[dict] = []
    guided: list[dict] = []
    # The guides are the last resort: only for a title in another alphabet that Sonarr could not match with the library.
    if not query.isascii() and not any(s["tvdbId"] in own for s in looked[:5]):
        in_library, guided = await translated_query(services, query, library)
    if in_library:
        return {
            "matches": await cards(services, in_library),
            "total": len(in_library),
            "hint": "Found through a guide to translated titles, not by the title in Sonarr. Check that this is the series "
            "the person means, then use series_id",
        }
    found = list({s["tvdbId"]: s for s in [*guided, *looked[:5]]}.values())[:6]
    known = {s["tvdbId"] for s in found}
    rows = {r["series_id"]: r["card"] for r in await cards(services, [s for s in library if s["tvdbId"] in known])}
    options = [
        {
            "tvdb_id": s["tvdbId"],
            "title": s["title"],
            "year": s.get("year"),
            "seasons": len([x for x in s.get("seasons") or [] if x["seasonNumber"] > 0]),
            # The words of the question need not be in the title, so the plot is what confirms the match.
            "original_language": (s.get("originalLanguage") or {}).get("name"),
            "genres": s.get("genres"),
            "about": shorten(s.get("overview") or "", 200, placeholder="…"),
            "in_library": s["tvdbId"] in own,
            "series_id": own.get(s["tvdbId"]),
            "card": rows.get(own.get(s["tvdbId"])),
        }
        for s in found
    ]
    if any(o["in_library"] for o in options):
        hint = "The series may be in the library under another title, check the option with in_library=true"
    elif options:
        hint = (
            "The library has nothing under this title, but Sonarr does not know every translated title. First repeat with "
            "the English and the original one. If it is still not there, suggest in one question to add it through add_series and name the quality "
            "profile: advise the one used by most series"
        )
        return {
            "found_in_library": False,
            "options": options,
            "quality_profiles": profile_usage(await services.sonarr.settings("quality_profiles"), library),
            "hint": hint,
        }
    else:
        hint = "Nothing found, try the original title"
    return {"found_in_library": False, "options": options, "hint": hint}


async def search(
    services: Services,
    job: Job,
    series_id: int,
    season: int,
    source: str,
    scope: str,
    episode: int | None,
    names: tuple[str, ...],
    trackers: list[str] | None,
) -> Search:
    series = await services.sonarr.series_by_id(series_id)
    previous = await facts.previous_sources(services, series_id)
    result = Search(series_id, season)
    job.details = {"series": series["title"], "season": season}
    if source != "jackett":
        job.update("sonarr_search")
        try:
            result.target = await sonarr_target(services, series_id, season, scope, episode)
            for raw in await services.sonarr.releases(services.config.sonarr_search_timeout, **result.target):
                result.add(sonarr_release(raw, f"s{len(result.releases) + 1}"))
        except ServiceError as error:
            if source == "sonarr":
                raise
            job.warnings.append(f"Sonarr: {error.reason}")
        if result.releases:
            few = sum(looks_like(r.title, known_titles(series)) for r in result.releases.values()) < ENOUGH
            job.hint = KEEP_ALL + (
                ". Sonarr has shown only a few of this series, trackers usually have more: search with source=jackett too"
                if few
                else ". If there is nothing of this season, start a search with source=jackett"
            )
        elif source == "auto":
            job.hint = "Sonarr found nothing, going on in Jackett"
        else:
            job.hint = "Sonarr found nothing, start a search with source=jackett"
    if source == "jackett" or (source == "auto" and not result.releases):
        result.searched = search_names(names, series)
        job.details["searched_titles"] = result.searched
        found = await jackett_search(services, job, tuple(result.searched), trackers)
        for release in found:
            result.add(release)
        job.hint = ("Sonarr found nothing, these releases are from Jackett. " if source == "auto" else "") + (
            KEEP_ALL if found else "Nothing found, try other titles in queries"
        )
    # What the trackers themselves write is worth more than a guide, so a guide is asked only without that.
    written = from_releases([r.title for r in result.releases.values()], known_titles(series))
    result.translated = {
        "from_releases": written,
        "from_guides": [] if written else await from_guides(services.guides, series),
    }
    result.titles = [*known_titles(series), *written, *result.translated["from_guides"]]
    for release in result.releases.values():
        keys = [facts.page_key(release.page) if release.page else None, release.hash]
        known = [previous[key] for key in keys if key in previous]
        # Without a known season the mark itself still matters.
        release.previous = (sorted(set().union(*known)) or True) if known else None
    return result


async def sonarr_target(
    services: Services, series_id: int, season: int, scope: str, number: int | None
) -> dict[str, int]:
    if scope == "season":
        return {"series_id": series_id, "season_number": season}
    episodes = await services.sonarr.episodes(series_id, season)
    if scope == "episode":
        episodes = [e for e in episodes if e["episodeNumber"] == number]
    if not episodes:
        raise ServiceError("Sonarr", "has no such season or episode", "Check the season through series_overview")
    return {"episode_id": episodes[0]["id"]}


def sonarr_release(raw: dict, release_id: str) -> Release:
    magnet = raw.get("magnetUrl")
    link = raw.get("downloadUrl")
    if link and link.startswith("magnet:"):
        magnet, link = link, None
    info_hash = raw.get("infoHash") or (magnet_hash(magnet) if magnet else None)
    return Release(
        id=release_id,
        source="sonarr",
        raw=raw,
        title=raw["title"],
        tracker=raw.get("indexer") or "",
        size=raw.get("size"),
        seeders=raw.get("seeders"),
        date=raw.get("publishDate"),
        page=raw.get("infoUrl") or raw.get("commentUrl"),
        link=link,
        magnet=magnet,
        hash=info_hash.lower() if info_hash else None,
    )


async def jackett_search(
    services: Services, job: Job, names: tuple[str, ...], wanted: list[str] | None
) -> list[Release]:
    job.update("jackett_search")
    trackers = await services.jackett.trackers()
    if wanted:
        unknown = set(wanted) - {t["id"] for t in trackers}
        if unknown:
            job.warnings.append("Trackers not set up in Jackett: " + ", ".join(sorted(unknown)))
        trackers = [t for t in trackers if t["id"] in wanted]
    if not trackers:
        raise ServiceError("Jackett", "has no trackers set up for the search", "The owner adds trackers in Jackett")
    unique: dict[str, Release] = {}
    failed = done = 0
    answered: dict[str, int] = {}
    waiting = [t["name"] for t in trackers]
    job.details |= {"answered": answered, "waiting_for": waiting}
    job.update(trackers_done=0, trackers_total=len(trackers), found=0)
    gate = asyncio.Semaphore(PARALLEL_TRACKERS)

    async def one(tracker: dict) -> None:
        nonlocal failed, done
        own: set[int] = set()
        async with gate:
            timeout = services.config.jackett_tracker_timeout
            try:
                async with asyncio.timeout(timeout):
                    for name in names:
                        rows, problem = await services.jackett.search(tracker["id"], name, timeout)
                        if problem:
                            raise ServiceError("Jackett", problem)
                        for raw in rows:
                            own.add(id(merge(unique, jackett_release(raw))))
                answered[tracker["name"]] = len(own)
            except TimeoutError:
                failed += 1
                job.warnings.append(f"{tracker['name']}: did not answer in {timeout:.0f} s")
            except ServiceError as error:
                failed += 1
                job.warnings.append(f"{tracker['name']}: {error.reason}")
            if own:
                # A tracker that failed at the second title has still given something.
                answered[tracker["name"]] = len(own)
            waiting.remove(tracker["name"])
            done += 1
            job.update(trackers_done=done, found=len(set(map(id, unique.values()))))

    await asyncio.gather(*(one(tracker) for tracker in trackers))
    if failed == len(trackers) and not unique:
        raise ServiceError(
            "Jackett", "no tracker answered: " + "; ".join(job.warnings), "Check the trackers in Jackett"
        )
    releases = list({id(r): r for r in unique.values()}.values())
    # TV first and newest first; the rest stays at the end, nothing is hidden.
    releases.sort(key=lambda r: r.date or "", reverse=True)
    releases.sort(key=lambda r: not r.is_tv)
    for number, release in enumerate(releases, 1):
        release.id = f"j{number}"
    return releases


def merge(unique: dict[str, Release], release: Release) -> Release:
    """Only the same hash or the same page is a repeat; similar titles are not. Returns the one that stays."""
    keys = [f"hash:{release.hash}"] if release.hash else []
    keys += [f"page:{facts.page_key(release.page)}"] if release.page else []
    known = next((unique[key] for key in keys if key in unique), release)
    for key in keys or [f"object:{id(release)}"]:
        unique.setdefault(key, known)
    return known


def jackett_release(raw: dict) -> Release:
    magnet = raw.get("MagnetUri")
    info_hash = raw.get("InfoHash") or (magnet_hash(magnet) if magnet else None)
    return Release(
        id="",
        source="jackett",
        raw=raw,
        title=raw["Title"],
        tracker=raw.get("Tracker") or "",
        size=raw.get("Size"),
        seeders=raw.get("Seeders"),
        date=raw.get("PublishDate"),
        page=raw.get("Details"),
        link=raw.get("Link"),
        magnet=magnet,
        hash=info_hash.lower() if info_hash else None,
        category=raw.get("CategoryDesc"),
        is_tv=any(5000 <= c < 6000 for c in raw.get("Category") or []),
    )


def status(job: Job, offset: int, limit: int) -> dict:
    result = job.progress()
    result["hint"] = job.hint
    if job.finished is None:
        result["hint"] = job.hint or "Call job_status again with wait_seconds=40"
    elif job.error:
        result |= job.error.payload()
    elif isinstance(job.result, Search):
        releases = list(job.result.releases.values())
        page = releases[offset : offset + limit]
        result["result"] = {
            "total": len(releases),
            "offset": offset,
            "translated_titles": job.result.translated,
            "releases": [r.fact() for r in page],
        }
        if offset + limit < len(releases):
            result["result"]["next_offset"] = offset + limit
    else:
        result["result"] = job.result
    return result


async def details(services: Services, job: Job, wanted: dict[str, list[str]], full_text: bool) -> dict:
    picked = [
        (job_id, get_search(services, job_id).pick(release_id))
        for job_id, release_ids in wanted.items()
        for release_id in dict.fromkeys(release_ids)
    ]
    # The same release found twice: Sonarr remembers the episodes of its own one, so that one stays.
    unique: dict[str, tuple[str, Release]] = {}
    for job_id, release in sorted(picked, key=lambda p: p[1].source != "sonarr"):
        keys = [release.hash, facts.page_key(release.page) if release.page else None]
        if not any(key in unique for key in keys if key):
            unique |= dict.fromkeys([key for key in keys if key] or [f"{job_id} {release.id}"], (job_id, release))
    releases = list({id(release): (job_id, release) for job_id, release in unique.values()}.values())
    if len(releases) > MAX_DETAILS:
        raise ServiceError("Server", f"more than {MAX_DETAILS} releases at once", "Take them in parts: every answer has the table of all releases opened so far, name all the searches")
    job.update("reading_details", read=0, total=len(releases))
    read = 0

    async def one(job_id: str, release: Release) -> dict:
        nonlocal read
        files, description = await asyncio.gather(
            read_files(services, release), page_description(services, release.page, full_text)
        )
        read += 1
        job.update(read=read)
        answer = {**files, **description}
        found = row({**release.fact(), "page": release.page}, answer)
        found["video"] = answer.get("files_error") != NO_VIDEO
        get_search(services, job_id).rows[release.id] = found
        return {"job_id": job_id, "release_id": release.id, "title": release.title, **answer}

    found = await asyncio.gather(*(one(job_id, release) for job_id, release in releases))
    table, left_out = whole_table(services, list(wanted))
    order = {(r["job_id"], r["release_id"]): place for place, r in enumerate(table)}
    # Without a video there is nothing to put into the table.
    found.sort(key=lambda r: order.get((r["job_id"], r["release_id"]), len(order)))
    hint = "Show table as it is, every row and every column of it, and fill in Translation and Subtitles"
    if left_out:
        hint = (
            "Not finished: left_out are releases that look like this series and were not opened. Open those of this "
            "season too, then show the table of the last answer. " + hint
        )
    return {
        "table": table,
        "left_out": left_out[:MAX_LEFT_OUT],
        "left_out_total": len(left_out) or None,
        "releases": found,
        "hint": hint,
    }


def whole_table(services: Services, job_ids: list[str]) -> tuple[list[dict], list[dict]]:
    """All releases opened so far in these searches, sorted, and those of the same series that were not opened."""

    def keys(job_id: str, release: Release) -> set[str]:
        page = facts.page_key(release.page) if release.page else None
        return {key for key in (release.hash, page) if key} or {f"{job_id} {release.id}"}

    everything = [(job_id, found, r) for job_id in job_ids for found in [get_search(services, job_id)] for r in found.releases.values()]
    everything.sort(key=lambda item: item[2].source != "sonarr")
    seen: set[str] = set()
    rows = []
    for job_id, found, release in everything:
        if release.id in found.rows and not keys(job_id, release) & seen:
            seen |= keys(job_id, release)
            if found.rows[release.id]["video"]:
                rows.append((job_id, release, found.rows[release.id]))
    rows.sort(key=lambda item: item[2]["_order"])
    shown = without_empty([r["columns"] for _, _, r in rows])
    table = [
        {"job_id": job_id, "release_id": release.id, "columns": columns, "sound_inside": r["sound_inside"]}
        for (job_id, release, r), columns in zip(rows, shown, strict=True)
    ]
    left_out = []
    for job_id, found, release in everything:
        if not keys(job_id, release) & seen and looks_like(release.title, found.titles):
            seen |= keys(job_id, release)
            left_out.append({"job_id": job_id, "release_id": release.id, "title": release.title})
    return table, left_out


async def load_torrent(services: Services, release: Release) -> Torrent | None:
    """Fill release.torrent or release.magnet; None means there is only a magnet link."""
    if release.torrent is None and release.link:
        answer = await services.web.fetch(
            services.jackett.local_link(release.link), services.config.jackett_tracker_timeout
        )
        if isinstance(answer, str):
            release.magnet, release.link = answer, None
            release.hash = release.hash or magnet_hash(answer)
        elif answer.status != 200:
            raise ServiceError(
                "Tracker", f"did not give the .torrent, code {answer.status}", "Repeat later or choose another one"
            )
        else:
            try:
                torrent = parse_torrent(answer.content)
            except TorrentError as error:
                raise ServiceError("Tracker", str(error), "Choose another release") from error
            release.torrent = answer.content
            return torrent
    if release.torrent is not None:
        return parse_torrent(release.torrent)
    if release.magnet:
        return None
    raise ServiceError("Tracker", "the release has no download link", "Choose another release")


async def read_files(services: Services, release: Release) -> dict:
    try:
        torrent = await load_torrent(services, release)
    except ServiceError as error:
        return {"files": None, "files_error": error.reason}
    if torrent is None:
        return {
            "files": None,
            "files_error": "only a magnet link is available",
            "hint": "The files are unknown before the download. Take the episodes from the description or the title and mark them as not verified",
        }
    summary = torrent.summary()
    if not summary["files"]:
        return {
            **summary,
            "files": None,
            "files_error": NO_VIDEO,
            "hint": "Only tracks or subtitles without video: such a release gives no episodes by itself",
        }
    # Some trackers send no size with the search results.
    return {"size": human_size(sum(size for _, size in torrent.files)), **summary}


async def page_description(services: Services, address: str | None, full_text: bool) -> dict:
    if not address:
        return {"description_error": "the release has no page address"}
    try:
        timeout = services.config.jackett_tracker_timeout
        return {"description": await services.descriptions.read(address, timeout, full_text)}
    except ServiceError as error:
        # The owner can open what the server cannot.
        step = error.next_step
        if error.reason == LOGIN_ERROR and services.cookies.header(address):
            step = "The server has a cookie of this site, but it does not work or is out of date. " + step
        return {"description_error": error.reason, "next_step": step, "page": address}
