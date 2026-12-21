import asyncio
from typing import TYPE_CHECKING

import pytest
from broadcaster import Broadcast
from typing_extensions import override

from fastapi_websocket_pubsub import EventBroadcaster, EventNotifier, PubSubClient, PubSubEndpoint
from fastapi_websocket_pubsub.event_broadcaster import BroadcastNotification

if TYPE_CHECKING:
    from fastapi import FastAPI

    from fastapi_websocket_pubsub import Subscription


async def test_nested_contexts_deliver_valid_messages_and_avoid_echo() -> None:
    notifier = EventNotifier()
    bridge = EventBroadcaster("memory://", notifier, channel="orders")
    seen: asyncio.Queue[object] = asyncio.Queue()

    async def receive(subscription: "Subscription", data: object) -> None:
        await seen.put((subscription.topic, data))

    await notifier.subscribe("test", "paid", receive)
    async with bridge.get_listening_context():
        reader = bridge.get_reader_task()
        assert reader is not None
        async with bridge:
            assert bridge.get_reader_task() is reader
            channel = bridge.listening_broadcast_channel
            assert channel is not None
            await channel.publish("orders", "invalid")
            for identity in [bridge._id, "another-server"]:
                note = BroadcastNotification(notifier_id=identity, topics=["paid"], data=identity)
                await channel.publish("orders", note.model_dump_json())
            assert await seen.get() == ("paid", "another-server")
        assert not reader.done()
    assert reader.done()
    assert bridge.get_reader_task() is None
    assert bridge.listening_broadcast_channel is None
    await bridge.close()


async def test_broadcast_between_two_endpoints(app: "FastAPI", uri: str) -> None:
    destination = EventBroadcaster("memory://", EventNotifier(), channel="shared")
    published: list[str] = []

    class ForwardingTransport(Broadcast):
        @override
        async def publish(self, channel: str, message: object) -> None:
            target = destination.listening_broadcast_channel
            if target is None:
                pytest.fail("No active broadcast receiver")
            published.append(channel)
            await target.publish(channel, message)

    publisher = EventBroadcaster(
        "memory://", EventNotifier(), channel="shared", broadcast_type=ForwardingTransport
    )
    source = PubSubEndpoint(broadcaster=publisher)
    sink = PubSubEndpoint(broadcaster=destination, ignore_broadcaster_disconnected=False)
    sink.register_route(app)
    source.register_route(app, path="/source")
    received: asyncio.Queue[tuple[str, object]] = asyncio.Queue()

    async def receive(topic: str, data: object) -> None:
        await received.put((topic, data))

    async with (
        PubSubClient(["orders"], receive, server_uri=uri) as first,
        PubSubClient(["orders"], receive, server_uri=uri.replace("pubsub", "source")) as second,
    ):
        await asyncio.gather(first.wait_until_ready(), second.wait_until_ready())
        await source.publish("orders", {"id": 1})
        assert await received.get() == ("orders", {"id": 1})
        assert await received.get() == ("orders", {"id": 1})
        assert published == ["shared"]
        assert received.empty()
    with pytest.raises(ValueError, match="share a notifier"):
        PubSubEndpoint(notifier=EventNotifier(), broadcaster=publisher)


async def test_failed_connect_can_be_retried_without_logging_driver_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connected = False

    class Unavailable(Broadcast):
        @override
        async def connect(self) -> None:
            if not connected:
                msg = "private driver detail"
                raise ConnectionError(msg)
            await super().connect()

    bridge = EventBroadcaster("memory://", EventNotifier(), broadcast_type=Unavailable)
    with pytest.raises(ConnectionError, match="private driver detail"):
        await bridge.connect()
    assert "ConnectionError" in caplog.text
    assert "private driver detail" not in caplog.text
    assert bridge.get_reader_task() is None
    connected = True
    await bridge.connect()
    assert bridge.get_reader_task() is not None
    await bridge.close()
    assert bridge.get_reader_task() is None


async def test_publish_only_context_and_url_constructor() -> None:
    only = EventBroadcaster("memory://", EventNotifier(), is_publish_only=True)
    async with only:
        assert only.get_reader_task() is None
    endpoint = PubSubEndpoint(broadcaster="memory://")
    await endpoint.publish("orders")
    assert endpoint.broadcaster is not None
    assert endpoint.broadcaster.get_reader_task() is None
