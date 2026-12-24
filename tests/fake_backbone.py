"""An in-memory broker for the tests of a bridge and of servers that share one."""

import asyncio
from contextlib import asynccontextmanager
from functools import partial
from typing import TYPE_CHECKING, Any, Self, cast

from broadcaster import Broadcast, Event

from fastapi_websocket_pubsub import EventBroadcaster, EventNotifier
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

CREDENTIALS_URL = "fake://user:hunter2@backbone"


class Backbone:
    """An in-memory broker that a test can cut and restore."""

    def __init__(self, *, raises: bool = False) -> None:
        self.raises = raises
        self.up = True
        self.attempts = 0
        self.open_connections = 0
        self.publish_attempts = 0
        self.published: list[str] = []
        self.readers: list[asyncio.Queue[str | None]] = []
        self.flapping = False
        self.max_message = 8000

    def cut(self) -> None:
        self.up = False
        self.drop_readers()

    def restore(self) -> None:
        self.up = True

    def drop_readers(self) -> None:
        for reader in self.readers:
            reader.put_nowait(None)

    def send(self, message: str) -> None:
        for reader in self.readers:
            reader.put_nowait(message)

    def send_note(self, topic: str, data: object, sender: str = "another-server") -> None:
        note = BroadcastNotification(notifier_id=sender, topics=[topic], data=data)
        self.send(note.model_dump_json())

    def check(self) -> None:
        if not self.up:
            msg = "private driver detail"
            raise ConnectionError(msg)

    def sent_data(self) -> list[object]:
        return [BroadcastNotification.model_validate_json(raw).data for raw in self.published]


class FakeConnection:
    """What the bridge uses of `Broadcast`, on a `Backbone`."""

    def __init__(self, backbone: Backbone, url: str) -> None:
        assert url == CREDENTIALS_URL
        self.backbone = backbone
        self.connected = False

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    async def connect(self) -> None:
        self.backbone.attempts += 1
        self.backbone.check()
        self.backbone.open_connections += 1
        self.connected = True

    async def disconnect(self) -> None:
        self.backbone.open_connections -= self.connected
        self.connected = False
        self.backbone.check()

    async def publish(self, channel: str, message: str) -> None:
        assert channel == "orders"
        self.backbone.publish_attempts += 1
        self.backbone.check()
        if len(message) > self.backbone.max_message:
            msg = "private driver detail"
            raise RuntimeError(msg)
        self.backbone.published.append(message)
        self.backbone.send(message)

    @asynccontextmanager
    async def subscribe(self, channel: str) -> "AsyncGenerator[AsyncIterator[Event]]":
        self.backbone.check()
        queue: asyncio.Queue[str | None] = asyncio.Queue()
        self.backbone.readers.append(queue)
        if self.backbone.flapping:
            queue.put_nowait(None)
        try:
            yield self.events(channel, queue)
        finally:
            self.backbone.readers.remove(queue)

    async def events(
        self, channel: str, queue: asyncio.Queue[str | None]
    ) -> "AsyncIterator[Event]":
        while (message := await queue.get()) is not None:
            yield Event(channel, message)
        if self.backbone.raises:
            msg = "private driver detail"
            raise ConnectionError(msg)


def make_bridge(
    backbone: Backbone,
    connection: type[FakeConnection] = FakeConnection,
    /,
    bridge_class: type[EventBroadcaster] = EventBroadcaster,
    notifier: EventNotifier | None = None,
    **options: Any,
) -> EventBroadcaster:
    transport = cast("type[Broadcast]", cast("object", partial(connection, backbone)))
    options = {"backoff_min": 0.01, "backoff_max": 0.02, "settle_seconds": 0} | options
    return bridge_class(
        CREDENTIALS_URL,
        notifier or EventNotifier(),
        channel="orders",
        broadcast_type=transport,
        **options,
    )


async def until(condition: "Callable[[], object]") -> None:
    async with asyncio.timeout(20):
        while not condition():  # noqa: ASYNC110 - the fake backbone sets no events.
            await asyncio.sleep(0.001)
