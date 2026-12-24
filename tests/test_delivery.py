"""Delivery to RPC peers: isolation, order, limits and cleanup."""

import asyncio
import json
import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import WebSocket
from fastapi_websocket_rpc import (
    RpcChannel,
    RpcChannelClosedException,
    RpcMethodsBase,
    SimpleWebSocket,
)
from pydantic import BaseModel, model_serializer
from typing_extensions import override
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from fastapi_websocket_pubsub import ALL_TOPICS, PubSubClient, PubSubEndpoint, Subscription
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    DeliveryLimits,
    PendingDeliveries,
    WebSocketRpcEventNotifier,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi_websocket_rpc.schemas import RpcMessage

SHORT = 0.1
# What an application may keep for each connection, such as the tenant for its logs.
tenant: ContextVar[str] = ContextVar("tenant", default="none")


class Socket(SimpleWebSocket["RpcMessage", object]):
    """Record how the connection was closed. Peers in this file get events by callback."""

    def __init__(self) -> None:
        self.closed_with: list[tuple[int, str]] = []

    @override
    async def connect(self, uri: str, **connect_kwargs: Any) -> None:
        pass

    @override
    async def send(self, msg: "RpcMessage") -> None:
        pass

    @override
    async def recv(self) -> None:
        pass

    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with.append((code, reason))


class HangingSocket(Socket):
    @override
    async def close(self, code: int = 1000, reason: str = "") -> None:
        await asyncio.Event().wait()


class Peer(RpcChannel):
    """A connection whose peer acknowledges only while `reading` is set."""

    def __init__(
        self,
        notifier: WebSocketRpcEventNotifier,
        socket: Socket | None = None,
        *,
        reading: bool = True,
    ) -> None:
        transport = socket or Socket()
        super().__init__(RpcMethodsBase(), transport)
        self.closed_with = transport.closed_with
        self.reading = asyncio.Event()
        if reading:
            self.reading.set()
        self.sent: list[object] = []
        self.received: asyncio.Queue[object] = asyncio.Queue()

        async def leave(_channel: RpcChannel) -> None:
            await notifier.forget(self.id, self)

        self.register_disconnect_handler([leave])

    async def acknowledge(self, _subscription: Subscription, data: object) -> None:
        self.sent.append(data)
        waiters = [
            asyncio.create_task(self.reading.wait()),
            asyncio.create_task(self.wait_until_closed()),
        ]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        if self.isClosed():
            raise RpcChannelClosedException
        self.received.put_nowait(data)


async def join(
    notifier: WebSocketRpcEventNotifier, *, reading: bool = True, topics: str = "orders"
) -> Peer:
    peer = Peer(notifier, reading=reading)
    await notifier.subscribe(peer.id, topics, peer.acknowledge, peer)
    return peer


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


async def drain() -> None:
    """Let every task that can finish do so."""
    for _ in range(20):
        await asyncio.sleep(0)


async def test_peers_get_events_independently(caplog: pytest.LogCaptureFixture) -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(reply_timeout=SHORT * 5))
    stuck = await join(notifier, reading=False)
    fast = await join(notifier)
    async with asyncio.timeout(5):
        await notifier.notify("orders", 1)
        await notifier.notify("orders", 2)
        assert [await fast.received.get(), await fast.received.get()] == [1, 2]
    assert notifier.pending(stuck).messages == 2
    async with asyncio.timeout(5):
        await stuck.wait_until_closed()
    await drain()
    [(code, reason)] = stuck.closed_with
    assert code == 1013
    assert "acknowledge" in reason
    [line] = warnings(caplog)
    assert stuck.id in line
    assert "2 messages" in line
    assert "2 bytes" in line
    assert notifier.topics_of(stuck.id) == frozenset()
    assert notifier.pending(stuck) == PendingDeliveries(0, 0, 0.0)
    assert not fast.isClosed()


async def test_server_callbacks_are_still_awaited() -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = await join(notifier, reading=False)
    received: list[object] = []

    async def receive(_subscription: Subscription, data: object) -> None:
        await asyncio.sleep(0.01)
        received.append(data)

    await notifier.subscribe("local", "orders", receive)
    await notifier.notify("orders", {"count": 1})
    assert received == [{"count": 1}]
    await peer.close()


async def test_messages_reach_a_slow_peer_in_publish_order() -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = await join(notifier, reading=False)
    await notifier.subscribe(peer.id, "books", peer.acknowledge, peer)
    for number in range(500):
        await notifier.notify(["orders", "books"], number)
    peer.reading.set()
    async with asyncio.timeout(5):
        received = [await peer.received.get() for _ in range(1000)]
    assert received == [number for number in range(500) for _ in range(2)]
    assert peer.sent == received


async def test_message_does_not_overtake_those_waiting_to_be_sent() -> None:
    """A server's send waits while the connection is congested, all senders on one event."""
    wire: list[RpcMessage] = []
    writable = asyncio.Event()

    class CongestedSocket(Socket):
        @override
        async def send(self, msg: "RpcMessage") -> None:
            await writable.wait()
            wire.append(msg)

    notifier = WebSocketRpcEventNotifier()
    peer = Peer(notifier, CongestedSocket())
    methods = RpcEventServerMethods(notifier)
    methods._set_channel_(peer)
    assert await methods.subscribe(["orders"])
    await notifier.notify("orders", 1)
    await notifier.notify("orders", 2)
    await drain()
    # The third message is about to be sent when the connection has room again.
    await notifier.notify("orders", 3)
    writable.set()
    await drain()
    sent = [message.request for message in wire]
    assert [(request.arguments or {})["data"] for request in sent if request] == [1, 2, 3]
    await peer.close()


async def test_stuck_peer_gets_no_task_per_message() -> None:
    limits = DeliveryLimits(reply_timeout=None, max_pending_bytes=None)
    notifier = WebSocketRpcEventNotifier(limits)
    peer = await join(notifier, reading=False)
    before = len(asyncio.all_tasks())
    for number in range(1000):
        await notifier.notify("orders", number)
    await drain()
    assert notifier.pending(peer).messages == 1000
    # The waiting fakes start two tasks of their own for each message in flight.
    assert len(asyncio.all_tasks()) - before <= 3 * 32
    await peer.close()


async def test_publishing_in_a_loop_lets_a_quick_peer_keep_up() -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending=100))
    peer = await join(notifier)
    for number in range(1000):
        await notifier.notify("orders", number)
    await drain()
    assert not peer.isClosed()
    assert [peer.received.get_nowait() for _ in range(1000)] == list(range(1000))


async def test_slow_acknowledgements_reset_the_silence() -> None:
    """An old client acknowledges a burst one by one, for longer than the timeout in total."""
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(reply_timeout=SHORT * 3))
    peer = Peer(notifier)
    turn = asyncio.Lock()

    async def one_by_one(_subscription: Subscription, data: object) -> None:
        async with turn:
            await asyncio.sleep(SHORT / 2)
            peer.received.put_nowait(data)

    await notifier.subscribe(peer.id, "orders", one_by_one, peer)
    for number in range(12):
        await notifier.notify("orders", number)
    async with asyncio.timeout(5):
        assert [await peer.received.get() for _ in range(12)] == list(range(12))
    assert not peer.isClosed()


async def test_peer_that_goes_silent_after_an_acknowledgement_is_closed() -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(reply_timeout=SHORT))
    peer = Peer(notifier, reading=False)

    async def acknowledge_the_first(subscription: Subscription, data: object) -> None:
        if data == 0:
            await asyncio.sleep(SHORT / 2)
        else:
            await peer.acknowledge(subscription, data)

    await notifier.subscribe(peer.id, "orders", acknowledge_the_first, peer)
    await notifier.notify("orders", 0)
    await notifier.notify("orders", 1)
    async with asyncio.timeout(5):
        await peer.wait_until_closed()
    assert [code for code, _ in peer.closed_with] == [1013]


async def test_peer_is_not_silent_while_nothing_is_pending() -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(reply_timeout=SHORT))
    peer = await join(notifier)
    await notifier.notify("orders", 1)
    await peer.received.get()
    await asyncio.sleep(SHORT * 2)
    await notifier.notify("orders", 2)
    await peer.received.get()
    await drain()
    assert not peer.isClosed()


async def test_peer_past_max_pending_is_closed_once(caplog: pytest.LogCaptureFixture) -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending=3))
    peer = await join(notifier, reading=False)
    for number in range(3):
        await notifier.notify("orders", number)
    await drain()
    assert not peer.isClosed()
    for number in range(10):
        await notifier.notify("orders", number)
    await drain()
    assert [code for code, _ in peer.closed_with] == [1013]
    assert len(warnings(caplog)) == 1
    assert notifier.topics_of(peer.id) == frozenset()


async def test_peer_past_max_pending_bytes_is_closed() -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending_bytes=10))
    peer = await join(notifier, reading=False)
    # Bigger than the limit on its own, but nothing else is pending.
    await notifier.notify("orders", "x" * 100)
    await drain()
    pending = notifier.pending(peer)
    assert (pending.messages, pending.size) == (1, 1024 + len("orders") + 102)
    assert not peer.isClosed()
    await notifier.notify("orders", 1)
    await drain()
    assert [code for code, _ in peer.closed_with] == [1013]


async def test_acknowledged_data_no_longer_counts() -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending_bytes=2500))
    peer = Peer(notifier, reading=False)

    async def acknowledge_all_but_the_first(subscription: Subscription, data: object) -> None:
        if data == 0:
            await peer.acknowledge(subscription, data)

    await notifier.subscribe(peer.id, "orders", acknowledge_all_but_the_first, peer)
    # Two of them fit, and the first one stays pending.
    for number in range(5):
        await notifier.notify("orders", number)
        await drain()
    assert not peer.isClosed()
    assert notifier.pending(peer).size == 1024 + len("orders") + 1
    await peer.close()


@pytest.mark.parametrize("limit", [0, -1])
@pytest.mark.parametrize("name", ["reply_timeout", "max_pending", "max_pending_bytes"])
def test_limits_must_be_positive(name: str, limit: int) -> None:
    with pytest.raises(ValueError, match=name):
        DeliveryLimits(**{name: limit})


async def test_queued_event_keeps_the_data_of_its_publish() -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = await join(notifier)
    state = {"count": 1}
    await notifier.notify("orders", state)
    state["count"] = 2
    await notifier.notify("orders", state)
    assert [await peer.received.get(), await peer.received.get()] == [{"count": 1}, {"count": 2}]


async def test_data_is_encoded_once_per_publish() -> None:
    encoded = 0

    class Counted(BaseModel):
        @model_serializer
        def encode(self) -> dict[str, int]:
            nonlocal encoded
            encoded += 1
            return {"count": 1}

    notifier = WebSocketRpcEventNotifier()
    peers = [await join(notifier) for _ in range(5)]
    received: list[object] = []

    async def receive(_subscription: Subscription, data: object) -> None:
        received.append(data)

    await notifier.subscribe("local", "orders", receive)
    data = Counted()
    for peer in peers:
        await notifier.subscribe(peer.id, "books", peer.acknowledge, peer)
    await notifier.notify(["orders", "books"], data)
    assert [await peer.received.get() for peer in peers] == [{"count": 1}] * 5
    assert encoded == 1
    assert received[0] is data


async def test_data_that_is_no_json_still_reaches_server_callbacks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = await join(notifier)
    received: list[object] = []

    async def receive(_subscription: Subscription, data: object) -> None:
        received.append(data)

    await notifier.subscribe("local", "orders", receive)
    data = object()
    await notifier.notify("orders", data)
    await notifier.notify("orders", 1)
    assert await peer.received.get() == 1
    assert received == [data, 1]
    [record] = caplog.records
    assert record.levelno == logging.ERROR
    assert record.getMessage() == (
        "An event on ['orders'] was not sent to peers (PydanticSerializationError)"
    )


async def test_data_nested_too_deep_for_peers_still_reaches_server_callbacks(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = await join(notifier)
    received: list[object] = []

    async def receive(_subscription: Subscription, data: object) -> None:
        received.append(data)

    await notifier.subscribe("local", "orders", receive)
    # Pydantic writes this depth and does not read it.
    data: list[object] = []
    for _ in range(220):
        data = [data]
    await notifier.notify("orders", data)
    await notifier.notify("orders", 1)
    assert await peer.received.get() == 1
    assert received == [data, 1]
    [line] = warnings(caplog)
    assert "ValueError" in line


async def test_peer_that_leaves_is_no_error(caplog: pytest.LogCaptureFixture) -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = await join(notifier, reading=False)
    for number in range(100):
        await notifier.notify("orders", number)
    await drain()
    await peer.on_disconnect()
    await notifier.notify("orders", "late")
    await drain()
    assert warnings(caplog) == []
    assert len(peer.sent) == 32
    assert notifier.pending(peer).messages == 0


async def test_send_that_finds_the_connection_gone_ends_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = Peer(notifier)
    attempts = 0

    async def fail(_subscription: Subscription, _data: object) -> None:
        nonlocal attempts
        attempts += 1
        raise RpcChannelClosedException

    await notifier.subscribe(peer.id, "orders", fail, peer)
    for number in range(100):
        await notifier.notify("orders", number)
    await drain()
    assert peer.isClosed()
    assert attempts == 1
    assert warnings(caplog) == []
    assert notifier.topics_of(peer.id) == frozenset()


async def test_failed_delivery_does_not_stop_the_next(caplog: pytest.LogCaptureFixture) -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = Peer(notifier)

    async def picky(_subscription: Subscription, data: object) -> None:
        if data == 1:
            msg = "private detail"
            raise ValueError(msg)
        peer.received.put_nowait(data)

    await notifier.subscribe(peer.id, "orders", picky, peer)
    await notifier.notify("orders", 1)
    await notifier.notify("orders", 2)
    assert await peer.received.get() == 2
    assert not peer.isClosed()
    [line] = warnings(caplog)
    assert "ValueError" in line
    assert "private detail" not in line


async def test_delivery_that_ends_as_cancelled_is_settled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = WebSocketRpcEventNotifier()
    peer = Peer(notifier)

    async def cancelled(_subscription: Subscription, data: object) -> None:
        if data == 1:
            raise asyncio.CancelledError
        peer.received.put_nowait(data)

    await notifier.subscribe(peer.id, "orders", cancelled, peer)
    await notifier.notify("orders", 1)
    await notifier.notify("orders", 2)
    assert await peer.received.get() == 2
    await drain()
    assert notifier.pending(peer).messages == 0
    [line] = warnings(caplog)
    assert "CancelledError" in line


async def test_forget_drops_the_queue_of_a_connected_peer() -> None:
    notifier = Counting()
    peer = await join(notifier, reading=False)
    await notifier.subscribe("alias", "books", peer.acknowledge, peer)
    for number in range(40):
        await notifier.notify("orders", number)
    await notifier.notify("books", "kept")
    await drain()
    await notifier.forget(peer.id)
    assert notifier.pending(peer).messages == 33
    peer.reading.set()
    async with asyncio.timeout(5):
        received = [await peer.received.get() for _ in range(33)]
    assert received == [*range(32), "kept"]
    await drain()
    assert notifier.pending(peer) == PendingDeliveries(0, 0, 0.0)
    assert not peer.isClosed()
    assert notifier.lost == []


async def test_peer_whose_close_hangs_is_still_unsubscribed(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "fastapi_websocket_pubsub.websocket_rpc_event_notifier.CLOSE_TIMEOUT", SHORT
    )

    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending=1))
    peer = Peer(notifier, HangingSocket(), reading=False)
    await notifier.subscribe(peer.id, "orders", peer.acknowledge, peer)
    for number in range(5):
        await notifier.notify("orders", number)
    async with asyncio.timeout(5):
        while notifier.topics_of(peer.id):
            await notifier.notify("orders", "dropped")
            await asyncio.sleep(0.01)
    assert peer.sent == [0]
    assert len(warnings(caplog)) == 1


async def test_peers_that_come_and_go_leave_nothing_behind() -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending=5))
    kept = {name: len(value) for name, value in vars(notifier).items() if hasattr(value, "clear")}
    tasks = asyncio.all_tasks()
    for number in range(50):
        peer = await join(notifier, reading=number % 2 == 0)
        for _ in range(1 + number % 10):
            await notifier.notify("orders", number)
        await drain()
        await peer.close()
    await drain()
    assert {
        name: len(value) for name, value in vars(notifier).items() if hasattr(value, "clear")
    } == kept
    assert asyncio.all_tasks() == tasks


async def test_subclass_observes_deliveries_to_peers() -> None:
    delivered: list[object] = []

    class Observed(WebSocketRpcEventNotifier):
        @override
        async def deliver(self, subscription: Subscription, data: object) -> None:
            await super().deliver(subscription, data)
            delivered.append(data)

    notifier = Observed()
    peer = await join(notifier)
    await notifier.notify("orders", 1)
    await peer.received.get()
    await drain()
    assert delivered == [1]


class Counting(WebSocketRpcEventNotifier):
    """Keep what each lost peer had not acknowledged."""

    def __init__(self, limits: DeliveryLimits | None = None) -> None:
        super().__init__(limits)
        self.lost: list[tuple[str, int]] = []

    @override
    def undelivered(self, channel: RpcChannel, pending: PendingDeliveries) -> None:
        self.lost.append((channel.id, pending.messages))


@pytest.mark.parametrize("count", [1, 100])
async def test_subclass_observes_what_a_peer_that_left_did_not_get(count: int) -> None:
    notifier = Counting()
    peer = await join(notifier, reading=False)
    for number in range(count):
        await notifier.notify("orders", number)
    await drain()
    await peer.on_disconnect()
    await drain()
    assert notifier.lost == [(peer.id, count)]


async def test_subclass_observes_what_a_slow_peer_did_not_get() -> None:
    notifier = Counting(DeliveryLimits(max_pending=40))
    peer = await join(notifier, reading=False)
    for number in range(50):
        await notifier.notify("orders", number)
    await drain()
    assert peer.isClosed()
    assert notifier.lost == [(peer.id, 40)]


async def test_peer_that_got_everything_has_nothing_undelivered() -> None:
    notifier = Counting()
    peer = await join(notifier)
    await notifier.notify("orders", 1)
    await drain()
    await peer.on_disconnect()
    await drain()
    assert notifier.lost == []


async def test_failing_observer_of_undelivered_messages_stops_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Failing(WebSocketRpcEventNotifier):
        @override
        def undelivered(self, channel: RpcChannel, pending: PendingDeliveries) -> None:
            msg = "private detail"
            raise ValueError(msg)

    notifier = Failing(DeliveryLimits(max_pending=1))
    slow = await join(notifier, reading=False)
    fast = await join(notifier)
    for number in range(2):
        await notifier.notify("orders", number)
        await drain()
    assert slow.isClosed()
    assert notifier.topics_of(slow.id) == frozenset()
    assert [fast.received.get_nowait(), fast.received.get_nowait()] == [0, 1]
    [_, line] = warnings(caplog)
    assert "ValueError" in line
    assert "private detail" not in line


async def test_delivery_that_forgets_its_lost_peer_is_not_cancelled() -> None:
    class Forgetting(WebSocketRpcEventNotifier):
        forgotten = 0

        @override
        async def deliver(self, subscription: Subscription, data: object) -> None:
            try:
                await super().deliver(subscription, data)
            except RpcChannelClosedException:
                await self.forget(subscription.subscriber_id, subscription.channel)
                await asyncio.sleep(0)
                self.forgotten += 1

    notifier = Forgetting()
    # No endpoint here: only the notifier learns that the connection is gone.
    channel = RpcChannel(RpcMethodsBase(), Socket())

    async def lose(_subscription: Subscription, _data: object) -> None:
        await channel.close()
        raise RpcChannelClosedException

    await notifier.subscribe(channel.id, "orders", lose, channel)
    await notifier.notify("orders", 1)
    await drain()
    assert notifier.forgotten == 1
    assert notifier.topics_of(channel.id) == frozenset()


async def test_delivery_that_times_out_closes_the_peer(caplog: pytest.LogCaptureFixture) -> None:
    """A channel may have its own limit for a reply. The event is lost, so the peer resyncs."""
    notifier = WebSocketRpcEventNotifier()
    peer = Peer(notifier)

    async def expire(_subscription: Subscription, _data: object) -> None:
        raise TimeoutError

    await notifier.subscribe(peer.id, "orders", expire, peer)
    await notifier.notify("orders", 1)
    await drain()
    assert [code for code, _ in peer.closed_with] == [1013]
    assert len(warnings(caplog)) == 1


async def test_callback_that_outlives_its_connection_is_ended(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Long enough to close the connection before the first check, also on a loaded machine.
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(reply_timeout=SHORT * 5))
    peer = Peer(notifier)
    ended = asyncio.Event()

    async def hang(_subscription: Subscription, _data: object) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    await notifier.subscribe(peer.id, "orders", hang, peer)
    await notifier.notify("orders", 1)
    await drain()
    await peer.close()
    async with asyncio.timeout(5):
        await ended.wait()
    assert notifier.pending(peer).messages == 0
    assert warnings(caplog) == []


async def test_queued_delivery_sees_the_context_of_its_publisher() -> None:
    seen: list[tuple[object, str]] = []

    class Observed(WebSocketRpcEventNotifier):
        @override
        async def deliver(self, subscription: Subscription, data: object) -> None:
            seen.append((data, tenant.get()))
            await super().deliver(subscription, data)

    async def publish(name: str) -> None:
        tenant.set(name)
        await notifier.notify("orders", name)

    notifier = Observed()
    peer = await join(notifier, reading=False)
    # Only 32 are sent at once. The others wait until one of those is acknowledged.
    names = [f"publisher {number}" for number in range(100)]
    for name in names:
        await asyncio.create_task(publish(name))
    peer.reading.set()
    async with asyncio.timeout(5):
        for _ in names:
            await peer.received.get()
    assert seen == [(name, name) for name in names]


async def test_failing_unsubscribe_hook_does_not_keep_a_closed_peer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def fail(_identity: str, _topics: list[str]) -> None:
        msg = "private detail"
        raise ValueError(msg)

    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending=2))
    notifier.register_unsubscribe_event(fail)
    # No endpoint here: the notifier itself unsubscribes the peer after the close.
    channel = RpcChannel(RpcMethodsBase(), Socket())

    async def hang(_subscription: Subscription, _data: object) -> None:
        await asyncio.Event().wait()

    await notifier.subscribe(channel.id, "orders", hang, channel)
    await notifier.subscribe("alias", "books", hang, channel)
    await notifier.notify(["orders", "books"], 1)
    await notifier.notify("orders", 2)
    await drain()
    assert channel.isClosed()
    assert notifier.topics_of(channel.id) == frozenset()
    assert notifier.topics_of("alias") == frozenset()
    [_, *lines] = warnings(caplog)
    assert len(lines) == 2
    assert all("ValueError" in line and "private detail" not in line for line in lines)


@pytest.mark.parametrize(
    "limits", [DeliveryLimits(max_pending=1), DeliveryLimits(reply_timeout=SHORT)]
)
async def test_hooks_of_a_closed_peer_run_in_its_own_context(limits: DeliveryLimits) -> None:
    seen: list[tuple[str, str]] = []

    class Observed(WebSocketRpcEventNotifier):
        @override
        def undelivered(self, channel: RpcChannel, pending: PendingDeliveries) -> None:
            seen.append(("undelivered", tenant.get()))

    async def left(_channel: RpcChannel) -> None:
        seen.append(("disconnect", tenant.get()))

    async def unsubscribed(_identity: str, _topics: list[str]) -> None:
        seen.append(("unsubscribe", tenant.get()))

    async def enter() -> Peer:
        tenant.set("slow")
        peer = await join(notifier, reading=False, topics=ALL_TOPICS)
        peer.register_disconnect_handler([left])
        return peer

    async def publish() -> None:
        tenant.set("publisher")
        await notifier.notify("orders", 1)
        await notifier.notify("orders", 2)

    notifier = Observed(limits)
    notifier.register_unsubscribe_event(unsubscribed)
    slow = await asyncio.create_task(enter())
    await asyncio.create_task(publish())
    async with asyncio.timeout(5):
        await slow.wait_until_closed()
    await drain()
    assert sorted(seen) == [
        ("disconnect", "slow"),
        ("undelivered", "slow"),
        ("unsubscribe", "slow"),
    ]


async def test_hooks_of_a_slow_client_run_in_the_context_of_its_route(
    app: "FastAPI", uri: str
) -> None:
    left: list[str] = []

    async def record(_channel: RpcChannel) -> None:
        left.append(tenant.get())

    endpoint = PubSubEndpoint(on_disconnect=[record], delivery_limits=DeliveryLimits(max_pending=1))

    @app.websocket("/{name}/pubsub")
    async def serve(websocket: WebSocket, name: str) -> None:
        tenant.set(name)
        await endpoint.main_loop(websocket)

    async def ignore(topic: str, data: object) -> None:
        pass

    async with (
        connect(uri.replace("/pubsub", "/slow/pubsub")) as slow,
        PubSubClient(
            ["other"], ignore, server_uri=uri.replace("/pubsub", "/publisher/pubsub")
        ) as publisher,
    ):
        await subscribe_raw(slow)
        await publisher.wait_until_ready()
        async with asyncio.timeout(5):
            await publisher.publish(["orders"], 1)
            await publisher.publish(["orders"], 2)
            await slow.wait_closed()
        assert left == ["slow"]


async def subscribe_raw(websocket: ClientConnection) -> None:
    """Subscribe like a released client does, without a client that acknowledges."""
    request = {"method": "subscribe", "arguments": {"topics": ["orders"]}, "call_id": "1"}
    await websocket.send(json.dumps({"request": request, "response": None}))
    assert json.loads(await websocket.recv())["response"]["result"] is True


async def test_silent_connection_is_closed_and_others_get_events(app: "FastAPI", uri: str) -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(reply_timeout=SHORT * 5))
    endpoint = PubSubEndpoint(notifier=notifier)
    endpoint.register_route(app)
    received: asyncio.Queue[object] = asyncio.Queue()

    async def receive(topic: str, data: object) -> None:
        await received.put((topic, data))

    async with (
        connect(uri) as silent,
        PubSubClient(["orders"], receive, server_uri=uri) as client,
    ):
        await subscribe_raw(silent)
        await client.wait_until_ready()
        async with asyncio.timeout(5):
            await endpoint.publish("orders", {"count": 1})
            assert await received.get() == ("orders", {"count": 1})
        # Both clients are connected here. This one has the event and never acknowledges it.
        message = json.loads(await silent.recv())["request"]
        assert message["method"] == "notify"
        assert message["arguments"]["data"] == {"count": 1}
        assert set(message["arguments"]["subscription"]) == {
            "id",
            "subscriber_id",
            "topic",
            "notifier_id",
        }
        with pytest.raises(ConnectionClosed) as closed:
            await silent.recv()
        assert closed.value.rcvd is not None
        assert closed.value.rcvd.code == 1013
        await endpoint.publish("orders", 2)
        assert await received.get() == ("orders", 2)


async def test_order_holds_while_the_connection_is_congested(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    count = 600

    async def publish() -> None:
        for number in range(count):
            await endpoint.publish("orders", [number, "x" * 50_000])
            await asyncio.sleep(0)

    async with connect(uri, max_queue=1) as websocket, asyncio.TaskGroup() as tasks:
        await subscribe_raw(websocket)
        tasks.create_task(publish())
        received = []
        for _ in range(count):
            request = json.loads(await websocket.recv())["request"]
            received.append(request["arguments"]["data"][0])
            response = {"result": None, "result_type": "None", "call_id": request["call_id"]}
            await websocket.send(json.dumps({"request": None, "response": response}))
    assert received == list(range(count))


async def test_connection_that_stops_reading_is_unsubscribed(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The close frame cannot leave either while the peer reads nothing."""
    monkeypatch.setattr(
        "fastapi_websocket_pubsub.websocket_rpc_event_notifier.CLOSE_TIMEOUT", SHORT
    )
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(reply_timeout=SHORT))
    channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
    unsubscribed = asyncio.Event()

    async def observe(_identity: str, topics: list[str]) -> None:
        assert topics == ["orders"]
        unsubscribed.set()

    notifier.register_unsubscribe_event(observe)
    endpoint = PubSubEndpoint(notifier=notifier, on_connect=[channels.put])
    endpoint.register_route(app)
    async with connect(uri, max_queue=1, close_timeout=SHORT) as websocket:
        await subscribe_raw(websocket)
        channel = await channels.get()
        for _ in range(40):
            await endpoint.publish("orders", "x" * 1_000_000)
        async with asyncio.timeout(5):
            await channel.wait_until_closed()
            await unsubscribed.wait()
        assert notifier.topics_of(channel.id) == frozenset()


async def test_pending_size_counts_topics_and_messages() -> None:
    notifier = WebSocketRpcEventNotifier(DeliveryLimits(max_pending_bytes=100_000))
    small = await join(notifier, reading=False)
    long = await join(notifier, reading=False, topics="x" * 60_000)
    for _ in range(2):
        await notifier.notify("x" * 60_000)
    await drain()
    assert [code for code, _ in long.closed_with] == [1013]
    for _ in range(100):
        await notifier.notify("orders")
    await drain()
    assert [code for code, _ in small.closed_with] == [1013]
