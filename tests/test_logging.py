import asyncio
import logging
import re
import sys
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
from broadcaster import Broadcast
from fastapi_websocket_rpc.logger import LoggingModes, logging_config
from typing_extensions import override

from fastapi_websocket_pubsub import EventBroadcaster, EventNotifier, PubSubClient

if TYPE_CHECKING:
    from collections.abc import Generator

    from fastapi_websocket_pubsub import Subscription
    from fastapi_websocket_pubsub.pub_sub_client import TopicCallback


class Unreachable(Broadcast):
    """A broker that refuses every connection."""

    def __init__(self, _url: str) -> None:
        """Connect to nothing."""

    @override
    async def connect(self) -> None:
        raise ConnectionError from ConnectionRefusedError(61, "hunter2")

    @override
    async def disconnect(self) -> None:
        pass


@pytest.fixture
def loguru(monkeypatch: pytest.MonkeyPatch) -> "Generator[list[str]]":
    """Select the Loguru mode after the import, and collect what a stand-in for Loguru gets."""
    messages: list[str] = []

    class Logger:
        def error(self, message: str, *arguments: object) -> None:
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


async def fail_with_data(topic: str, data: object) -> None:
    raise ValueError(topic, data)


async def end_as_cancelled(topic: str, data: object) -> None:
    raise asyncio.CancelledError(topic, data)


async def take_no_topic(data: object) -> None:
    raise AssertionError(data)


@pytest.mark.parametrize(
    ("callback", "reason"),
    [
        (fail_with_data, r"\(ValueError\) at tests/test_logging\.py:\d+"),
        (end_as_cancelled, r"\(CallbackCancelledError\) at tests/test_logging\.py:\d+"),
        (take_no_topic, r"\(TypeError\) in take_no_topic"),
    ],
)
async def test_failed_topic_callback_is_an_error_that_names_the_place(
    caplog: pytest.LogCaptureFixture, callback: "TopicCallback", reason: str
) -> None:
    await PubSubClient(["books"], callback).trigger_topic("books", "hunter2")
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert re.fullmatch(f"A callback for topic 'books' failed {reason}", record.getMessage())


async def test_failed_server_callback_is_an_error_that_names_the_place(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail(_subscription: "Subscription", _data: object) -> None:
        raise ValueError

    notifier = EventNotifier()
    await notifier.subscribe("local", "books", fail)
    await notifier.notify("books")
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert re.search(r"\(ValueError\) at tests/test_logging\.py:\d+$", record.getMessage())


async def test_failed_hook_is_an_error_that_names_the_place(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail() -> None:
        raise ValueError

    bridge = EventBroadcaster(
        "unreachable://", EventNotifier(), broadcast_type=Unreachable, max_retries=1
    )
    bridge.on_give_up(fail)
    async with bridge:
        await bridge.wait_until_done()
    message = caplog.records[-1].getMessage()
    assert caplog.records[-1].levelno == logging.ERROR
    assert re.fullmatch(
        r"Broadcaster hook failed \(ValueError\) at tests/test_logging\.py:\d+", message
    )
