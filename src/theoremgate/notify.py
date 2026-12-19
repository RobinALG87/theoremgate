"""Optional outbound notifications. Delivery never affects a stored transaction."""

from __future__ import annotations

import logging
from typing import Any, Callable

import httpx

from .dispatch import BoundedDispatcher

logger = logging.getLogger(__name__)
_MAX_SENT = 1000
_DEFAULT_MAX_WORKERS = 4
_DEFAULT_MAX_PENDING = 64

MESSAGES = {
    "created": "New task {id}: {title} [{repository}] {tags}",
    "submitted": "Task {id} submitted for verification by {claimed_by}: {title}",
    "ready_for_review": "Task {id} passed independent verification and is ready for review: {title}",
    "blocked": "Task {id} is blocked (verification failed or changes requested): {title}",
    "approved": "Task {id} approved by {review_actor}: {title}. Approval is not release authorisation.",
    "released": "Task {id} was released back to open (stuck claim cleared): {title}",
}


def render(event: str, task: dict[str, Any]) -> str | None:
    template = MESSAGES.get(event)
    if template is None:
        return None
    review = task.get("review") or {}
    text = template.format(
        id=task.get("id", "?"),
        title=str(task.get("title", ""))[:160],
        repository=task.get("repository", ""),
        tags=" ".join(f"#{t}" for t in task.get("tags", []))[:200],
        claimed_by=task.get("claimed_by") or "unknown",
        review_actor=review.get("actor") or "reviewer",
    )
    return text.replace("<", "").replace(">", "")[:1000]


class Notifier:
    """Posts short plain-text state changes to a Slack incoming webhook."""

    def __init__(
        self,
        webhook_url: str | None,
        poster: Callable | None = None,
        *,
        max_workers: int = _DEFAULT_MAX_WORKERS,
        max_pending: int = _DEFAULT_MAX_PENDING,
    ):
        self.webhook_url = webhook_url
        self._post = poster or self._http_post
        self.sent: list[str] = []
        self._dispatcher = BoundedDispatcher(
            "Slack notification", "theoremgate-slack", max_workers, max_pending, logger
        )

    @property
    def closed(self) -> bool:
        return self._dispatcher.closed

    def close(self) -> None:
        self._dispatcher.close()

    def _http_post(self, text: str) -> None:
        if self.webhook_url is None:
            return
        with httpx.Client(timeout=5.0, follow_redirects=False) as client:
            response = client.post(self.webhook_url, json={"text": text})
            response.raise_for_status()

    def emit(self, event: str, task: dict[str, Any]) -> None:
        if not self.webhook_url:
            return
        text = render(event, task)
        if text is None:
            return
        self.sent.append(text)
        if len(self.sent) > _MAX_SENT:
            del self.sent[:-_MAX_SENT]
        self._dispatcher.submit(lambda: self._post(text))
