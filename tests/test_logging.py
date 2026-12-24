import sys
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
from fastapi_websocket_rpc.logger import LoggingModes, logging_config

from fastapi_websocket_pubsub import EventNotifier

if TYPE_CHECKING:
    from collections.abc import Generator

    from fastapi_websocket_pubsub import Subscription


@pytest.fixture
def loguru(monkeypatch: pytest.MonkeyPatch) -> "Generator[list[str]]":
    """Select the Loguru mode after the import, and collect what a stand-in for Loguru gets."""
    messages: list[str] = []

    class Logger:
        def warning(self, message: str, *arguments: object) -> None:
            # Loguru fills in {} arguments, and ignores those for %s.
            messages.append(message.format(*arguments) if arguments else message)

    module = ModuleType("loguru")
    vars(module)["logger"] = Logger()
    monkeypatch.setitem(sys.modules, "loguru", module)
    previous = logging_config.get_mode()
    logging_config.set_mode(LoggingModes.LOGURU)
    yield messages
    logging_config.set_mode(previous)


async def test_loguru_gets_complete_messages(loguru: list[str]) -> None:
    async def fail(_subscription: "Subscription", _data: object) -> None:
        raise ValueError

    notifier = EventNotifier()
    await notifier.subscribe("local", "{paid}", fail)
    await notifier.notify("{paid}")
    [message] = loguru
    assert message.startswith("Subscriber 'local' callback for '{paid}' failed (ValueError)")
