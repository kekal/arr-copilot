"""The last records of the own log, kept in memory for the tool `logs`."""

import logging
from collections import deque
from datetime import datetime

from .compact import Redactor

KEPT = 2000


class Journal(logging.Handler):
    def __init__(self, redactor: Redactor):
        # Debug records would push out everything useful within minutes.
        super().__init__(logging.INFO)
        # The time and the level are fields of their own; a traceback stays in the message.
        self._plain = logging.Formatter("%(message)s")
        self._redactor = redactor
        self.records: deque[dict] = deque(maxlen=KEPT)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(
                {
                    "time": datetime.fromtimestamp(record.created).astimezone(),
                    "level": record.levelname,
                    "from": record.name.removeprefix("media_agent.").replace("__main__", "main"),
                    "message": self._redactor.log_text(self._plain.format(record)),
                }
            )
        except Exception:  # noqa: BLE001 - a broken record must not break the command that wrote it
            self.handleError(record)
