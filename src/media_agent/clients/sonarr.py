"""Sonarr, through the generated sonarr-py client.

Reads take the raw JSON (`*_without_preload_content`), so an unexpected value from another
Sonarr version cannot break them. Writes go through the models of the library.
"""

import asyncio
import json
import logging
from typing import Any

import httpx
import sonarr
import urllib3
from pydantic import ValidationError

from ..compact import Redactor
from ..errors import ServiceError

log = logging.getLogger(__name__)
NAME = "Sonarr"
PAGE = 200


class SonarrClient:
    def __init__(self, url: str, api_key: str, redactor: Redactor):
        self._url = url
        self._redactor = redactor
        self._configured_key = bool(api_key)
        self._lock = asyncio.Lock()
        self._config = sonarr.Configuration(host=url)
        # No silent repeats: urllib3 would also repeat PUT and DELETE. No redirects: they would carry the key away.
        self._config.retries = False
        self._config.connection_pool_maxsize = 16
        self._api = sonarr.ApiClient(self._config)
        if api_key:
            self._set_key(api_key)

    def _set_key(self, key: str) -> None:
        self._redactor.add(key)
        self._config.api_key["X-Api-Key"] = key

    async def _ensure_key(self, rejected: str | None = None) -> None:
        """Without SONARR_API_KEY take the key Sonarr gives its own web page."""
        async with self._lock:
            if self._config.api_key.get("X-Api-Key") not in (None, rejected):
                return
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.get(f"{self._url}/initialize.json")
            except httpx.HTTPError as error:
                raise unavailable(error) from error
            try:
                key = response.json()["apiKey"] if response.status_code == 200 else None
            except (ValueError, KeyError, TypeError):
                key = None
            if not key:
                raise ServiceError(
                    NAME, "asks for a login and gave no API key", "Set SONARR_API_KEY in the settings of the server"
                )
            self._set_key(key)

    async def _call(
        self, api: str, method: str, *, read: bool = True, once: bool = False, timeout: float = 60, **kwargs: Any
    ) -> Any:
        """Call one library function. Only reads are repeated, at most twice, and with `once` they are not either."""
        attempts = 3 if read and not once else 1
        await self._ensure_key()
        for attempt in range(1, attempts + 1):
            key = self._config.api_key["X-Api-Key"]
            try:
                status, body = await asyncio.to_thread(self._request, api, method, timeout, kwargs)
                if status == 401 and not self._configured_key:
                    # Rejected before any work was done, so repeating is safe even for a write.
                    await self._ensure_key(rejected=key)
                    status, body = await asyncio.to_thread(self._request, api, method, timeout, kwargs)
            except (urllib3.exceptions.HTTPError, OSError, sonarr.ApiException) as error:
                if attempt == attempts:
                    raise unavailable(error, write=not read) from error
            else:
                if 300 <= status < 400:
                    raise ServiceError(
                        NAME,
                        f"sends to another address (code {status}), nothing was done",
                        "Check SONARR_URL: https instead of http, or the URL Base from the settings of Sonarr is missing",
                        status=status,
                    )
                if status < 400:
                    try:
                        return json.loads(body) if body else None
                    except ValueError as error:
                        raise ServiceError(
                            NAME, "answered with something that is not Sonarr", "Check SONARR_URL", status=status
                        ) from error
                if status < 500 or attempt == attempts:
                    raise ServiceError(NAME, explain(status, body), next_step(status), status=status)
            await asyncio.sleep(0.5 * attempt)

    def _request(self, api: str, method: str, timeout: float, kwargs: dict[str, Any]) -> tuple[int, bytes]:
        function = getattr(getattr(sonarr, api)(self._api), f"{method}_without_preload_content")
        response = function(_request_timeout=float(timeout), **kwargs)
        return response.status, response.data

    async def _pages(self, api: str, method: str, **kwargs: Any) -> list[dict]:
        """Every record: Sonarr returns ten by default, and repeats the last page past the end."""
        records: dict[int, dict] = {}
        page = 1
        while True:
            answer = await self._call(api, method, page=page, page_size=PAGE, **kwargs)
            records.update((record["id"], record) for record in answer["records"])
            if len(answer["records"]) < PAGE or page * PAGE >= answer["totalRecords"]:
                return list(records.values())
            page += 1

    # Reads

    async def status(self) -> dict:
        return await self._call("SystemApi", "get_system_status", timeout=15)

    async def series(self) -> list[dict]:
        return await self._call("SeriesApi", "list_series")

    async def series_by_id(self, series_id: int) -> dict:
        try:
            return await self._call("SeriesApi", "get_series_by_id", id=series_id)
        except ServiceError as error:
            if error.status == 404:
                error.reason = f"has no series with series_id={series_id} in the library"
                error.next_step = "Find series_id through series_overview"
            raise

    async def lookup(self, term: str) -> list[dict]:
        return await self._call("SeriesLookupApi", "list_series_lookup", term=term)

    async def episodes(self, series_id: int, season: int | None = None) -> list[dict]:
        extra = {} if season is None else {"season_number": season}
        found = await self._call("EpisodeApi", "list_episode", series_id=series_id, **extra)
        return sorted(found, key=lambda e: (e["seasonNumber"], e["episodeNumber"]))

    async def episode_files(self, series_id: int) -> list[dict]:
        return await self._call("EpisodeFileApi", "list_episode_file", series_id=series_id)

    async def series_history(self, series_id: int, season: int | None = None) -> list[dict]:
        extra = {} if season is None else {"season_number": season}
        return await self._call("HistoryApi", "list_history_series", series_id=series_id, **extra)

    async def download_history(self, download_id: str) -> list[dict]:
        return await self._pages("HistoryApi", "get_history", download_id=download_id.upper())

    async def queue(self) -> list[dict]:
        return await self._pages(
            "QueueApi", "get_queue", include_unknown_series_items=True, include_series=True, include_episode=True
        )

    async def releases(self, timeout: float, **target: int) -> list[dict]:
        """Interactive search. It may take many minutes, so it is never repeated."""
        return await self._call("ReleaseApi", "list_release", once=True, timeout=timeout, **target)

    async def manual_import(self, download_id: str) -> list[dict]:
        return await self._call(
            "ManualImportApi",
            "list_manual_import",
            timeout=300,
            download_id=download_id.upper(),
            filter_existing_files=False,
        )

    async def command(self, command_id: int) -> dict:
        return await self._call("CommandApi", "get_command_by_id", id=command_id)

    async def commands(self) -> list[dict]:
        """What Sonarr is doing now, has done lately and is going to do."""
        return await self._call("CommandApi", "list_command")

    async def wanted(self) -> list[dict]:
        """The page Wanted, Missing: aired and monitored episodes without a file."""
        return await self._pages("MissingApi", "get_wanted_missing", include_series=True, monitored=True)

    async def log_records(self, count: int) -> list[dict]:
        """The newest records of the page System, Events."""
        answer = await self._call(
            "LogApi", "get_log", page=1, page_size=count, sort_key="time", sort_direction="descending"
        )
        return answer.get("records") or []

    async def media_management(self) -> dict:
        return await self._call("MediaManagementConfigApi", "get_media_management_config")

    async def download_clients(self) -> list[dict]:
        return await self._call("DownloadClientApi", "list_download_client")

    async def quality_definitions(self) -> list[dict]:
        return await self._call("QualityDefinitionApi", "list_quality_definition")

    async def languages(self) -> list[dict]:
        return await self._call("LanguageApi", "list_language")

    async def root_folders(self) -> list[dict]:
        return await self._call("RootFolderApi", "list_root_folder")

    async def notifications(self) -> list[dict]:
        return await self._call("NotificationApi", "list_notification")

    async def tags(self) -> list[dict]:
        return await self._call("TagApi", "list_tag")

    async def indexer_schema(self) -> list[dict]:
        return await self._call("IndexerApi", "list_indexer_schema")

    # Writes: sent once

    async def grab(self, body: dict) -> dict:
        return await self._call(
            "ReleaseApi",
            "create_release",
            read=False,
            timeout=120,
            release_resource=sonarr.ReleaseResource.from_dict(body),
        )

    async def send_command(self, body: dict) -> dict:
        return await self._call(
            # A field that got lost would turn "this series" into "the whole library".
            "CommandApi", "create_command", read=False, command_resource=lossless(sonarr.CommandResource, body)
        )

    async def remove_queue_item(self, queue_id: int) -> None:
        # Every flag is explicit: removeFromClient is true by default and deletes the files.
        await self._call(
            "QueueApi",
            "delete_queue",
            read=False,
            id=queue_id,
            remove_from_client=False,
            blocklist=False,
            skip_redownload=True,
            change_category=False,
        )

    async def add_tag(self, label: str) -> dict:
        return await self._call("TagApi", "create_tag", read=False, tag_resource=sonarr.TagResource(label=label))

    async def remove_tag(self, tag_id: int) -> None:
        await self._call("TagApi", "delete_tag", read=False, id=tag_id)

    async def test_notification(self, body: dict, timeout: float) -> None:
        """The button Test of a connection: a custom script runs, and the answer comes when it has ended."""
        await self._call(
            "NotificationApi",
            "test_notification",
            read=False,
            timeout=timeout,
            notification_resource=lossless(sonarr.NotificationResource, body),
        )

    async def add_series(self, body: dict) -> dict:
        return await self._call(
            "SeriesApi", "create_series", read=False, timeout=120, series_resource=sonarr.SeriesResource.from_dict(body)
        )

    # Settings: the section name selects the library functions

    async def settings(self, section: str) -> list[dict]:
        api, name, _ = SECTIONS[section]
        return await self._call(api, f"list_{name}")

    async def setting(self, section: str, item_id: int) -> dict:
        # Not by id: Sonarr answers with code 500 when there is no such custom format.
        for item in await self.settings(section):
            if item["id"] == item_id:
                return item
        raise ServiceError(
            NAME,
            f"has no record with id={item_id} in the section {section}",
            "Read the section through sonarr_settings",
            status=404,
        )

    def check_setting(self, section: str, body: dict) -> None:
        """Whether the record can be written at all, so that a preview does not promise what will fail."""
        lossless(getattr(sonarr, SECTIONS[section][2]), body)

    async def update_setting(self, section: str, body: dict) -> dict:
        api, name, model = SECTIONS[section]
        # Indexer paths take a number, the other two take a string.
        item_id = body["id"] if section == "indexers" else str(body["id"])
        return await self._call(
            api,
            f"update_{name}",
            read=False,
            timeout=180,
            id=item_id,
            **{f"{name}_resource": lossless(getattr(sonarr, model), body)},
        )

    async def create_setting(self, section: str, body: dict) -> dict:
        api, name, model = SECTIONS[section]
        return await self._call(
            api,
            f"create_{name}",
            read=False,
            timeout=180,
            **{f"{name}_resource": lossless(getattr(sonarr, model), body)},
        )


SECTIONS = {
    "indexers": ("IndexerApi", "indexer", "IndexerResource"),
    "quality_profiles": ("QualityProfileApi", "quality_profile", "QualityProfileResource"),
    "custom_formats": ("CustomFormatApi", "custom_format", "CustomFormatResource"),
}


def lossless(model: Any, body: dict) -> Any:
    """Build a model and make sure it kept every field: a dropped one would be erased by PUT."""
    try:
        result = model.from_dict(body)
    except ValidationError as error:
        wrong = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()[:5])
        raise ServiceError(NAME, f"does not take such values: {wrong}", "Correct the values, nothing was sent") from error
    lost = missing(body, result.to_dict())
    if lost:
        raise ServiceError(
            NAME,
            "the library does not know the fields " + ", ".join(lost[:5]),
            "Change the setting in the web interface of Sonarr",
        )
    return result


def missing(source: Any, copy: Any, path: str = "") -> list[str]:
    if isinstance(source, dict):
        if not isinstance(copy, dict):
            return [path]
        return [
            name
            for key, value in source.items()
            if value is not None
            for name in (
                [f"{path}.{key}".strip(".")] if key not in copy else missing(value, copy[key], f"{path}.{key}")
            )
        ]
    if isinstance(source, list):
        if not isinstance(copy, list) or len(copy) != len(source):
            return [path.strip(".")]
        return [name for a, b in zip(source, copy, strict=True) for name in missing(a, b, path)]
    return []


def unavailable(error: Exception, write: bool = False) -> ServiceError:
    log.warning("Sonarr request failed: %s", error)
    timed_out = isinstance(error, (urllib3.exceptions.TimeoutError, httpx.TimeoutException))
    # For urllib3 a refused connection is also a kind of timeout.
    timed_out = timed_out and not isinstance(error, urllib3.exceptions.NewConnectionError)
    return ServiceError(
        NAME,
        "did not answer in time" if timed_out else "is unavailable",
        "The command may have been carried out, check the state first"
        if write
        else "Check that Sonarr is running and repeat",
    )


def explain(status: int, body: bytes) -> str:
    if status in (401, 403):
        return "did not accept the API key"
    try:
        data = json.loads(body)
    except ValueError:
        return f"answered with code {status}"
    if isinstance(data, list):
        text = "; ".join(str(item.get("errorMessage", item)) if isinstance(item, dict) else str(item) for item in data)
    elif isinstance(data, dict):
        text = str(data.get("message") or data.get("title") or "")
    else:
        text = str(data)
    return f"answered with code {status}: {text[:500]}" if text else f"answered with code {status}"


def next_step(status: int) -> str:
    if status in (401, 403):
        return "Check SONARR_API_KEY"
    if status == 400:
        return "Correct the parameters of the command"
    return "Check the state of Sonarr"
