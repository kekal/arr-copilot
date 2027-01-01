"""sonarr_settings, update_sonarr_settings."""

import copy
import hashlib
import json
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import CallToolResult, ToolAnnotations
from pydantic import Field

from .. import instructions
from ..errors import ServiceError
from ..services import Services
from .search import READ

Section = Literal["indexers", "quality_profiles", "custom_formats", "jackett_trackers"]
Changes = dict[str, Any]
MASK = "********"
TORZNAB_PATH = "/api/v2.0/indexers/{}/results/torznab"

EDITABLE = {
    "indexers": {
        "name", "priority", "enableRss", "enableAutomaticSearch", "enableInteractiveSearch",
        "seasonSearchMaximumSingleEpisodeAge", "downloadClientId", "tags", "fields",
    },
    "quality_profiles": {
        "name", "upgradeAllowed", "cutoff", "items", "minFormatScore", "cutoffFormatScore", "minUpgradeFormatScore",
        "formatItems",
    },
    "custom_formats": {"name", "includeCustomFormatWhenRenaming", "specifications"},
}  # fmt: skip


def register(mcp: MCPServer, services: Services) -> None:
    def tool(name: str, annotations: ToolAnnotations):
        return mcp.tool(name, description=instructions.TOOLS[name], annotations=annotations, structured_output=False)

    @tool("sonarr_settings", READ)
    async def sonarr_settings(
        ctx: Context,
        section: Annotated[Section, Field(description="What to show")],
        id: Annotated[int | None, Field(description="Show one record with all fields")] = None,
    ) -> CallToolResult:
        return await services.run(ctx, "sonarr_settings", lambda job: read(services, section, id))

    @tool("update_sonarr_settings", ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False))
    async def update_sonarr_settings(
        ctx: Context,
        section: Annotated[Literal["indexers", "quality_profiles", "custom_formats"], Field(description="What to change")],
        changes: Annotated[
            Changes,
            Field(
                description=(
                    "Only the fields to change, named as in sonarr_settings with id. indexers: priority, name, fields "
                    '{"name": value}. quality_profiles: formatItems {"name of the format": score}, the whole items. '
                    "custom_formats: name, the whole specifications, for example "
                    '[{"name": "studio", "implementation": "ReleaseTitleSpecification", "fields": {"value": "regular '
                    'expression for the title of a release"}}]. A new indexer: '
                    '{"jackett_tracker": "id of the tracker", "name": "...", "priority": 25}'
                )
            ),
        ],
        id: Annotated[int | None, Field(description="The record. Without id an indexer or a format is created")] = None,
        apply: Annotated[bool, Field(description="false: only show the difference")] = False,
        revision: Annotated[str | None, Field(description="From the answer with apply=false")] = None,
    ) -> CallToolResult:
        return await services.run(
            ctx, "update_sonarr_settings", lambda job: update(services, section, changes, id, apply, revision)
        )


async def read(services: Services, section: str, item_id: int | None) -> dict:
    if section == "jackett_trackers":
        return {"section": section, "items": await jackett_trackers(services)}
    if item_id is not None:
        return {"section": section, "item": view(section, await services.sonarr.setting(section, item_id))}
    items = await services.sonarr.settings(section)
    return {
        "section": section,
        "items": [brief(section, item) for item in items],
        "hint": "All fields of a record: sonarr_settings with id",
    }


async def jackett_trackers(services: Services) -> list[dict]:
    connected: dict[str, int] = {}
    for indexer in await services.sonarr.settings("indexers"):
        address = str(field_values(indexer).get("baseUrl") or "")
        if "/api/v2.0/indexers/" in address:
            connected[address.split("/api/v2.0/indexers/")[1].split("/")[0]] = indexer["id"]
    return [
        {**tracker, "in_sonarr": tracker["id"] in connected, "indexer_id": connected.get(tracker["id"])}
        for tracker in await services.jackett.trackers()
    ]


def field_values(item: dict) -> dict[str, Any]:
    return {f["name"]: f.get("value") for f in item.get("fields") or []}


def view(section: str, item: dict) -> dict:
    """The editable fields under the names that `changes` accepts."""
    result = {"id": item["id"], **{key: item[key] for key in item if key in EDITABLE[section]}}
    if section == "indexers":
        result["implementation"] = item.get("implementation")
        result["fields"] = field_values(item)
    if section == "quality_profiles":
        result["formatItems"] = {f["name"]: f["score"] for f in item.get("formatItems") or []}
    if section == "custom_formats":
        result["specifications"] = [
            {**{k: s.get(k) for k in ("name", "implementation", "negate", "required")}, "fields": field_values(s)}
            for s in item.get("specifications") or []
        ]
    return result


def brief(section: str, item: dict) -> dict:
    if section == "indexers":
        keys = (
            "id",
            "name",
            "implementation",
            "priority",
            "enableRss",
            "enableAutomaticSearch",
            "enableInteractiveSearch",
        )
        return {key: item.get(key) for key in keys}
    if section == "quality_profiles":
        allowed, names = [], {}
        for entry in item["items"]:
            entry_id = entry.get("id") or (entry.get("quality") or {}).get("id")
            names[entry_id] = entry.get("name") or (entry.get("quality") or {}).get("name")
            if entry.get("allowed"):
                allowed.append(names[entry_id])
        return {
            "id": item["id"],
            "name": item["name"],
            "upgradeAllowed": item.get("upgradeAllowed"),
            "cutoff": names.get(item.get("cutoff")),
            "allowed_worst_to_best": allowed,
            "minFormatScore": item.get("minFormatScore"),
            "formatItems": {f["name"]: f["score"] for f in item.get("formatItems") or [] if f["score"]},
        }
    return {
        "id": item["id"],
        "name": item["name"],
        "conditions": [s.get("name") for s in item.get("specifications") or []],
    }


async def update(
    services: Services, section: str, changes: Changes, item_id: int | None, apply: bool, revision: str | None
) -> dict:
    if not changes:
        raise ServiceError("Server", "changes is empty", "Give the fields to change")
    sonarr = services.sonarr
    if item_id is not None:
        current = await sonarr.setting(section, item_id)
        proposed = merge(section, current, changes)
        before, after = view(section, current), view(section, proposed)
        actual = checksum([current, changes])
    else:
        existing = await sonarr.settings(section)
        proposed = await new_item(services, section, changes, existing)
        before, after = {}, view(section, {**proposed, "id": 0})
        after.pop("id")
        actual = checksum([existing, changes])
    changed = difference(before, after)
    if not changed:
        return {"status": "no_changes", "hint": "The values are already like this"}
    sonarr.check_setting(section, proposed)
    if apply and revision != actual:
        raise ServiceError(
            "Server",
            "the settings or changes have changed, nothing was written"
            if revision
            else "revision from the answer with apply=false is needed",
            "Show the person the new difference and repeat with the new revision",
            revision=actual,
            changes=changed,
        )
    if not apply:
        return {
            "status": "preview",
            "changes": changed,
            "revision": actual,
            "hint": "Nothing was written. Show the difference to the person, after the agreement repeat with apply=true and this revision",
        }
    if item_id is not None:
        await sonarr.update_setting(section, proposed)
        hint = "The old values are in changes under the name old, keep them in the conversation"
    else:
        item_id = (await sonarr.create_setting(section, proposed))["id"]
        hint = "A new record was created. Only the person can delete it, in Sonarr"
    return {
        "status": "applied",
        "id": item_id,
        "changes": changed,
        "hint": hint,
    }


def checksum(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def difference(old: Any, new: Any, path: str = "") -> list[dict]:
    if isinstance(old, dict) and isinstance(new, dict):
        return [
            change
            for key in dict.fromkeys([*old, *new])
            for change in difference(old.get(key), new.get(key), f"{path}.{key}".strip("."))
        ]
    return [] if old == new else [{"field": path, "old": old, "new": new}]


def check_names(allowed: set[str], changes: Changes) -> None:
    unknown = sorted(set(changes) - allowed)
    if unknown:
        raise ServiceError(
            "Server", f"unknown fields: {', '.join(unknown)}", "Choose fields from the list", options=sorted(allowed)
        )


def set_fields(item: dict, values: Any) -> None:
    if not isinstance(values, dict):
        raise ServiceError("Server", "fields must be an object", 'Pass {"name": value}')
    known = {f["name"]: f for f in item.get("fields") or []}
    check_names(set(known), values)

    def hidden(field: dict) -> bool:
        return field.get("privacy") in ("apiKey", "password") or field.get("value") == MASK

    moved = "baseUrl" in values and values["baseUrl"] != (known["baseUrl"].get("value"))
    if moved and any(hidden(f) and f.get("value") for f in known.values()):
        # Sonarr puts the kept key back and tries the new address at once, so the key would go there.
        raise ServiceError(
            "Server",
            "the address of an indexer with a key is changed only by the owner: the key would be sent to the new address",
            "Change it in the web interface of Sonarr",
        )
    for name, value in values.items():
        if hidden(known[name]):
            raise ServiceError(
                "Server",
                f"the field {name} is hidden, the owner changes it",
                "Change it in the web interface of Sonarr",
            )
        known[name]["value"] = value


def merge(section: str, current: dict, changes: Changes) -> dict:
    """The whole record with the changes applied: a partial PUT would erase the rest."""
    check_names(EDITABLE[section], changes)
    result = copy.deepcopy(current)
    for key, value in changes.items():
        if key == "fields":
            set_fields(result, value)
        elif key == "formatItems":
            if not isinstance(value, dict):
                raise ServiceError("Server", "formatItems must be an object", 'Pass {"name of the format": score}')
            scores = {f["name"]: f for f in result["formatItems"]}
            if unknown := sorted(set(value) - set(scores)):
                raise ServiceError(
                    "Sonarr",
                    f"has no custom formats: {', '.join(unknown)}",
                    "First create the format in the section custom_formats, then give it a score",
                    options=sorted(scores),
                )
            for name, score in value.items():
                scores[name]["score"] = score
        elif key == "specifications":
            result[key] = [specification(s, current.get(key) or []) for s in value]
        else:
            result[key] = value
    return result


def specification(short: dict, existing: list[dict]) -> dict:
    """Back from the short form of `view` to the form of Sonarr."""
    if not isinstance(short, dict) or not short.get("name") or not short.get("implementation"):
        raise ServiceError(
            "Server",
            "a specification must have name and implementation",
            'For example {"name": "x265", "implementation": "ReleaseTitleSpecification", "fields": {"value": "x265"}}',
        )
    base = next(
        (s for s in existing if (s["name"], s["implementation"]) == (short["name"], short["implementation"])),
        {"name": short["name"], "implementation": short["implementation"]},
    )
    fields = short.get("fields") or {}
    if not isinstance(fields, dict):
        raise ServiceError("Server", "fields of a specification must be an object", 'Pass {"name": value}')
    # What is not named stays as it was.
    result = copy.deepcopy(base)
    for mark in ("negate", "required"):
        result[mark] = bool(short.get(mark, base.get(mark)))
    values = {f["name"]: f.get("value") for f in base.get("fields") or []} | fields
    result["fields"] = [{"name": name, "value": value} for name, value in values.items()]
    return result


async def new_item(services: Services, section: str, changes: Changes, existing: list[dict]) -> dict:
    if section == "custom_formats":
        if not changes.get("name") or not changes.get("specifications"):
            raise ServiceError("Server", "a new format needs name and specifications", "Pass both fields")
        return merge(section, {"includeCustomFormatWhenRenaming": False, "specifications": []}, changes)
    if section != "indexers":
        raise ServiceError("Server", "only an indexer or a custom format can be created", "Pass the id of the record")
    tracker_id = changes.get("jackett_tracker")
    tracker = next((t for t in await jackett_trackers(services) if t["id"] == tracker_id), None)
    if tracker is None:
        raise ServiceError(
            "Jackett",
            "a new indexer needs jackett_tracker from those set up in Jackett",
            "Read the section jackett_trackers",
        )
    if tracker["in_sonarr"]:
        raise ServiceError(
            "Sonarr",
            f"the tracker is already connected, indexer {tracker['indexer_id']}",
            "Change the existing record by its id",
        )
    template = next(s for s in await services.sonarr.indexer_schema() if s["implementation"] == "Torznab")
    template = {key: value for key, value in template.items() if key not in ("id", "presets")}
    categories = await services.jackett.categories(tracker_id)
    values = {
        "baseUrl": services.config.jackett_url_for_sonarr + TORZNAB_PATH.format(tracker_id),
        "apiPath": "/api",
        "apiKey": await services.jackett.api_key(),
        # Every category of the tracker, in both fields: none is chosen here.
        "categories": categories,
        "animeCategories": categories,
    }
    for item in template["fields"]:
        if item["name"] in values:
            item["value"] = values[item["name"]]
    template |= {
        "name": tracker["name"],
        "enableRss": True,
        "enableAutomaticSearch": True,
        "enableInteractiveSearch": True,
    }
    return merge(section, template, {key: value for key, value in changes.items() if key != "jackett_tracker"})
