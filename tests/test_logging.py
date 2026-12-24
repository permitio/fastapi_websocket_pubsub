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

from fastapi_websocket_pubsub import (
    EventBroadcaster,
    EventNotifier,
    PubSubClient,
    Subscription,
    WebSocketRpcEventNotifier,
)
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification

if TYPE_CHECKING:
    from collections.abc import Generator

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


def messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records]


async def test_unreachable_broker_is_logged_with_reason_and_next_step(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, "fastapi_ws_rpc.pubsub")
    bridge = EventBroadcaster(
        "unreachable://",
        EventNotifier(),
        broadcast_type=Unreachable,
        max_retries=2,
        backoff_min=0.01,
    )
    async with bridge.get_listening_context():
        await bridge.wait_until_done()
    failed, retry, failed_again, gave_up = messages(caplog)
    reason = "(ConnectionError from ConnectionRefusedError, errno 61)"
    assert failed == failed_again == f"Broadcast connection failed {reason}"
    assert re.fullmatch(r"Connecting to the broker again in 0\.0s", retry)
    assert gave_up == (
        "Broadcast reader gave up after 2 failed attempts. Events of other servers no longer arrive"
    )


async def test_held_broadcast_is_logged_with_the_reason(caplog: pytest.LogCaptureFixture) -> None:
    bridge = EventBroadcaster("unreachable://", EventNotifier(), broadcast_type=Unreachable)
    async with bridge.get_sharing_context():
        await bridge.notifier.notify("books")
    [message] = messages(caplog)
    assert message == (
        "Broadcasting failed (ConnectionError from ConnectionRefusedError, errno 61). "
        "Holding 1 broadcasts, dropped 0"
    )


async def test_event_that_cannot_be_broadcast_is_an_error_that_names_its_topic(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = EventBroadcaster("memory://", EventNotifier())
    async with bridge.get_sharing_context():
        await bridge.notifier.notify("books", object())
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert record.getMessage().startswith(
        "An event on 'books' was not sent to other servers (PydanticSerializationError) at "
    )


async def test_long_topics_are_cut_in_every_log_line(caplog: pytest.LogCaptureFixture) -> None:
    class Notifier(WebSocketRpcEventNotifier):
        @override
        async def notify(self, *args: object, **kwargs: object) -> None:
            raise ValueError

    class Bridge(EventBroadcaster):
        @override
        async def receive_broadcast(self, notification: BroadcastNotification) -> None:
            await super().receive_broadcast(notification)
            raise ValueError

    topic = "books" * 1000
    bridge = Bridge("memory://", Notifier())
    subscription = Subscription(id="1", subscriber_id="1", topic=topic)
    await PubSubClient([topic], fail_with_data).trigger_topic(topic)
    async with bridge:
        await bridge._broadcast(subscription, object())
        note = BroadcastNotification(notifier_id="other", topics=[topic], data=None)
        await bridge._receive(note.model_dump_json())
        await asyncio.sleep(0.01)
    notifier = WebSocketRpcEventNotifier()
    notifier._hand_over([subscription], object())
    lines = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(lines) == 5
    assert max(map(len, lines)) < 500
