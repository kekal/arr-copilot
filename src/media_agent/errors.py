"""The one error type a tool shows to the agent."""

from typing import Any


class ServiceError(Exception):
    """A failure with the service it came from, a readable reason and the next step."""

    def __init__(self, service: str, reason: str, next_step: str = "", *, status: int | None = None, **details: Any):
        super().__init__(f"{service}: {reason}")
        self.service = service
        self.reason = reason
        self.next_step = next_step
        self.status = status
        self.details = details

    def payload(self) -> dict[str, Any]:
        return {"error": self.reason, "service": self.service, "next_step": self.next_step, **self.details}
