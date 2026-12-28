"""Cookies of the person for sites that show a page only after a login."""

import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from .compact import Redactor
from .errors import ServiceError

log = logging.getLogger(__name__)
PAIR = re.compile(r"[!#$%&'*+.^_`|~\w-]+=[\x21-\x3a\x3c-\x7e ]*", re.ASCII)


def site_of(address: str) -> str:
    """"site.example" and "https://site.example/page?id=1" are the same site: scheme, name and port."""
    parts = urlsplit(address if "://" in address else f"https://{address}")
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    default = {"http": 80, "https": 443}[parts.scheme]
    return f"{parts.scheme}://{parts.hostname.lower()}" + (f":{port}" if port and port != default else "")


class Cookies:
    """Each cookie goes only to the site it was given for. The file survives a restart, the log never sees them."""

    def __init__(self, redactor: Redactor, path: Path | None = None):
        self._redactor = redactor
        self._path = path
        self._known: dict[str, str] = {}
        try:
            if path and path.exists():
                self._known = {str(k): str(v) for k, v in json.loads(path.read_text("utf-8")).items()}
        except (OSError, ValueError, AttributeError) as error:
            log.warning("The cookies of sites could not be read: %s", type(error).__name__)
        for cookie in self._known.values():
            self._hide(cookie)

    def header(self, url: str) -> dict[str, str]:
        cookie = self._known.get(site_of(url))
        return {"Cookie": cookie} if cookie else {}

    def put(self, address: str, cookie: str) -> tuple[str, bool]:
        """Keep the cookie, or forget it if it is empty. Returns the site and whether this survives a restart."""
        site = site_of(address.strip())
        if not site:
            raise ServiceError("Server", "this is not an address of a site", "Pass the address of the release page")
        cookie = re.sub(r"(?i)^cookie:\s*", "", cookie.strip()).strip("; ")
        self._hide(cookie)
        if cookie and not all(PAIR.fullmatch(part.strip()) for part in cookie.split(";")):
            raise ServiceError(
                "Server", "this is not a cookie", "The value looks like name=value; name2=value2, all of it in one line"
            )
        if cookie:
            self._known[site] = cookie
        else:
            self._known.pop(site, None)
        return site, self._save()

    def _hide(self, cookie: str) -> None:
        # Short values are numbers and flags, hiding them would spoil ordinary texts.
        values = [part.partition("=")[2].strip() for part in cookie.split(";")]
        self._redactor.add(*(v for v in [cookie, *values] if len(v) >= 12))

    def _save(self) -> bool:
        if not self._path:
            return False
        fresh = self._path.with_suffix(".new")
        try:
            fresh.unlink(missing_ok=True)
            with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as file:
                json.dump(self._known, file)
            fresh.replace(self._path)
            return True
        except OSError as error:
            log.warning("The cookies of sites could not be written: %s", type(error).__name__)
            return False
