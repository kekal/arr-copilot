"""Settings from environment variables."""

import ipaddress
import os
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

LOCAL_NAMES = (".local", ".lan", ".home", ".internal", ".home.arpa")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    mcp_token: str
    # Names from outside the local network; its own addresses are always accepted.
    allowed_hosts: tuple[str, ...]
    sonarr_url: str
    jackett_url: str
    jackett_url_for_sonarr: str
    qbittorrent_url: str
    qbittorrent_username: str
    qbittorrent_password: str
    # Empty = the server asks the service itself, see the clients.
    sonarr_api_key: str = ""
    jackett_api_key: str = ""
    sonarr_category: str = ""
    # Empty = pages behind a challenge stay unread.
    flaresolverr_url: str = ""
    sonarr_search_timeout: float = 1800
    jackett_tracker_timeout: float = 120
    # Clients drop a call after about a minute. A longer command goes on in the background; only the stand changes this.
    command_wait: float = 37
    # Public guides to titles; empty turns a guide off.
    shikimori_url: str = ""
    wikidata_url: str = ""
    guide_pause: float = 5
    plex_url: str = "https://watch.plex.tv"
    # Folders of videos under the same paths as in Sonarr; empty = no pictures of frames.
    media_folders: tuple[str, ...] = ()
    # Sites in the local network whose pages and files may be opened, scheme, name and port. Usually there are none.
    internal_sites: tuple[str, ...] = ()
    # A folder that survives a restart, for the cookies of sites and the Russian titles; empty = only in memory.
    state_folder: str = ""
    log_level: str = "INFO"
    port: int = 8765

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Config":
        def text(name: str, default: str = "") -> str:
            return (env.get(name) or "").strip() or default

        def seconds(name: str, default: float) -> float:
            try:
                value = float(text(name, str(default)))
            except ValueError:
                raise ConfigError(f"{name}: a number of seconds is needed") from None
            if value <= 0:
                raise ConfigError(f"{name}: the number of seconds must be greater than zero")
            return value

        required = (
            "MCP_TOKEN",
            "SONARR_URL",
            "JACKETT_URL",
            "QBITTORRENT_URL",
            "QBITTORRENT_USERNAME",
            "QBITTORRENT_PASSWORD",
        )
        missing = [name for name in required if not text(name)]
        if missing:
            raise ConfigError("Variables are not set: " + ", ".join(missing))
        urls = {name: text(name).rstrip("/") for name in ("SONARR_URL", "JACKETT_URL", "QBITTORRENT_URL")}
        urls["JACKETT_URL_FOR_SONARR"] = text("JACKETT_URL_FOR_SONARR", urls["JACKETT_URL"]).rstrip("/")
        if text("FLARESOLVERR_URL"):
            urls["FLARESOLVERR_URL"] = text("FLARESOLVERR_URL").rstrip("/")
        sites = tuple(filter(None, (site.strip() for site in text("INTERNAL_SITES").split(","))))
        for name, url in [*urls.items(), *(("INTERNAL_SITES", site) for site in sites)]:
            if not url.startswith(("http://", "https://")):
                raise ConfigError(f"{name}: the address must begin with http:// or https://")
        guides = text("TITLE_GUIDES", "on").lower() not in ("off", "no", "false", "0")
        level = text("LOG_LEVEL", "INFO").upper()
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ConfigError("LOG_LEVEL: allowed are DEBUG, INFO, WARNING, ERROR, CRITICAL")
        return cls(
            mcp_token=text("MCP_TOKEN"),
            allowed_hosts=tuple(filter(None, map(host_name, text("ALLOWED_HOSTS").split(",")))),
            sonarr_url=urls["SONARR_URL"],
            jackett_url=urls["JACKETT_URL"],
            jackett_url_for_sonarr=urls["JACKETT_URL_FOR_SONARR"],
            qbittorrent_url=urls["QBITTORRENT_URL"],
            qbittorrent_username=text("QBITTORRENT_USERNAME"),
            qbittorrent_password=text("QBITTORRENT_PASSWORD"),
            sonarr_api_key=text("SONARR_API_KEY"),
            jackett_api_key=text("JACKETT_API_KEY"),
            flaresolverr_url=urls.get("FLARESOLVERR_URL", ""),
            sonarr_category=text("SONARR_CATEGORY"),
            sonarr_search_timeout=seconds("SONARR_SEARCH_TIMEOUT", 1800),
            jackett_tracker_timeout=seconds("JACKETT_TRACKER_TIMEOUT", 120),
            command_wait=seconds("COMMAND_WAIT", 37),
            guide_pause=seconds("GUIDE_PAUSE", 5),
            shikimori_url=text("SHIKIMORI_URL", "https://shikimori.io") if guides else "",
            wikidata_url=text("WIKIDATA_URL", "https://www.wikidata.org") if guides else "",
            internal_sites=sites,
            plex_url=text("PLEX_URL", "https://watch.plex.tv"),
            media_folders=tuple(filter(None, (folder.strip() for folder in text("MEDIA_FOLDERS").split(",")))),
            state_folder=text("STATE_FOLDER"),
            log_level=level,
        )


def host_name(value: str) -> str:
    """The name without a scheme and a port, in lower case: "NAS.local:8765" gives "nas.local"."""
    value = value.strip()
    try:
        return (urlsplit(value if "://" in value else f"//{value}").hostname or "").rstrip(".")
    except ValueError:
        return ""


def is_local(host: str) -> bool:
    """Whether the server was opened by an address of the local network.

    A web page that sends the browser here through a name of its own (DNS rebinding) keeps that name in the request.
    """
    name = host_name(host)
    try:
        return not ipaddress.ip_address(name).is_global
    except ValueError:
        return bool(name) and ("." not in name or name.endswith(LOCAL_NAMES))
