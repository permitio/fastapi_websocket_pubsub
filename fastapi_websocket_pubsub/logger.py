from pathlib import Path
from traceback import walk_tb
from typing import TYPE_CHECKING, cast

from fastapi_websocket_rpc.logger import get_logger as rpc_get_logger

if TYPE_CHECKING:
    from logging import Logger

# They wrap the callbacks of the application.
_WRAPPERS = {"fastapi_websocket_pubsub", "fastapi_websocket_rpc"}


def get_logger(name: str) -> "Logger":
    """Use the host RPC logging configuration for the PubSub namespace."""
    return cast("Logger", rpc_get_logger(f"pubsub.{name}"))


def describe_error(error: BaseException, callback: object) -> str:
    """Tell what failed and where: the type of the error and the line.

    Args:
        error: Its place is the first line of the application that it passed.
        callback: Named when there is no such line, as for one that takes other arguments.
    """
    description = f"({type(error).__name__})"
    # run_callback raises its own error for a callback that ended as cancelled.
    for failure in (error, error.__cause__):
        for frame, line in walk_tb(failure.__traceback__ if failure else None):
            path = Path(frame.f_code.co_filename)
            if path.parent.name not in _WRAPPERS:
                return f"{description} at {path.parent.name}/{path.name}:{line}"
    return f"{description} in {getattr(callback, '__qualname__', type(callback).__name__)}"


def describe_outage(error: BaseException) -> str:
    """Tell why the broker cannot be used: the types of the errors and their number."""
    root = error
    while root.__cause__ is not None:
        root = root.__cause__
    reason = type(error).__name__
    if root is not error:
        reason += f" from {type(root).__name__}"
    if isinstance(root, OSError) and root.errno is not None:
        reason += f", errno {root.errno}"
    return f"({reason})"
