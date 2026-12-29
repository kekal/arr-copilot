"""Public guides to titles: Shikimori for anime, Wikidata for everything. Only hints, so a failure is never an error.

These sites are free and owe us nothing: every question is asked once, with a pause, and a refusal is respected.
"""

import asyncio
import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)
TIMEOUT = 8
TVDB_ID = "P4835"
REMEMBERED = 7 * 24 * 3600
SILENCE = 600


class Site:
    """One guide: requests go one by one with a pause, answers are remembered, after a refusal it is left alone."""

    def __init__(self, url: str, pause: float):
        self.url = url
        self._pause = pause
        self._lock = asyncio.Lock()
        self._free_at = 0.0
        self._answers: dict[tuple, tuple[float, Any]] = {}

    async def get(self, client: httpx.AsyncClient, path: str, **params: Any) -> Any:
        """The answer, or None when the guide is off, silent or broken."""
        if not self.url:
            return None
        key = (path, *sorted(params.items()))
        # Under the lock two searches for one title cost one request.
        async with self._lock:
            now = time.monotonic()
            asked, answer = self._answers.get(key, (0.0, None))
            if key in self._answers and now - asked < REMEMBERED:
                return answer
            wait = self._free_at - now
            if wait > self._pause:
                return None
            await asyncio.sleep(max(wait, 0))
            try:
                response = await client.get(f"{self.url}{path}", params=params)
                response.raise_for_status()
                answer = response.json()
                if isinstance(answer, dict) and "error" in answer:
                    # Wikidata reports its errors with code 200.
                    raise ValueError("an error instead of an answer")
                self._free_at = time.monotonic() + self._pause
            except (httpx.HTTPError, ValueError) as error:
                log.warning(
                    "%s did not answer (%s), it will not be asked for ten minutes", self.url, type(error).__name__
                )
                self._free_at = time.monotonic() + SILENCE
                return None
            if len(self._answers) > 1000:
                self._answers.clear()
            self._answers[key] = (time.monotonic(), answer)
            return answer


class Guides:
    def __init__(self, shikimori: str, wikidata: str, pause: float = 5):
        self._shikimori = Site(shikimori, pause)
        self._wikidata = Site(wikidata, pause)
        self._client = httpx.AsyncClient(timeout=TIMEOUT, headers={"User-Agent": "media-agent/1.0"})

    async def close(self) -> None:
        await self._client.aclose()

    async def anime(self, title: str) -> list[dict]:
        """Anime found by a title in any language: the original name and the Russian one."""
        found = await self._shikimori.get(self._client, "/api/animes", search=title.casefold(), limit=10)
        return [
            {"original": item["name"], "translated": item["russian"]}
            for item in (found if isinstance(found, list) else [])
            if isinstance(item, dict) and item.get("name") and item.get("russian")
        ]

    async def by_tvdb_id(self, tvdb_id: int) -> list[str]:
        """Russian names of the series with this TVDB id."""
        found = await self._entities(f"haswbstatement:{TVDB_ID}={int(tvdb_id)}")
        return list(dict.fromkeys(name for item in found for name in item["translated"]))

    async def series(self, title: str) -> list[dict]:
        """Series found by a title in any language: TVDB id, English name and Russian names."""
        return [item for item in await self._entities(f"{title} haswbstatement:{TVDB_ID}") if item["tvdb_id"]]

    async def _entities(self, search: str) -> list[dict]:
        found = await self._wikidata.get(
            self._client, "/w/api.php", action="query", list="search", srsearch=search, srlimit=5, format="json"
        )
        try:
            ids = [item["title"] for item in found["query"]["search"]]
            if not ids:
                return []
            answer = await self._wikidata.get(
                self._client,
                "/w/api.php",
                action="wbgetentities",
                ids="|".join(ids),
                props="labels|aliases|claims",
                languages="ru|en",
                format="json",
            )
            return [_entity(answer["entities"][item]) for item in ids]
        except (KeyError, TypeError, ValueError, IndexError):
            return []


def _value(claim: dict) -> str:
    """Some claims say "unknown value" and have no data."""
    return str(((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value") or "")


def _entity(raw: dict) -> dict:
    labels, aliases = raw.get("labels") or {}, raw.get("aliases") or {}
    claims = (raw.get("claims") or {}).get(TVDB_ID) or []
    return {
        "tvdb_id": next((int(v) for c in claims if (v := _value(c)) and v.isdigit()), None),
        "original": (labels.get("en") or {}).get("value"),
        "translated": [item["value"] for item in [labels.get("ru"), *(aliases.get("ru") or [])] if item],
    }
