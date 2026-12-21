from typing import TYPE_CHECKING, cast

from fastapi_websocket_rpc.logger import get_logger as rpc_get_logger

if TYPE_CHECKING:
    from logging import Logger


def get_logger(name: str) -> "Logger":
    """Use the host RPC logging configuration for the PubSub namespace."""
    return cast("Logger", rpc_get_logger(f"pubsub.{name}"))
