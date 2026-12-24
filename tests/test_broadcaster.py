import asyncio
import itertools
import random
import re
import secrets
import socket
import sys
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

import aiokafka.errors
import asyncpg
import pytest
import redis.exceptions
import uvicorn
from broadcaster import Broadcast, Event
from fastapi import WebSocket
from typing_extensions import override
from wire_peer import open_peer

from fastapi_websocket_pubsub import (
    ALL_TOPICS,
    EventBroadcaster,
    EventNotifier,
    PubSubClient,
    PubSubEndpoint,
)
from fastapi_websocket_pubsub.broadcast_outbox import is_transport_error
from fastapi_websocket_pubsub.event_broadcaster import MIN_SESSION_SECONDS, BroadcastNotification
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import WebSocketRpcEventNotifier

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Sequence

    from fastapi import FastAPI
    from fastapi_websocket_rpc import RpcChannel

    from fastapi_websocket_pubsub import Subscription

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


async def collect(bridge: EventBroadcaster, topic: str = "paid") -> list[object]:
    received: list[object] = []

    async def receive(_subscription: "Subscription", data: object) -> None:
        received.append(data)

    await bridge.notifier.subscribe("local", topic, receive)
    return received


@pytest.fixture(params=[False, True], ids=["iteration ends", "iteration raises"])
def backbone(request: pytest.FixtureRequest) -> Backbone:
    """Lose a connection without and with an error, as the backends of permit-broadcaster do."""
    return Backbone(raises=request.param)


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
            for identity in [bridge.id, "another-server"]:
                note = BroadcastNotification(notifier_id=identity, topics=["paid"], data=identity)
                await channel.publish("orders", note.model_dump_json())
            assert await seen.get() == ("paid", "another-server")
        assert not reader.done()
    assert reader.done()
    assert bridge.get_reader_task() is None
    assert bridge.listening_broadcast_channel is None
    await bridge.close()


@pytest.mark.parametrize("passed", [False, True], ids=["during checks", "after checks"])
async def test_a_publisher_that_leaves_does_not_split_its_event(
    app: "FastAPI", uri: str, *, passed: bool
) -> None:
    """The event reaches this server and the others, or nobody."""
    backbone = Backbone()
    bridge = make_bridge(backbone)
    endpoint = PubSubEndpoint(broadcaster=bridge)
    endpoint.register_route(app)
    entered = asyncio.Event()
    release = asyncio.Event()
    handled: list[object] = []

    async def check(_topics: list[str], _channel: "RpcChannel") -> None:
        if not passed:
            entered.set()
            await release.wait()

    async def handle(_subscription: "Subscription", data: object) -> None:
        entered.set()
        await release.wait()
        handled.append(data)

    endpoint.notifier.add_channel_restriction(check)
    await endpoint.subscribe("paid", handle)
    async with asyncio.timeout(5):
        async with open_peer(uri) as peer:
            await peer.send("publish", topics=["paid"], data=1)
            await entered.wait()
        # The last client is gone, and the bridge with it.
        await until(lambda: not backbone.readers)
        release.set()
        await until(lambda: not endpoint.methods._publications)
    assert handled == backbone.sent_data() == ([1] if passed else [])


async def test_events_are_shared_until_the_last_context_ends() -> None:
    backbone = Backbone()
    bridge = make_bridge(backbone)
    async with bridge.get_sharing_context():
        async with bridge.get_sharing_context():
            await publish(bridge, 1)
        await publish(bridge, 2)
    await publish(bridge, 3)
    # Nothing is left to release.
    await bridge.close()
    async with bridge.get_sharing_context():
        await publish(bridge, 4)
    assert backbone.sent_data() == [1, 2, 4]


async def test_broadcast_between_two_endpoints(app: "FastAPI", uri: str) -> None:
    destination = EventBroadcaster("memory://", EventNotifier(), channel="shared")
    published: list[str] = []

    class ForwardingTransport(Broadcast):
        @override
        async def publish(self, channel: str, message: str) -> None:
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
        await source.publish("orders", 1)
        await source.publish("orders", 2)
        # A copy of the first event would arrive before the second one.
        events = [await received.get() for _ in range(4)]
        assert sorted(events, key=str) == [("orders", 1)] * 2 + [("orders", 2)] * 2
        assert published == ["shared"] * 2
    with pytest.raises(ValueError, match="share a notifier"):
        PubSubEndpoint(notifier=EventNotifier(), broadcaster=publisher)


async def test_reader_survives_an_outage(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    bridge = make_bridge(backbone)
    received = await collect(bridge)
    async with bridge:
        reader = bridge.get_reader_task()
        assert reader is not None
        backbone.send_note("paid", 1)
        await until(lambda: received == [1])
        backbone.cut()
        attempts = backbone.attempts
        await until(lambda: backbone.attempts > attempts + 2)
        async with bridge:
            assert bridge.get_reader_task() is reader
        backbone.restore()
        await until(lambda: backbone.readers)
        backbone.send_note("paid", 2)
        await until(lambda: received == [1, 2])
        assert not reader.done()
    # It stays until the recovery is over.
    await until(reader.done)
    assert reader.cancelled()
    assert backbone.open_connections == 0
    assert "Broadcast connection lost" in caplog.text
    assert "Broadcast connection failed (ConnectionError)" in caplog.text
    assert "private driver detail" not in caplog.text
    assert "hunter2" not in caplog.text


async def test_log_says_how_long_the_subscription_was_lost(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    async with make_bridge(backbone):
        backbone.cut()
        await asyncio.sleep(0.2)
        backbone.restore()
        await until(lambda: backbone.readers)
        await until(lambda: "subscribed again" in caplog.text)
    lines = [line for line in caplog.messages if "reader subscribed" in line]
    assert lines[0] == "Broadcast reader subscribed"
    [seconds] = re.findall(r"subscribed again after ([0-9.]+)s without a subscription", lines[1])
    assert 0.1 <= float(seconds) < 5


async def test_first_attempt_that_fails_is_retried_in_the_background(backbone: Backbone) -> None:
    backbone.cut()
    bridge = make_bridge(backbone)
    received = await collect(bridge)
    async with bridge:
        assert backbone.attempts == 1
        reader = bridge.get_reader_task()
        assert reader is not None
        assert bridge.listening_broadcast_channel is None
        backbone.restore()
        await until(lambda: backbone.readers)
        assert bridge.listening_broadcast_channel is not None
        backbone.send_note("paid", 1)
        await until(lambda: received == [1])
        assert bridge.get_reader_task() is reader
    # The reader stays until the recovery is over.
    await until(lambda: bridge.get_reader_task() is None)


async def test_silent_backbone_does_not_hold_up_the_first_listener(backbone: Backbone) -> None:
    class Silent(FakeConnection):
        @override
        async def connect(self) -> None:
            self.backbone.attempts += 1
            await asyncio.Event().wait()

        @override
        async def disconnect(self) -> None:
            await asyncio.Event().wait()

    bridge = make_bridge(backbone, Silent, operation_timeout=0.02)
    async with asyncio.timeout(2):
        async with bridge:
            await until(lambda: backbone.attempts > 1)


async def test_first_listener_waits_for_one_time_limit_only(backbone: Backbone) -> None:
    class SilentOnceConnected(FakeConnection):
        @override
        @asynccontextmanager
        async def subscribe(self, channel: str) -> "AsyncGenerator[AsyncIterator[Event]]":
            await asyncio.Event().wait()
            yield self.events(channel, asyncio.Queue())

        @override
        async def disconnect(self) -> None:
            await asyncio.Event().wait()

    bridge = make_bridge(backbone, SilentOnceConnected, operation_timeout=0.5)
    async with asyncio.timeout(0.9):
        await bridge.connect()
    await bridge.close()


class Hooks:
    """Record the hooks of a bridge. `release` lets a reconnect hook finish."""

    def __init__(self, bridge: EventBroadcaster) -> None:
        self.calls: list[str] = []
        self.release = asyncio.Event()
        self.release.set()
        bridge.on_disconnect(self.lost)
        bridge.on_reconnect(self.back)

    async def lost(self) -> None:
        self.calls.append("lost")

    async def back(self) -> None:
        self.calls.append("back")
        await self.release.wait()
        self.calls.append("done")


async def reconnect(backbone: Backbone) -> None:
    attempts = backbone.attempts
    backbone.drop_readers()
    await until(lambda: backbone.attempts > attempts and backbone.readers)


async def test_hooks_run_once_per_gap(backbone: Backbone, caplog: pytest.LogCaptureFixture) -> None:
    bridge = make_bridge(backbone)

    async def failing() -> None:
        msg = "private hook detail"
        raise RuntimeError(msg)

    async def removed() -> None:
        pytest.fail("The hook was removed")

    for register in (bridge.on_disconnect, bridge.on_reconnect):
        register(failing)
        register(removed)()
    hooks = Hooks(bridge)
    async with bridge:
        await asyncio.sleep(0.02)
        assert hooks.calls == []
        backbone.cut()
        attempts = backbone.attempts
        await until(lambda: backbone.attempts > attempts + 2)
        assert hooks.calls == ["lost"]
        backbone.restore()
        await until(lambda: hooks.calls == ["lost", "back", "done"])
        await reconnect(backbone)
        await until(lambda: hooks.calls == ["lost", "back", "done"] * 2)
        await asyncio.sleep(0.02)
        assert len(hooks.calls) == 6
    assert "hook failed (RuntimeError)" in caplog.text
    assert "private hook detail" not in caplog.text


async def test_gaps_during_a_slow_hook_run_one_more_recovery(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    received = await collect(bridge)
    hooks = Hooks(bridge)
    hooks.release.clear()
    async with bridge:
        await reconnect(backbone)
        await until(lambda: hooks.calls == ["lost", "back"])
        await reconnect(backbone)
        await reconnect(backbone)
        # The reader reads while the hook runs.
        backbone.send_note("paid", 1)
        await until(lambda: received == [1])
        assert hooks.calls == ["lost", "back", "lost"]
        hooks.release.set()
        await until(lambda: len(hooks.calls) == 6)
        await asyncio.sleep(0.02)
        assert hooks.calls == ["lost", "back", "lost", "done", "back", "done"]


async def await_a_cancelled_task() -> None:
    task = asyncio.create_task(asyncio.Event().wait())
    task.cancel()
    await task


async def test_hook_that_ends_as_cancelled_stops_no_recovery(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    bridge = make_bridge(backbone)
    started, release = asyncio.Event(), asyncio.Event()

    async def cancelled() -> None:
        started.set()
        await release.wait()
        await await_a_cancelled_task()

    bridge.on_reconnect(cancelled)
    hooks = Hooks(bridge)
    async with bridge:
        await reconnect(backbone)
        await started.wait()
        # The recovery that runs has to cover this gap too.
        await reconnect(backbone)
        release.set()
        await until(lambda: hooks.calls.count("done") == 2)
    assert "Broadcaster hook failed (CallbackCancelledError)" in caplog.text


async def test_connection_lost_while_settling_is_the_same_outage(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, settle_seconds=0.1)
    hooks = Hooks(bridge)
    async with bridge:
        await reconnect(backbone)
        await reconnect(backbone)
        backbone.cut()
        await asyncio.sleep(0.15)
        assert hooks.calls == ["lost"]
        backbone.restore()
        await until(lambda: hooks.calls == ["lost", "back", "done"])
        await asyncio.sleep(0.15)
        assert hooks.calls == ["lost", "back", "done"]


async def test_first_connection_after_failed_attempts_ends_an_outage(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    hooks = Hooks(bridge)
    backbone.cut()
    async with bridge:
        # A client is served from here on, and misses the events of other servers.
        await until(lambda: hooks.calls == ["lost"])
        await publish(bridge, 1, 2)
        await until(lambda: backbone.attempts >= 4)
        assert hooks.calls == ["lost"]
        backbone.restore()
        await until(lambda: "done" in hooks.calls)
        assert hooks.calls == ["lost", "back", "done"]
        assert backbone.sent_data() == [1, 2]
        assert bridge.gap_count == 1


async def test_first_connection_that_outlasts_the_first_listener_ends_an_outage(
    backbone: Backbone,
) -> None:
    release = asyncio.Event()

    class Slow(FakeConnection):
        @override
        async def connect(self) -> None:
            await asyncio.sleep(0.15)
            await super().connect()

        @override
        @asynccontextmanager
        async def subscribe(self, channel: str) -> "AsyncGenerator[AsyncIterator[Event]]":
            await release.wait()
            async with super().subscribe(channel) as events:
                yield events

    # Connecting and subscribing may take this long each, and the listener waits this long once.
    bridge = make_bridge(backbone, Slow, operation_timeout=0.2)
    hooks = Hooks(bridge)
    async with bridge:
        assert bridge.in_gap
        release.set()
        await until(lambda: hooks.calls == ["lost", "back", "done"])
    assert backbone.attempts == 1


async def test_first_connection_that_succeeds_at_once_runs_no_hooks(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    hooks = Hooks(bridge)
    async with bridge, bridge:
        await asyncio.sleep(0.02)
        assert bridge.gap_count == 0
    assert hooks.calls == []


async def test_reconnect_hooks_wait_for_a_slow_disconnect_hook(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    frozen: list[bool] = []
    release = asyncio.Event()

    async def freeze() -> None:
        await release.wait()
        frozen.append(True)

    async def thaw() -> None:
        frozen.append(False)

    bridge.on_disconnect(freeze)
    bridge.on_reconnect(thaw)
    async with bridge:
        await reconnect(backbone)
        await asyncio.sleep(0.02)
        release.set()
        await until(lambda: len(frozen) == 2)
        assert frozen == [True, False]


async def test_reader_outlives_the_last_client_during_a_recovery(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    hooks = Hooks(bridge)
    hooks.release.clear()
    await bridge.connect()
    reader = bridge.get_reader_task()
    await reconnect(backbone)
    await until(lambda: "back" in hooks.calls)
    await bridge.close()
    assert bridge.get_reader_task() is reader
    assert backbone.readers
    # A client that returns during the recovery keeps the reader.
    await bridge.connect()
    hooks.release.set()
    await until(lambda: "done" in hooks.calls)
    await asyncio.sleep(0.02)
    assert backbone.readers
    hooks.release.clear()
    await reconnect(backbone)
    await until(lambda: hooks.calls[-1] == "back")
    await bridge.close()
    hooks.release.set()
    await until(lambda: bridge.get_reader_task() is None)
    await until(lambda: backbone.open_connections == 0)


async def test_gap_does_not_outlive_the_reader(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.cut()
        await until(lambda: hooks.calls == ["lost"])
    backbone.restore()
    async with bridge:
        await until(lambda: backbone.readers)
        await asyncio.sleep(0.02)
        assert hooks.calls == ["lost"]


async def test_reader_started_again_after_giving_up_recovers_the_gap(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, max_retries=1)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.cut()
        await bridge.wait_until_done()
        assert hooks.calls == ["lost"]
        backbone.restore()
        async with bridge:
            await until(lambda: hooks.calls == ["lost", "back", "done"])


async def publish(bridge: EventBroadcaster, *data: object) -> None:
    async with asyncio.timeout(5):
        for item in data:
            await bridge.notifier.notify("paid", item)


async def test_held_broadcasts_are_sent_in_order_before_the_reconnect_hook(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    bridge = make_bridge(backbone, settle_seconds=0.1)
    seen_by_hook: list[object] = []

    async def hook() -> None:
        seen_by_hook.extend(backbone.sent_data())

    bridge.on_reconnect(hook)
    async with bridge:
        await publish(bridge, 0)
        backbone.cut()
        await publish(bridge, 1, 2)
        attempts = backbone.attempts
        await publish(bridge, 3)
        backbone.restore()
        await until(lambda: backbone.readers)
        # Newer broadcasts queue behind the held ones until other servers had time to subscribe.
        await publish(bridge, 4)
        assert backbone.sent_data() == [0]
        assert attempts > 0
        await until(lambda: seen_by_hook)
        assert seen_by_hook == [0, 1, 2, 3, 4]
        await publish(bridge, 5)
        assert backbone.sent_data() == [0, 1, 2, 3, 4, 5]
    assert "Sent 4 held broadcasts" in caplog.text
    assert "private driver detail" not in caplog.text
    assert "hunter2" not in caplog.text


async def test_reconnect_hook_does_not_wait_for_newer_broadcasts(backbone: Backbone) -> None:
    class Slow(FakeConnection):
        @override
        async def publish(self, channel: str, message: str) -> None:
            await asyncio.sleep(0.005)
            await super().publish(channel, message)

    bridge = make_bridge(backbone, Slow)
    seen_by_hook: list[object] = []

    async def hook() -> None:
        seen_by_hook.extend(backbone.sent_data())

    bridge.on_reconnect(hook)
    async with bridge:
        backbone.cut()
        await publish(bridge, 1, 2)
        backbone.restore()
        # Faster than the backbone takes them, so the queue is never empty.
        async with asyncio.timeout(5):
            for number in itertools.count(3):
                await publish(bridge, number)
                await asyncio.sleep(0.001)
                if seen_by_hook:
                    break
        assert seen_by_hook[:2] == [1, 2]
        await until(lambda: number in backbone.sent_data())


async def test_broadcasts_after_a_lost_subscription_wait_for_the_other_servers(
    backbone: Backbone,
) -> None:
    # The backbone takes messages all the time, but other servers may have lost it as well.
    bridge = make_bridge(backbone, settle_seconds=0.5)
    received = await collect(bridge)
    hooks = Hooks(bridge)
    async with bridge:
        await publish(bridge, 0)
        assert backbone.sent_data() == [0]
        backbone.drop_readers()
        await until(lambda: hooks.calls == ["lost"])
        await publish(bridge, 1)
        await until(lambda: bridge.is_connected)
        await publish(bridge, 2)
        assert received == [0, 1, 2]
        assert backbone.sent_data() == [0]
        await until(lambda: "back" in hooks.calls)
        assert backbone.sent_data() == [0, 1, 2]
        await publish(bridge, 3)
        assert backbone.sent_data() == [0, 1, 2, 3]
        # Nothing was published in this gap.
        await reconnect(backbone)
        await until(lambda: hooks.calls.count("back") == 2)
        await publish(bridge, 4)
        assert backbone.sent_data() == [0, 1, 2, 3, 4]


async def test_broadcasts_queued_when_the_subscription_is_lost_wait_too(
    backbone: Backbone,
) -> None:
    answer = asyncio.Event()

    class Slow(FakeConnection):
        @override
        async def publish(self, channel: str, message: str) -> None:
            await answer.wait()
            await super().publish(channel, message)

    bridge = make_bridge(backbone, Slow, settle_seconds=0.5)
    hooks = Hooks(bridge)
    async with bridge:
        publishers = [asyncio.create_task(publish(bridge, number)) for number in range(3)]
        await asyncio.sleep(0.02)
        backbone.drop_readers()
        await until(lambda: hooks.calls == ["lost"])
        answer.set()
        await asyncio.gather(*publishers)
        await publish(bridge, 3)
        assert backbone.sent_data() == [0]
        await until(lambda: "back" in hooks.calls)
        assert backbone.sent_data() == [0, 1, 2, 3]


async def test_replay_waits_as_long_as_another_server_may_need_to_reconnect(
    backbone: Backbone,
) -> None:
    now = asyncio.get_running_loop().time
    subscribed: list[float] = []
    sent: list[float] = []

    class Timed(FakeConnection):
        @override
        @asynccontextmanager
        async def subscribe(self, channel: str) -> "AsyncGenerator[AsyncIterator[Event]]":
            async with super().subscribe(channel) as events:
                subscribed.append(now())
                yield events

        @override
        async def publish(self, channel: str, message: str) -> None:
            await super().publish(channel, message)
            sent.append(now())

    bridge = make_bridge(backbone, Timed, backoff_min=0.1, backoff_max=0.8, buffer_size=2)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.cut()
        attempts = backbone.attempts
        await until(lambda: hooks.calls == ["lost"])
        # The third wait is at most 0.4 seconds. With shorter random waits before it, another
        # server is in its fourth one by now, which is at most 0.8 seconds.
        await until(lambda: backbone.attempts >= attempts + 2)
        backbone.restore()
        await until(lambda: bridge.is_connected)
        await publish(bridge, 1, 2, 3)
        await until(lambda: "done" in hooks.calls)
        assert backbone.sent_data() == [2, 3]
        assert sent[0] - subscribed[-1] >= 0.8

        # A short outage after a long one has short waits again.
        sent.clear()
        backbone.send_note("paid", "resets the backoff")
        await asyncio.sleep(0.02)
        await reconnect(backbone)
        await publish(bridge, 4)
        await until(lambda: sent)
        assert 0.1 <= sent[0] - subscribed[-1] < 0.8


@pytest.mark.parametrize("limits", [{"buffer_size": 0}, {"buffer_max_bytes": 0}])
async def test_without_a_buffer_a_lost_subscription_delays_no_broadcast(
    backbone: Backbone, limits: dict[str, Any]
) -> None:
    bridge = make_bridge(backbone, backoff_min=10, backoff_max=10, **limits)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.drop_readers()
        await until(lambda: hooks.calls == ["lost"])
        await publish(bridge, 1)
        assert backbone.sent_data() == [1]


async def test_limits_apply_to_broadcasts_after_a_lost_subscription(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    bridge = make_bridge(backbone, settle_seconds=0.5, buffer_size=2)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.drop_readers()
        await until(lambda: hooks.calls == ["lost"])
        await publish(bridge, 1, 2, 3, 4)
        assert caplog.text.count("do not fit in the buffer") == 1
        await until(lambda: "back" in hooks.calls)
        assert backbone.sent_data() == [3, 4]


async def test_closing_during_a_gap_sends_the_held_broadcasts(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, backoff_min=10, backoff_max=10)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.drop_readers()
        await until(lambda: hooks.calls == ["lost"])
        await publish(bridge, 1, 2)
        assert backbone.sent_data() == []
    assert backbone.sent_data() == [1, 2]
    async with bridge:
        await publish(bridge, 3)
        assert backbone.sent_data() == [1, 2, 3]


async def test_closing_waits_a_limited_time_for_the_held_broadcasts(backbone: Backbone) -> None:
    silent = False

    class Silent(FakeConnection):
        @override
        async def publish(self, channel: str, message: str) -> None:
            if silent:
                await asyncio.sleep(3600)
            await super().publish(channel, message)

    bridge = make_bridge(backbone, Silent, backoff_min=10, backoff_max=10, operation_timeout=0.2)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.drop_readers()
        await until(lambda: hooks.calls == ["lost"])
        await publish(bridge, 1)
        silent = True
        started = asyncio.get_running_loop().time()
    assert asyncio.get_running_loop().time() - started < 2


async def test_broadcasts_wait_for_a_reader_started_again_after_giving_up(
    backbone: Backbone,
) -> None:
    bridge = make_bridge(backbone, max_retries=1, settle_seconds=0.5)
    hooks = Hooks(bridge)
    async with bridge:
        backbone.cut()
        await bridge.wait_until_done()
        await publish(bridge, 1)
        backbone.restore()
        # Without a reader there is no recovery to wait for.
        await until(lambda: backbone.sent_data() == [1])
        async with bridge:
            await publish(bridge, 2)
            assert backbone.sent_data() == [1]
            await until(lambda: "back" in hooks.calls)
            assert backbone.sent_data() == [1, 2]


async def test_publish_only_bridge_retries_on_its_own(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    bridge = make_bridge(backbone)
    backbone.cut()
    # An endpoint closes this context after each event, so the retries go on without it.
    async with bridge.get_sharing_context():
        await publish(bridge, 1, 2)
    attempts = backbone.attempts
    await until(lambda: backbone.attempts > attempts + 1)
    assert bridge.get_reader_task() is None
    assert [record.levelname for record in caplog.records].count("WARNING") == 1
    backbone.restore()
    await until(lambda: backbone.sent_data() == [1, 2])
    await asyncio.sleep(0.05)
    assert backbone.sent_data() == [1, 2]
    assert backbone.open_connections == 0


@pytest.mark.parametrize(
    ("limits", "kept"),
    [
        ({"buffer_size": 3}, [4, 5, 6]),
        ({"buffer_max_bytes": 160}, [5, 6]),
        ({"buffer_size": 0}, []),
        ({"buffer_max_bytes": 0}, []),
    ],
)
async def test_full_buffer_drops_the_oldest_and_logs_once(
    limits: dict[str, Any], kept: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    backbone = Backbone()
    # Each of these broadcasts takes 71 bytes.
    bridge = make_bridge(backbone, **limits)
    backbone.cut()
    async with bridge.get_sharing_context():
        await publish(bridge, *range(1, 7))
        assert caplog.text.count("do not fit in the buffer") == bool(kept)
        backbone.restore()
        await until(lambda: backbone.sent_data() == kept)
        await publish(bridge, 7)
        await until(lambda: backbone.sent_data() == [*kept, 7])


async def test_each_outage_is_logged_with_its_own_counts(caplog: pytest.LogCaptureFixture) -> None:
    backbone = Backbone()
    bridge = make_bridge(backbone, buffer_size=2)
    async with bridge.get_sharing_context():
        for start in (0, 10):
            backbone.cut()
            await publish(bridge, start, start + 1, start + 2)
            backbone.restore()
            await until(lambda start=start: start + 2 in backbone.sent_data())
    assert backbone.sent_data() == [1, 2, 11, 12]
    warnings = [record.message for record in caplog.records if record.levelname == "WARNING"]
    assert sum("Broadcasting failed" in message for message in warnings) == 2
    assert sum("do not fit in the buffer" in message for message in warnings) == 2


async def test_broadcast_bigger_than_the_buffer_drops_no_other(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, buffer_max_bytes=160)
    backbone.cut()
    async with bridge.get_sharing_context():
        await publish(bridge, 1, "x" * 200, 2)
        backbone.restore()
        await until(lambda: backbone.sent_data() == [1, 2])


async def test_burst_larger_than_the_buffer_is_sent_when_the_backbone_works(
    backbone: Backbone,
) -> None:
    bridge = make_bridge(backbone, buffer_size=5)
    async with bridge.get_sharing_context():
        await asyncio.gather(*(publish(bridge, number) for number in range(50)))
    assert backbone.sent_data() == list(range(50))
    assert backbone.attempts < 50


class Batching(FakeConnection):
    """A connection that takes several messages in one round trip, up to a refused one."""

    batches: ClassVar[list[int]]
    most = 1_000_000

    async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
        assert channel == "orders"
        messages = messages[: self.most]
        self.batches.append(len(messages))
        await asyncio.sleep(0)
        self.backbone.check()
        for sent, message in enumerate(messages):
            if len(message) > self.backbone.max_message:
                if sent:
                    return sent
                msg = "private driver detail"
                raise RuntimeError(msg)
            self.backbone.published.append(message)
            self.backbone.send(message)
        return len(messages)


@pytest.fixture
def batches() -> list[int]:
    """Count the messages of each call that sent several."""
    Batching.batches = []
    return Batching.batches


async def publish_at_once(bridge: EventBroadcaster, data: "Iterable[object]") -> None:
    await asyncio.gather(*(publish(bridge, item) for item in data))


async def test_waiting_broadcasts_are_sent_in_one_call(
    backbone: Backbone, batches: list[int]
) -> None:
    bridge = make_bridge(backbone, Batching)
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, range(50))
        assert backbone.sent_data() == list(range(50))
        assert batches == [50]
        # One alone does not wait for company.
        await publish(bridge, 50)
    assert backbone.sent_data() == list(range(51))
    assert batches == [50]


async def test_one_call_takes_a_limited_number_of_broadcasts(
    backbone: Backbone, batches: list[int]
) -> None:
    backbone.max_message = 10_000_000
    bridge = make_bridge(backbone, Batching)
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, range(1200))
        assert max(batches) == 500
        assert backbone.sent_data() == list(range(1200))
        batches.clear()
        backbone.published.clear()
        large = [f"{number}" * size for number, size in enumerate([400_000] * 5 + [3_000_000])]
        await publish_at_once(bridge, large)
    assert backbone.sent_data() == large
    # Two of them fit into 1 MiB. The last one is larger than that and goes alone.
    assert batches == [2, 2]


async def test_refused_broadcast_among_others_is_dropped_alone(
    backbone: Backbone, batches: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    bridge = make_bridge(backbone, Batching)
    data = [f"{number}" for number in range(300)]
    data[7] = data[180] = "x" * 9000
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, data)
        # Each publisher went on, also the ones whose broadcast was refused.
        assert backbone.sent_data() == [item for item in data if len(item) < 9000]
    assert caplog.text.count("The broker refused a broadcast") == 2
    assert len(batches) < 30


async def test_broadcasts_refused_only_together_all_arrive(
    backbone: Backbone, batches: list[int], caplog: pytest.LogCaptureFixture
) -> None:
    class RefusesMany(Batching):
        @override
        async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
            if len(messages) > 5:
                msg = "private driver detail"
                raise RuntimeError(msg)
            return await super().publish_some(channel, messages)

    bridge = make_bridge(backbone, RefusesMany)
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, range(40))
    assert backbone.sent_data() == list(range(40))
    assert batches
    assert "refused" not in caplog.text


async def test_publishers_of_a_call_that_sent_a_part_go_on(
    backbone: Backbone, batches: list[int]
) -> None:
    second = asyncio.Event()

    class Partly(Batching):
        most = 3

        @override
        async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
            if self.batches:
                await second.wait()
            return await super().publish_some(channel, messages)

    bridge = make_bridge(backbone, Partly)
    async with bridge.get_sharing_context():
        publishers = [asyncio.create_task(publish(bridge, number)) for number in range(8)]
        await until(publishers[2].done)
        await asyncio.sleep(0.01)
        assert [publisher.done() for publisher in publishers] == [True] * 3 + [False] * 5
        second.set()
        await asyncio.gather(*publishers)
    assert backbone.sent_data() == list(range(8))
    assert batches == [3, 3, 2]


async def test_connection_that_sends_one_per_call_is_offered_few(backbone: Backbone) -> None:
    offered: list[int] = []

    class OneByOne(FakeConnection):
        async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
            offered.append(len(messages))
            await self.publish(channel, messages[0])
            return 1

    bridge = make_bridge(backbone, OneByOne)
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, range(400))
    assert backbone.sent_data() == list(range(400))
    # The first call offers all of them.
    assert sum(offered) < 400 * 4


@pytest.mark.parametrize("refused", [False, True])
async def test_rest_of_a_batch_waits_after_a_lost_subscription(
    backbone: Backbone, batches: list[int], *, refused: bool
) -> None:
    answer = asyncio.Event()

    class Slow(Batching):
        most = 3

        @override
        async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
            await answer.wait()
            return await super().publish_some(channel, messages)

    bridge = make_bridge(backbone, Slow, settle_seconds=0.5)
    hooks = Hooks(bridge)
    data = ["x" * 9000 if refused else "0", *"1234567"]
    async with bridge:
        publishers = [asyncio.create_task(publish(bridge, item)) for item in data]
        await asyncio.sleep(0.02)
        backbone.drop_readers()
        await until(lambda: hooks.calls == ["lost"])
        answer.set()
        async with asyncio.timeout(0.4):
            await asyncio.gather(*publishers)
        assert backbone.sent_data() == ([] if refused else data[:3])
        await until(lambda: "back" in hooks.calls)
        assert backbone.sent_data() == [item for item in data if len(item) == 1]
    assert batches


@pytest.mark.usefixtures("batches")
async def test_batch_whose_answer_is_lost_is_sent_again_in_order(backbone: Backbone) -> None:
    class LosesTheAnswer(Batching):
        @override
        async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
            if self.batches:
                return await super().publish_some(channel, messages)
            await super().publish_some(channel, messages[:4])
            msg = "private driver detail"
            raise ConnectionError(msg)

    bridge = make_bridge(backbone, LosesTheAnswer)
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, range(10))
        await until(lambda: 9 in backbone.sent_data())
    assert backbone.sent_data() == [*range(4), *range(10)]


async def test_batch_that_takes_too_long_gets_smaller(
    backbone: Backbone, batches: list[int]
) -> None:
    class SlowPerMessage(Batching):
        @override
        async def publish_some(self, channel: str, messages: "Sequence[str]") -> int:
            await asyncio.sleep(0.02 * len(messages))
            return await super().publish_some(channel, messages)

    bridge = make_bridge(backbone, SlowPerMessage, operation_timeout=0.5)
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, range(100))
        await until(lambda: 99 in backbone.sent_data())
    assert backbone.sent_data() == list(range(100))
    assert max(batches) < 100


async def test_overridden_publish_of_a_broadcast_sees_each_message() -> None:
    seen: list[object] = []

    class Observing(Broadcast):
        @override
        async def publish(self, channel: str, message: Any) -> None:
            seen.append(BroadcastNotification.model_validate_json(message).data)
            await super().publish(channel, message)

    bridge = EventBroadcaster("memory://", EventNotifier(), broadcast_type=Observing)
    async with bridge.get_sharing_context():
        await publish_at_once(bridge, range(20))
    assert seen == list(range(20))


async def test_broadcasts_do_not_pile_up_behind_a_slow_backbone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backbone = Backbone()
    slow = True

    class Slow(FakeConnection):
        @override
        async def publish(self, channel: str, message: str) -> None:
            # Within the time limit of one publish, but too slow for all of them.
            await asyncio.sleep(0.1 if slow else 0)
            await super().publish(channel, message)

    bridge = make_bridge(backbone, Slow, operation_timeout=0.5, buffer_size=3)
    async with bridge.get_sharing_context():
        for start in (0, 20, 40):
            await asyncio.gather(*(publish(bridge, start + number) for number in range(20)))
        # One task sends. It does not take one for each broadcast that waits.
        assert len(asyncio.all_tasks()) < 5
        slow = False
        await until(lambda: 59 in backbone.sent_data())
    sent = [int(str(data)) for data in backbone.sent_data()]
    assert sent == sorted(sent)
    assert len(sent) < 45
    assert caplog.text.count("The broker is too slow") == 1


@pytest.mark.parametrize(
    ("limits", "size", "burst", "sent"),
    [
        ({"buffer_size": 300}, 1, 1250, 1200),
        ({"buffer_max_bytes": 2 * 1024 * 1024}, 100_000, 100, 83),
        # A small buffer, or none, has room for 1,000 broadcasts and 4 MiB.
        ({"buffer_size": 0}, 1, 1050, 1000),
        ({"buffer_max_bytes": 0}, 100_000, 50, 41),
    ],
)
async def test_a_burst_drops_its_oldest_broadcasts_past_the_cap(  # noqa: PLR0917
    backbone: Backbone,
    caplog: pytest.LogCaptureFixture,
    limits: dict[str, Any],
    size: int,
    burst: int,
    sent: int,
) -> None:
    caplog.set_level("INFO")
    backbone.max_message = 2 * size + 1000
    broker_answers = asyncio.Event()

    class Silent(FakeConnection):
        @override
        async def connect(self) -> None:
            await broker_answers.wait()
            await super().connect()

    bridge = make_bridge(backbone, Silent, **limits)
    padding = "x" * size
    async with bridge.get_sharing_context():
        publishers = [
            asyncio.create_task(publish(bridge, [number, padding])) for number in range(burst)
        ]
        # The publishers of dropped broadcasts do not wait for the broker.
        await until(lambda: sum(publisher.done() for publisher in publishers) == burst - sent)
        broker_answers.set()
        await asyncio.gather(*publishers)
    assert backbone.sent_data() == [[number, padding] for number in range(burst - sent, burst)]
    assert caplog.text.count("The broker is too slow") == 1
    assert f"dropped {burst - sent}" in caplog.text


@pytest.mark.parametrize(
    ("limits", "size"),
    [({"buffer_size": 0}, 1), ({"buffer_max_bytes": 0}, 1), ({"buffer_max_bytes": 10}, 1000)],
)
async def test_a_working_backbone_gets_broadcasts_larger_than_the_buffer(
    backbone: Backbone, limits: dict[str, Any], size: int
) -> None:
    bridge = make_bridge(backbone, **limits)
    async with bridge.get_sharing_context():
        for _ in range(3):
            await publish(bridge, "x" * size)
        if 0 in limits.values():
            await asyncio.gather(*(publish(bridge, "x") for _ in range(50)))
    assert len(backbone.sent_data()) == (53 if 0 in limits.values() else 3)


async def test_refused_broadcast_is_dropped_and_not_retried(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    bridge = make_bridge(backbone)
    too_big = "secret" * 2000
    async with bridge.get_sharing_context():
        await publish(bridge, too_big, 1)
        assert backbone.sent_data() == [1]
        backbone.cut()
        await publish(bridge, 2, too_big, 3)
        backbone.restore()
        await until(lambda: backbone.sent_data() == [1, 2, 3])
    assert caplog.text.count("refused a broadcast on ['paid']") == 2
    assert "secret" not in caplog.text
    assert "private driver detail" not in caplog.text


async def test_log_line_of_a_refused_broadcast_is_short(caplog: pytest.LogCaptureFixture) -> None:
    bridge = make_bridge(Backbone())
    async with bridge.get_sharing_context():
        await bridge.notifier.notify("orders" * 2000, 1)
    [record] = caplog.records
    assert "refused a broadcast on ['ordersorders" in record.message
    assert len(record.message) < 400


async def test_publisher_waits_a_limited_time_for_a_silent_backbone(backbone: Backbone) -> None:
    class Silent(FakeConnection):
        @override
        async def publish(self, channel: str, message: str) -> None:
            if not self.backbone.up:
                await asyncio.Event().wait()
            await super().publish(channel, message)

        @override
        async def connect(self) -> None:
            self.backbone.open_connections += 1
            self.connected = True

    bridge = make_bridge(backbone, Silent, operation_timeout=0.05)
    received = await collect(bridge)
    backbone.up = False
    async with bridge.get_sharing_context():
        await publish(bridge, 1, 2)
        assert received == [1, 2]
        assert backbone.published == []
        backbone.restore()
        await until(lambda: backbone.sent_data() == [1, 2])


async def test_publisher_does_not_wait_until_a_silent_connection_closed() -> None:
    backbone = Backbone()
    closed = asyncio.Event()
    silent = True

    class Silent(FakeConnection):
        @override
        async def publish(self, channel: str, message: str) -> None:
            if silent:
                await asyncio.Event().wait()
            await super().publish(channel, message)

        @override
        async def disconnect(self) -> None:
            try:
                if silent:
                    await asyncio.Event().wait()
            finally:
                closed.set()

    bridge = make_bridge(backbone, Silent, operation_timeout=0.3)
    async with bridge.get_sharing_context():
        await publish(bridge, 1, 2, 3)
        assert not closed.is_set()
        silent = False
        # The replay waits for the connection to close, and is not lost.
        await until(lambda: backbone.sent_data() == [1, 2, 3])


async def test_cancelled_publisher_does_not_stop_the_broadcasts(backbone: Backbone) -> None:
    release = asyncio.Event()

    class Slow(FakeConnection):
        @override
        async def publish(self, channel: str, message: str) -> None:
            await release.wait()
            await super().publish(channel, message)

    bridge = make_bridge(backbone, Slow)
    async with bridge.get_sharing_context():
        first = asyncio.create_task(publish(bridge, 1))
        await until(lambda: backbone.open_connections)
        second = asyncio.create_task(publish(bridge, 2))
        await asyncio.sleep(0.01)
        first.cancel()
        await asyncio.wait({first})
        release.set()
        await second
    assert backbone.sent_data() == [1, 2]


def test_transport_errors_of_pulsar(monkeypatch: pytest.MonkeyPatch) -> None:
    # The extras of this package do not install the Pulsar client, so its module is made here.
    transport = [
        "BrokerMetadataError",
        "BrokerPersistenceError",
        "ConnectError",
        "NotConnected",
        "ReadError",
        "ServiceUnitNotReady",
        "Timeout",
        "TooManyLookupRequestException",
    ]
    refusals = ["AuthorizationError", "InvalidTopicName", "MessageTooBig"]
    errors = {name: type(name, (Exception,), {}) for name in transport + refusals}
    monkeypatch.setitem(sys.modules, "_pulsar", SimpleNamespace(**errors))
    assert [name for name in errors if is_transport_error(errors[name]())] == transport


def test_transport_errors_of_the_drivers() -> None:
    for error in [
        ConnectionResetError(),
        TimeoutError(),
        asyncpg.InterfaceError("connection is closed"),
        asyncpg.ConnectionDoesNotExistError(),
        asyncpg.AdminShutdownError(),
        asyncpg.TooManyConnectionsError(),
        asyncpg.OutOfMemoryError(),
        # What a Postgres server answers to NOTIFY once a failover made it a standby.
        asyncpg.ReadOnlySQLTransactionError(),
        aiokafka.errors.KafkaConnectionError(),
        aiokafka.errors.KafkaTimeoutError(),
        redis.exceptions.ConnectionError(),
        redis.exceptions.TimeoutError(),
    ]:
        assert is_transport_error(error), error
    for error in [
        # What Postgres answers to a NOTIFY payload of 8000 bytes or more.
        asyncpg.InvalidParameterValueError(),
        aiokafka.errors.MessageSizeTooLargeError(),
        RuntimeError(),
    ]:
        assert not is_transport_error(error), error


async def test_state_follows_the_subscription(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, max_retries=30)

    def state() -> tuple[bool, bool, int, bool]:
        return (bridge.is_connected, bridge.in_gap, bridge.gap_count, bridge.is_healthy)

    assert bridge.channel == "orders"
    assert bridge.id != make_bridge(backbone).id
    assert state() == (False, False, 0, True)
    backbone.cut()
    async with bridge:
        assert state() == (False, True, 1, True)
        backbone.restore()
        await until(lambda: state() == (True, False, 1, True))
        backbone.cut()
        await until(lambda: state() == (False, True, 2, True))
        backbone.restore()
        await until(lambda: state() == (True, False, 2, True))
        backbone.cut()
        await bridge.wait_until_done()
        assert state() == (False, False, 3, False)
    assert state() == (False, False, 3, True)


async def test_bridge_is_not_connected_after_its_reader_was_cancelled(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    async with bridge:
        reader = bridge.get_reader_task()
        assert reader is not None
        reader.cancel()
        await asyncio.wait({reader})
        backbone.cut()
        async with bridge:
            assert not bridge.is_connected
            backbone.restore()
            await until(lambda: bridge.is_connected)


async def test_stopped_reader_is_not_in_a_gap(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    async with bridge:
        backbone.cut()
        await until(lambda: bridge.in_gap)
    assert not bridge.in_gap
    backbone.restore()
    async with bridge:
        assert not bridge.in_gap


async def test_subclass_can_observe_and_filter_broadcasts(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    class Filtering(EventBroadcaster):
        @override
        async def send_broadcast(self, notification: BroadcastNotification) -> None:
            if notification.data != "local":
                await super().send_broadcast(notification)

        @override
        async def receive_broadcast(self, notification: BroadcastNotification) -> None:
            if notification.data == "cancelled":
                await await_a_cancelled_task()
            if notification.data == "broken":
                msg = "private override detail"
                raise RuntimeError(msg)
            notification.data = ("seen", notification.data)
            await super().receive_broadcast(notification)

    bridge = make_bridge(backbone, bridge_class=Filtering)
    received = await collect(bridge)
    async with bridge:
        await publish(bridge, "local", "shared")
        assert backbone.sent_data() == ["shared"]
        backbone.send_note("paid", "cancelled")
        backbone.send_note("paid", "broken")
        backbone.send_note("paid", 1)
        await until(lambda: ("seen", 1) in received)
    assert received == ["local", "shared", ("seen", 1)]
    assert "private override detail" not in caplog.text


class SlowlyFiltering(EventBroadcaster):
    """Await something of varying duration before each delivery."""

    @override
    async def receive_broadcast(self, notification: BroadcastNotification) -> None:
        await asyncio.sleep(random.uniform(0, 0.002))  # noqa: S311 - a duration, not a secret.
        await super().receive_broadcast(notification)


@pytest.mark.parametrize("bridge_class", [EventBroadcaster, SlowlyFiltering])
async def test_clients_get_broadcasts_in_the_order_of_the_backbone(
    app: "FastAPI", uri: str, bridge_class: type[EventBroadcaster]
) -> None:
    backbone = Backbone()
    notifier = WebSocketRpcEventNotifier()
    bridge = make_bridge(backbone, bridge_class=bridge_class, notifier=notifier)
    endpoint = PubSubEndpoint(broadcaster=bridge)
    endpoint.register_route(app)
    numbers = list(range(300))
    started: list[object] = []
    finished: list[object] = []

    async def restriction(_topics: list[str], _channel: "RpcChannel") -> None:
        await asyncio.sleep(random.uniform(0, 0.005))  # noqa: S311 - a duration, not a secret.

    async def on_server(_subscription: "Subscription", data: object) -> None:
        started.append(data)
        await asyncio.sleep(random.uniform(0, 0.02))  # noqa: S311 - a duration, not a secret.
        finished.append(data)

    notifier.add_channel_restriction(restriction)
    await endpoint.subscribe(["paid", "shipped"], on_server)

    def client(topics: list[str], received: list[object]) -> PubSubClient:
        async def receive(topic: str, data: object) -> None:
            assert topic in {"paid", "shipped"}
            received.append(data)

        return PubSubClient(topics, receive, server_uri=uri)

    first: list[object] = []
    second: list[object] = []
    wildcard: list[object] = []
    async with (
        client(["paid", "shipped"], first) as one,
        client(["shipped", "paid"], second) as two,
        client([ALL_TOPICS], wildcard) as three,
    ):
        await asyncio.gather(*(peer.wait_until_ready() for peer in (one, two, three)))
        for number in numbers:
            backbone.send_note("paid" if number % 3 else "shipped", number)
        events = (first, second, wildcard, finished)
        await until(lambda: all(len(seen) >= len(numbers) for seen in events))
    assert first == second == wildcard == started == numbers
    # The callbacks of this server run apart, so a slow one holds up nothing.
    assert finished != numbers


async def test_wire_format_matches_the_released_servers(backbone: Backbone) -> None:
    """The literals are what 1.0.1 sends. It parses the same bytes from us."""
    bridge = make_bridge(backbone)
    received = await collect(bridge)
    async with bridge:
        backbone.send('{"notifier_id":"old-server","topics":["paid"],"data":{"id":1,"name":"é"}}')
        backbone.send('{"notifier_id":"old-server","topics":["paid"],"data":null}')
        await until(lambda: received == [{"id": 1, "name": "é"}, None])
        await publish(bridge, {"id": 1, "name": "é"}, None)
    prefix = f'{{"notifier_id":"{bridge.id}","topics":["paid"],"data":'
    assert backbone.published == [prefix + '{"id":1,"name":"é"}}', prefix + "null}"]


@pytest.mark.parametrize("is_publish_only", [False, True])
def test_url_that_can_never_work_is_refused_at_once(*, is_publish_only: bool) -> None:
    with pytest.raises(ValueError, match="Unsupported backend"):
        EventBroadcaster("unknown://host", EventNotifier(), is_publish_only=is_publish_only)


async def test_url_that_a_custom_transport_refuses_is_not_retried() -> None:
    def refuse(url: str) -> Broadcast:
        raise ValueError(url)

    bridge = EventBroadcaster("unknown://host", EventNotifier(), broadcast_type=refuse)
    with pytest.raises(ValueError, match="unknown"):
        await bridge.connect()
    assert bridge.get_reader_task() is None
    await bridge.close()


async def test_cancelled_first_listener_leaves_no_reader(backbone: Backbone) -> None:
    release = asyncio.Event()

    class Slow(FakeConnection):
        @override
        async def connect(self) -> None:
            await release.wait()
            await super().connect()

    bridge = make_bridge(backbone, Slow)
    listener = asyncio.create_task(bridge.connect())
    await until(bridge.get_reader_task)
    # Sharing does not wait for the connecting reader.
    async with asyncio.timeout(1), bridge.get_sharing_context():
        pass
    listener.cancel()
    await asyncio.wait({listener})
    assert listener.cancelled()
    assert bridge.get_reader_task() is None
    release.set()
    async with bridge:
        assert backbone.readers


async def test_waiting_for_the_reader_neither_stops_it_nor_is_cancelled_by_it(
    backbone: Backbone,
) -> None:
    bridge = make_bridge(backbone)
    async with bridge:
        cancelled = asyncio.create_task(bridge.wait_until_done())
        waiting = asyncio.create_task(bridge.wait_until_done())
        await asyncio.sleep(0.01)
        cancelled.cancel()
        await asyncio.wait({cancelled})
        assert bridge.is_connected
        assert not waiting.done()
    async with asyncio.timeout(1):
        await waiting


async def test_listener_cancelled_while_it_leaves_is_counted_out(backbone: Backbone) -> None:
    release = asyncio.Event()
    release.set()

    class Slow(FakeConnection):
        @override
        async def connect(self) -> None:
            await release.wait()
            await super().connect()

    backbone.cut()
    bridge = make_bridge(backbone, Slow, max_retries=1)
    await bridge.connect()
    await bridge.wait_until_done()
    release.clear()
    backbone.restore()
    second = asyncio.create_task(bridge.connect())
    await asyncio.sleep(0.01)
    # The second listener is still connecting.
    leaving = asyncio.create_task(bridge.close())
    await asyncio.sleep(0.01)
    leaving.cancel()
    await asyncio.wait({leaving})
    release.set()
    await second
    assert bridge.is_connected
    await bridge.close()
    # The recovery from the failed first attempt may still run, and keeps the reader.
    await until(lambda: bridge.get_reader_task() is None)


async def test_failed_subscribe_hook_leaves_nothing_shared(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)

    async def failing(_subscriber_id: str, _topics: list[str]) -> None:
        msg = "the hook failed"
        raise RuntimeError(msg)

    bridge.notifier.register_subscribe_event(failing)
    with pytest.raises(RuntimeError, match="the hook failed"):
        await bridge.connect()
    assert bridge.get_reader_task() is None
    await publish(bridge, 1)
    assert backbone.published == []


@pytest.mark.parametrize("flapping", [False, True], ids=["unreachable", "sessions end at once"])
async def test_reader_gives_up_after_max_retries(backbone: Backbone, *, flapping: bool) -> None:
    backbone.flapping = flapping
    backbone.up = flapping
    bridge = make_bridge(backbone, max_retries=3)
    gave_up: list[bool] = []

    async def failing() -> None:
        msg = "private hook detail"
        raise RuntimeError(msg)

    async def hook() -> None:
        reader = bridge.get_reader_task()
        gave_up.append(reader is not None and reader.done())

    async def removed() -> None:
        pytest.fail("The hook was removed")

    remove = bridge.on_give_up(removed)
    bridge.on_give_up(await_a_cancelled_task)
    bridge.on_give_up(failing)
    bridge.on_give_up(hook)
    remove()
    remove()
    async with bridge:
        await bridge.wait_until_done()
        assert backbone.attempts == 3
        # The hook runs before the reader ends, which may close connections.
        assert gave_up == [False]
        # The next listener tries again.
        backbone.flapping = False
        backbone.restore()
        async with bridge:
            assert backbone.readers


async def test_give_up_hooks_wait_for_a_slow_disconnect_hook(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, max_retries=1)
    release = asyncio.Event()
    frozen: list[bool] = []

    async def freeze() -> None:
        await release.wait()
        frozen.append(True)

    async def thaw() -> None:
        frozen.append(False)

    bridge.on_disconnect(freeze)
    bridge.on_give_up(thaw)
    async with bridge:
        backbone.cut()
        await until(lambda: bridge.gap_count)
        await asyncio.sleep(0.02)
        release.set()
        await bridge.wait_until_done()
    assert frozen == [True, False]


async def test_reader_started_directly_is_returned_after_it_gave_up(backbone: Backbone) -> None:
    backbone.cut()
    bridge = make_bridge(backbone, max_retries=1)
    reader = await bridge.start_reader_task()
    async with asyncio.timeout(1):
        await reader
    # Otherwise the timer that sends held broadcasts could start a task while the loop closes.
    await bridge.close()


async def test_give_up_hook_outlives_the_last_client(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, max_retries=1)
    hooks = Hooks(bridge)
    finished = asyncio.Event()

    async def disconnect_clients() -> None:
        # A client's connection leaves the bridge in the task that serves it.
        await asyncio.create_task(bridge.close())
        await asyncio.sleep(0.01)
        finished.set()

    remove = bridge.on_give_up(disconnect_clients)
    await bridge.connect()
    backbone.cut()
    await until(finished.is_set)
    await until(lambda: bridge.get_reader_task() is None)
    remove()
    backbone.restore()
    # The gap ended with the last client, as it does for a reader that is stopped.
    async with bridge:
        assert bridge.is_connected
        await asyncio.sleep(0.02)
        assert hooks.calls == ["lost"]


async def test_time_to_close_a_connection_does_not_count_as_a_session(backbone: Backbone) -> None:
    class SlowToClose(FakeConnection):
        @override
        async def disconnect(self) -> None:
            await asyncio.sleep(MIN_SESSION_SECONDS)
            await super().disconnect()

    backbone.flapping = True
    bridge = make_bridge(backbone, SlowToClose, max_retries=1)
    async with bridge:
        await bridge.wait_until_done()
        assert backbone.attempts == 1


async def test_session_that_carried_a_message_resets_the_attempts(backbone: Backbone) -> None:
    bridge = make_bridge(backbone, max_retries=2)
    received = await collect(bridge)
    async with bridge:
        for number in range(4):
            await until(lambda: backbone.readers)
            backbone.send_note("paid", number)
            await until(lambda number=number: number in received)
            backbone.drop_readers()
            await until(lambda: not backbone.readers)
        await until(lambda: backbone.readers)


async def test_session_without_messages_lasts_and_resets_the_attempts(
    backbone: Backbone, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("fastapi_websocket_pubsub.event_broadcaster.MIN_SESSION_SECONDS", 0.05)
    bridge = make_bridge(backbone, max_retries=1, operation_timeout=0.05)
    async with bridge:
        await until(lambda: backbone.readers)
        await asyncio.sleep(0.15)
        assert backbone.attempts == 1
        backbone.drop_readers()
        await until(lambda: backbone.attempts == 2)


async def test_unsubscribing_over_a_silent_connection_does_not_block_the_reader(
    backbone: Backbone,
) -> None:
    class Silent(FakeConnection):
        @override
        @asynccontextmanager
        async def subscribe(self, channel: str) -> "AsyncGenerator[AsyncIterator[Event]]":
            async with super().subscribe(channel) as events:
                try:
                    yield events
                finally:
                    await asyncio.Event().wait()

    bridge = make_bridge(backbone, Silent, operation_timeout=0.05)
    async with bridge:
        await until(lambda: backbone.readers)
        backbone.drop_readers()
        await until(lambda: backbone.attempts == 2)


async def test_slow_or_failing_subscriber_does_not_stop_the_reader(backbone: Backbone) -> None:
    bridge = make_bridge(backbone)
    release = asyncio.Event()
    received: list[object] = []

    async def receive(_subscription: "Subscription", data: object) -> None:
        if data == "slow":
            await release.wait()
        if data == "bad":
            msg = "private callback detail"
            raise RuntimeError(msg)
        received.append(data)

    await bridge.notifier.subscribe("local", "paid", receive)
    async with bridge:
        for data in ["slow", "bad", "good"]:
            backbone.send_note("paid", data)
        await until(lambda: received == ["good"])
        attempts = backbone.attempts
        backbone.drop_readers()
        await until(lambda: backbone.attempts > attempts)
        assert received == ["good"]
        release.set()
    await until(lambda: received == ["good", "slow"])


async def test_clients_stay_connected_during_an_outage(
    app: "FastAPI", uri: str, backbone: Backbone
) -> None:
    bridge = make_bridge(backbone)
    endpoint = PubSubEndpoint(broadcaster=bridge, ignore_broadcaster_disconnected=False)
    endpoint.register_route(app)
    received: asyncio.Queue[object] = asyncio.Queue()
    disconnects: list[object] = []

    async def receive(topic: str, data: object) -> None:
        await received.put((topic, data))

    async def on_disconnect(channel: object) -> None:
        disconnects.append(channel)

    async with PubSubClient(
        ["paid"], receive, server_uri=uri, on_disconnect=[on_disconnect]
    ) as client:
        await client.wait_until_ready()
        backbone.cut()
        attempts = backbone.attempts
        await until(lambda: backbone.attempts > attempts + 1)
        backbone.restore()
        await until(lambda: backbone.readers)
        backbone.send_note("paid", 1)
        async with asyncio.timeout(5):
            assert await received.get() == ("paid", 1)
        assert disconnects == []


async def test_publish_only_context_and_url_constructor() -> None:
    only = EventBroadcaster("memory://", EventNotifier(), is_publish_only=True)
    async with only:
        assert only.get_reader_task() is None
    endpoint = PubSubEndpoint(broadcaster="memory://")
    await endpoint.publish("orders")
    assert endpoint.broadcaster is not None
    assert endpoint.broadcaster.get_reader_task() is None


async def test_a_new_listener_does_not_wait_for_the_last_reader_to_close(
    backbone: Backbone,
) -> None:
    hang_up = asyncio.Event()

    class SlowToClose(FakeConnection):
        @override
        async def disconnect(self) -> None:
            await hang_up.wait()
            await super().disconnect()

    bridge = make_bridge(backbone, SlowToClose)
    received = await collect(bridge)
    await bridge.connect()
    first = bridge.get_reader_task()
    assert first is not None
    closing = asyncio.create_task(bridge.close())
    await until(lambda: bridge.get_reader_task() is None)
    async with asyncio.timeout(1):
        await bridge.connect()
    assert not first.done()
    backbone.send_note("paid", 1)
    hang_up.set()
    await closing
    assert first.cancelled()
    await until(lambda: received == [1])
    assert bridge.is_connected
    assert bridge.listening_broadcast_channel is not None
    await bridge.close()
    assert backbone.open_connections == 0


class HeldBack(EventBroadcaster):
    """Await something before each delivery, as an override may."""

    released: asyncio.Event

    @override
    async def receive_broadcast(self, notification: BroadcastNotification) -> None:
        await self.released.wait()
        await super().receive_broadcast(notification)


@pytest.mark.parametrize("bridge_class", [EventBroadcaster, HeldBack])
async def test_an_event_in_progress_is_finished_after_the_last_listener_left(
    backbone: Backbone, caplog: pytest.LogCaptureFixture, bridge_class: type[EventBroadcaster]
) -> None:
    bridge = make_bridge(backbone, bridge_class=bridge_class)
    release = asyncio.Event()
    if isinstance(bridge, HeldBack):
        bridge.released = release
    finished: list[object] = []

    async def receive(_subscription: "Subscription", data: object) -> None:
        await release.wait()
        finished.append(data)

    await bridge.notifier.subscribe("local", "paid", receive)
    await bridge.connect()
    backbone.send_note("paid", 1)
    await asyncio.sleep(0.01)
    leaving = asyncio.create_task(bridge.close())
    await until(lambda: bridge.get_reader_task() is None)
    backbone.send_note("paid", "sent while nobody listens")
    await asyncio.sleep(0.01)
    assert not leaving.done()
    release.set()
    await leaving
    assert finished == [1]
    assert "WARNING" not in caplog.text


async def test_a_listener_that_arrives_while_callbacks_finish_gets_each_event_once(
    backbone: Backbone,
) -> None:
    bridge = make_bridge(backbone)
    release = asyncio.Event()
    started: list[object] = []
    finished: list[object] = []

    async def receive(_subscription: "Subscription", data: object) -> None:
        started.append(data)
        if data == "slow":
            await release.wait()
        finished.append(data)

    await bridge.notifier.subscribe("local", "paid", receive)
    await bridge.connect()
    backbone.send_note("paid", "slow")
    await until(lambda: started)
    leaving = asyncio.create_task(bridge.close())
    await until(lambda: bridge.get_reader_task() is None)
    async with asyncio.timeout(1):
        await bridge.connect()
    numbers = list(range(100))
    for number in numbers:
        backbone.send_note("paid", number)
    await until(lambda: len(finished) >= len(numbers))
    assert not leaving.done()
    release.set()
    await leaving
    assert bridge.is_connected
    await bridge.close()
    assert started == ["slow", *numbers]
    assert finished == [*numbers, "slow"]


async def test_an_event_held_back_for_too_long_does_not_keep_the_reader(
    backbone: Backbone,
) -> None:
    bridge = make_bridge(backbone, bridge_class=HeldBack, operation_timeout=0.1)
    assert isinstance(bridge, HeldBack)
    bridge.released = asyncio.Event()
    received = await collect(bridge)
    async with asyncio.timeout(5):
        async with bridge:
            backbone.send_note("paid", 1)
            await asyncio.sleep(0.01)
    assert received == []
    assert backbone.open_connections == 0


async def test_a_burst_is_read_without_waiting_for_other_tasks(backbone: Backbone) -> None:
    """A reader that falls behind on a busy event loop loses events with the connection."""
    bridge = make_bridge(backbone)
    received = await collect(bridge)
    async with bridge:
        for number in range(1000):
            backbone.send_note("paid", number)
        for _ in range(5):
            await asyncio.sleep(0)
        assert all(queue.empty() for queue in backbone.readers)
        await until(lambda: received == [*range(1000)])


async def test_callbacks_that_do_not_finish_are_cancelled_with_one_warning(
    backbone: Backbone, caplog: pytest.LogCaptureFixture
) -> None:
    bridge = make_bridge(backbone, operation_timeout=0.1)
    release = asyncio.Event()
    started: list[object] = []
    cancelled: list[object] = []

    async def receive(_subscription: "Subscription", data: object) -> None:
        started.append(data)
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.append(data)
            if data == "stubborn":
                await release.wait()
            raise

    await bridge.notifier.subscribe("local", "paid", receive)
    async with asyncio.timeout(5):
        async with bridge:
            for data in (1, 2, "stubborn"):
                backbone.send_note("paid", data)
            await until(lambda: len(started) == 3)
        assert sorted(cancelled, key=str) == [1, 2, "stubborn"]
    release.set()
    [warning] = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert "3" in warning
    assert "0.1 seconds" in warning


@pytest.mark.parametrize("reads", [True, False])
async def test_connections_end_with_the_reader(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch, *, reads: bool
) -> None:
    monkeypatch.setattr("fastapi_websocket_pubsub.pub_sub_server.CLOSE_TIMEOUT", 0.1)
    backbone = Backbone()
    bridge = make_bridge(backbone, max_retries=1, notifier=WebSocketRpcEventNotifier())
    ended = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        ended.set()

    endpoint = PubSubEndpoint(
        broadcaster=bridge, on_disconnect=[on_disconnect], ignore_broadcaster_disconnected=False
    )
    endpoint.register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("subscribe", topics=["orders"]) is True
        if not reads:
            peer.socket.transport.pause_reading()
            for _ in range(20):
                # Random, so that compression does not make it fit in the buffers of the sockets.
                await bridge.receive_broadcast(
                    BroadcastNotification(
                        notifier_id="other", topics=["orders"], data=secrets.token_hex(500_000)
                    )
                )
            await asyncio.sleep(0.1)
        backbone.cut()
        if reads:
            assert await peer.closed() == (1013, "the server lost its broadcaster")
        async with asyncio.timeout(3):
            await ended.wait()
        if not reads:
            peer.socket.transport.abort()
    await until(lambda: bridge.get_reader_task() is None)


async def test_clients_outlive_the_reader_by_default(app: "FastAPI", uri: str) -> None:
    backbone = Backbone()
    bridge = make_bridge(backbone, max_retries=1, notifier=WebSocketRpcEventNotifier())
    PubSubEndpoint(broadcaster=bridge).register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("ping") == "pong"
        backbone.cut()
        await bridge.wait_until_done()
        await asyncio.sleep(0.02)
        assert await peer.call("ping") == "pong"


async def test_a_cancelled_endpoint_ends_as_cancelled_while_its_connection_closes(
    app: "FastAPI", uri: str
) -> None:
    backbone = Backbone()
    bridge = make_bridge(backbone, max_retries=1, notifier=WebSocketRpcEventNotifier())
    closing = asyncio.Event()
    release = asyncio.Event()
    serving: list[asyncio.Task[None]] = []

    async def on_disconnect(_channel: "RpcChannel") -> None:
        closing.set()
        await release.wait()

    endpoint = PubSubEndpoint(
        broadcaster=bridge, on_disconnect=[on_disconnect], ignore_broadcaster_disconnected=False
    )

    @app.websocket("/pubsub")
    async def route(websocket: WebSocket) -> None:
        serving.append(asyncio.create_task(endpoint.main_loop(websocket)))
        await asyncio.wait(serving)

    async with asyncio.timeout(5), open_peer(uri) as peer:
        assert await peer.call("ping") == "pong"
        backbone.cut()
        assert await peer.closed() == (1013, "the server lost its broadcaster")
        await closing.wait()
        await asyncio.sleep(0.02)
        serving[0].cancel()
        await asyncio.sleep(0.02)
        release.set()
        await asyncio.wait(serving)
    assert serving[0].cancelled()


@pytest.mark.parametrize("ignore", [True, False])
async def test_clients_get_a_close_frame_when_the_server_shuts_down(
    app: "FastAPI", *, ignore: bool
) -> None:
    bridge = make_bridge(Backbone(), notifier=WebSocketRpcEventNotifier())
    PubSubEndpoint(broadcaster=bridge, ignore_broadcaster_disconnected=ignore).register_route(app)
    config = uvicorn.Config(app, ws="websockets-sansio", lifespan="off", log_config=None)
    server = uvicorn.Server(config)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        await until(lambda: server.started)
        async with open_peer(f"ws://127.0.0.1:{listener.getsockname()[1]}/pubsub") as peer:
            assert await peer.call("ping") == "pong"
            server.should_exit = True
            assert (await peer.closed())[0] == 1012
        await serving
    assert bridge.get_reader_task() is None


async def test_a_publish_only_endpoint_does_not_depend_on_the_reader_of_another(
    app: "FastAPI", uri: str
) -> None:
    bridge = make_bridge(Backbone(), is_publish_only=True)
    endpoint = PubSubEndpoint(broadcaster=bridge, ignore_broadcaster_disconnected=False)
    endpoint.register_route(app)
    listening = bridge.get_listening_context()
    await listening.__aenter__()
    async with open_peer(uri) as peer:
        assert await peer.call("ping") == "pong"
        await listening.__aexit__()
        assert bridge.get_reader_task() is None
        await asyncio.sleep(0.02)
        assert await peer.call("ping") == "pong"
