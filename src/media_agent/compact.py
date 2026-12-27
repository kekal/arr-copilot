"""Short answers without secrets."""

import json
import logging
import re
from typing import Any

# A null here is an answer in itself: the file list is unknown.
KEEP_NULL = {"files"}
# And an empty list here says that nothing was found.
KEEP_EMPTY = {"releases", "downloads", "items", "library", "wanted", "lines"}
SECRET_PARAMS = re.compile(r"(?i)\b(jackett_apikey|apikey|api_key|passkey)=[^&\s\"'<>]+")


def clean(value: Any) -> Any:
    """Drop nulls and empty strings, lists and objects; keep zeros and false."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            item = clean(item)
            if item is None and key in KEEP_NULL:
                result[key] = None
            elif item == [] and key in KEEP_EMPTY:
                result[key] = []
            elif item is not None and item != "" and item != [] and item != {}:
                result[key] = item
        return result
    if isinstance(value, (list, tuple)):
        return [clean(item) for item in value]
    return value


class Redactor:
    """Removes known keys and passwords from every text that leaves the server."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()

    def add(self, *secrets: str | None) -> None:
        # Very short values would also hit ordinary words.
        self._secrets.update(s for s in secrets if s and len(s) >= 6)

    def text(self, value: str) -> str:
        for secret in self._secrets:
            value = value.replace(secret, "***")
        return SECRET_PARAMS.sub(r"\1=***", value)

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {key: self.value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.value(item) for item in value]
        return value

    def dumps(self, value: Any) -> str:
        return json.dumps(self.value(clean(value)), ensure_ascii=False, separators=(",", ":"))


class RedactingFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.text(super().format(record))


def human_size(size: int | None) -> str | None:
    if not size:
        return None
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit in ("B", "KB") else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def plural(number: int, word: str) -> str:
    return f"{number} {word}" if number == 1 else f"{number} {word}s"


def human_time(seconds: float) -> str:
    seconds = int(seconds)
    return plural(seconds, "second") if seconds < 60 else plural(seconds // 60, "minute")
