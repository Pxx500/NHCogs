from __future__ import annotations

import asyncio

from NHCogs.messages import message as discord_text


def task_health_issue(
    task: asyncio.Task[object] | None,
    label: str,
) -> str | None:
    if task is None:
        return discord_text('nhmisc.runtime_health.was_not_created', label=label)
    if not task.done():
        return None
    if task.cancelled():
        return discord_text('nhmisc.runtime_health.was_cancelled', label=label)
    error = task.exception()
    if error is None:
        return discord_text('nhmisc.runtime_health.stopped_unexpectedly', label=label)
    return discord_text('nhmisc.runtime_health.failed_with', label=label, name=type(error).__name__, error=error)
