"""Run callbacks of the application so that none of their failures goes unnoticed."""

import asyncio
from collections.abc import Awaitable, Callable

from fastapi_websocket_pubsub.exceptions import CallbackCancelledError


async def run_callback(
    callback: Callable[..., Awaitable[object]], *args: object, **kwargs: object
) -> None:
    """Await a callback, which failed if it ends as cancelled on its own.

    Otherwise the task that runs it would end without an error. A callback ends that way when it
    awaits a task that was cancelled, for example.

    Raises:
        CallbackCancelledError: The callback ended as cancelled, but the current task did not.
        Exception: Whatever the callback raises.
    """
    try:
        await callback(*args, **kwargs)
    except asyncio.CancelledError as error:
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise
        msg = "The callback ended as cancelled"
        raise CallbackCancelledError(msg) from error
