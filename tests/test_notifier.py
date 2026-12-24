import asyncio
import logging
import tracemalloc
from collections.abc import Sized
from typing import Any, cast

import pytest
from fastapi_websocket_rpc import (
    RpcChannel,
    RpcMethodsBase,
    RpcRefusedError,
    RpcUtilityMethods,
    WebsocketRPCEndpoint,
)
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from fastapi_websocket_rpc.websocket_rpc_endpoint import WebSocketSimplifier
from typing_extensions import override

from fastapi_websocket_pubsub import ALL_TOPICS, EventNotifier, PubSubEndpoint, Subscription
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods


async def test_lifecycle_callbacks_are_reentrant() -> None:
    notifier = EventNotifier()
    changes: list[tuple[str, list[str]]] = []

    async def subscribe(identity: str, topics: list[str]) -> None:
        changes.append((identity, topics))
        await notifier.unsubscribe(identity)

    async def unsubscribe(identity: str, topics: list[str]) -> None:
        changes.append((identity, topics))

    async def receive(_subscription: Subscription, _data: object) -> None:
        pytest.fail("Unsubscribed callback was called")

    notifier.register_subscribe_event(subscribe)
    notifier.register_unsubscribe_event(unsubscribe)
    await notifier.subscribe("local", "orders", receive)
    await notifier.notify("orders")
    assert changes == [("local", ["orders"])] * 2
    await notifier.unsubscribe("local", ["missing", "missing"])
    assert changes[-1] == ("local", ["missing", "missing"])


async def test_slow_subscriber_does_not_delay_other_subscribers() -> None:
    endpoint = PubSubEndpoint()
    release = asyncio.Event()
    received: list[tuple[str, object]] = []

    async def slow(_subscription: Subscription, _data: object) -> None:
        await release.wait()

    async def broken(_subscription: Subscription, _data: object) -> None:
        raise ValueError

    async def fast(subscription: Subscription, data: object) -> None:
        received.append((subscription.topic, data))
        release.set()

    await endpoint.subscribe("orders", slow)
    await endpoint.subscribe("orders", broken)
    await endpoint.notifier.subscribe("peer", "orders", fast)
    await endpoint.publish("orders", 42)
    assert received == [("orders", 42)]


async def test_callback_that_ends_as_cancelled_stops_nobody_else(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = EventNotifier()
    received: list[object] = []

    async def await_a_cancelled_task(_subscription: Subscription, _data: object) -> None:
        task = asyncio.create_task(asyncio.Event().wait())
        task.cancel()
        await task

    async def receive(_subscription: Subscription, data: object) -> None:
        await asyncio.sleep(0.01)
        received.append(data)

    await notifier.subscribe("broken", "orders", await_a_cancelled_task)
    await notifier.subscribe("local", "orders", receive)
    await notifier.notify("orders", 1)
    assert received == [1]
    assert (
        "Subscriber 'broken' callback for 'orders' failed (CallbackCancelledError)" in caplog.text
    )


async def test_names_are_quoted_in_log_lines(caplog: pytest.LogCaptureFixture) -> None:
    notifier = EventNotifier()

    async def fail(_subscription: Subscription, _data: object) -> None:
        raise ValueError

    await notifier.subscribe("peer\nid", ALL_TOPICS, fail)
    with caplog.at_level(logging.DEBUG):
        await notifier.notify("orders\nnext")
        await notifier.unsubscribe("peer\nid", "missing")
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 2
    assert not any("\n" in message for message in messages)


async def test_cancelled_publisher_cancels_the_callbacks_it_waits_for(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = EventNotifier()
    started = asyncio.Event()
    ended: list[type[BaseException]] = []

    async def hang(_subscription: Subscription, _data: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as error:
            ended.append(type(error))
            raise

    await notifier.subscribe("local", "orders", hang)
    publisher = asyncio.create_task(notifier.notify("orders"))
    await started.wait()
    publisher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await publisher
    assert ended == [asyncio.CancelledError]
    # The callback did not fail.
    assert not caplog.records


async def test_wildcard_keeps_original_subscription_and_excludes_sender() -> None:
    notifier = EventNotifier()
    received: list[str] = []

    async def receive(subscription: Subscription, _data: object) -> None:
        received.append(subscription.topic)

    [subscription] = await notifier.subscribe("local", ALL_TOPICS, receive)
    await notifier.notify("skip", notifier_id="local")
    await notifier.notify(["orders", "books"])
    assert subscription.topic == ALL_TOPICS
    assert received == ["orders", "books"]
    await notifier.unsubscribe("local", ALL_TOPICS)
    await notifier.notify("orders")
    assert len(received) == 2


def test_existing_methods_and_notifier_are_preserved() -> None:
    notifier = EventNotifier()
    methods = RpcEventServerMethods(notifier)
    rpc = WebsocketRPCEndpoint(methods)
    endpoint = PubSubEndpoint(endpoint=rpc)
    assert endpoint.methods is methods
    assert endpoint.notifier is notifier
    assert endpoint.endpoint is rpc
    with pytest.raises(ValueError, match="methods_class"):
        PubSubEndpoint(endpoint=rpc, methods_class=RpcEventServerMethods)
    with pytest.raises(ValueError, match="share a notifier"):
        PubSubEndpoint(endpoint=rpc, notifier=EventNotifier())
    with pytest.raises(ValueError, match="RpcEventServerMethods"):
        PubSubEndpoint(endpoint=WebsocketRPCEndpoint(RpcUtilityMethods()))


async def ignore(_subscription: Subscription, _data: object) -> None:
    pass


def rpc_channel() -> RpcChannel:
    """Make a channel to identify a peer; nothing in these tests sends on it."""
    transport = WebSocketSimplifier(cast("Any", None))
    return RpcChannel(RpcMethodsBase(), JsonSerializingWebSocket(transport))


async def test_topic_named_twice_is_delivered_once() -> None:
    notifier = EventNotifier()
    received: list[object] = []

    async def receive(_subscription: Subscription, data: object) -> None:
        received.append(data)

    first = await notifier.subscribe("local", ["orders", "orders", "books"], receive)
    second = await notifier.subscribe("local", ["books", "orders"], receive)
    assert [subscription.topic for subscription in first] == ["orders", "books"]
    assert [subscription.id for subscription in second] == [first[1].id, first[0].id]
    await notifier.notify("orders", 1)
    assert received == [1]


async def test_two_callbacks_of_one_subscriber_are_each_called_once() -> None:
    notifier = EventNotifier()
    received: list[str] = []

    async def first(_subscription: Subscription, _data: object) -> None:
        received.append("first")

    async def second(_subscription: Subscription, _data: object) -> None:
        received.append("second")

    for callback in (first, second, first, second):
        await notifier.subscribe("local", "orders", callback)
    await notifier.notify("orders")
    assert received == ["first", "second"]
    await notifier.unsubscribe("local", "orders")
    await notifier.notify("orders")
    assert len(received) == 2


async def test_all_topics_is_skipped_only_for_the_connection_that_holds_the_topic() -> None:
    notifier = EventNotifier()
    received: list[str] = []

    async def subscribe(name: str, topic: str, channel: RpcChannel | None) -> None:
        async def receive(_subscription: Subscription, _data: object) -> None:
            received.append(f"{name} {topic}")

        await notifier.subscribe("same", topic, receive, channel)

    # Two connections, and callbacks of this server.
    first, second = rpc_channel(), rpc_channel()
    await subscribe("first", "orders", first)
    await subscribe("first", ALL_TOPICS, first)
    await subscribe("second", ALL_TOPICS, second)
    await subscribe("server", "orders", None)
    await subscribe("server", ALL_TOPICS, None)
    await notifier.notify("orders")
    assert sorted(received) == [
        "first orders",
        f"second {ALL_TOPICS}",
        f"server {ALL_TOPICS}",
        "server orders",
    ]


async def test_peer_subscribing_again_gets_each_message_once() -> None:
    notifier = EventNotifier()
    received: list[int] = []

    async def subscribe(callback_id: int, channel: RpcChannel) -> None:
        async def receive(_subscription: Subscription, _data: object) -> None:
            received.append(callback_id)

        await notifier.subscribe("peer", "orders", receive, channel)

    # The RPC methods make a new callback for each call of the same peer.
    channel = rpc_channel()
    await subscribe(1, channel)
    await subscribe(2, channel)
    await notifier.notify("orders")
    assert received == [1]

    # A peer that connects again under its own ID, before its old connection is noticed as gone.
    await subscribe(3, rpc_channel())
    await notifier.notify("orders")
    assert received == [1, 1, 3]


async def test_unsubscribe_skips_unknown_topics_with_one_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = EventNotifier()
    received: list[str] = []

    async def receive(subscription: Subscription, _data: object) -> None:
        received.append(subscription.topic)

    async def clear(_identity: str, topics: list[str]) -> None:
        topics.clear()

    notifier.register_unsubscribe_event(clear)
    await notifier.subscribe("local", ["orders", "books"], receive)
    await notifier.subscribe("other", "news", receive)
    topics = ["missing", "orders", "news", "unknown"]
    with caplog.at_level(logging.DEBUG):
        await notifier.unsubscribe("local", topics)
    assert topics == ["missing", "orders", "news", "unknown"]
    [record] = caplog.records
    assert record.levelno == logging.DEBUG
    assert "3" in record.getMessage()
    await notifier.notify(["orders", "books", "news"])
    assert received == ["books", "news"]


async def test_subscribe_hook_cannot_change_the_callers_list() -> None:
    notifier = EventNotifier()

    async def clear(_identity: str, topics: list[str]) -> None:
        topics.clear()

    notifier.register_subscribe_event(clear)
    topics = ["orders"]
    await notifier.subscribe("local", topics, ignore)
    assert topics == ["orders"]


async def test_leaving_subscriber_reports_only_its_own_topics() -> None:
    notifier = EventNotifier()
    changes: list[tuple[str, list[str]]] = []

    async def observe(identity: str, topics: list[str]) -> None:
        changes.append((identity, topics))

    notifier.register_unsubscribe_event(observe)
    await notifier.subscribe("other", [f"topic-{number}" for number in range(1000)], ignore)
    await notifier.subscribe("local", ["orders", "books"], ignore)
    await notifier.unsubscribe("local")
    await notifier.unsubscribe("local")
    assert changes == [("local", ["orders", "books"]), ("local", [])]


async def test_peers_joining_and_leaving_leave_nothing_behind() -> None:
    notifier = EventNotifier()

    def sizes() -> dict[str, int]:
        return {k: len(v) for k, v in vars(notifier).items() if isinstance(v, Sized)}

    empty = sizes()
    for number in range(200):
        peer = f"peer-{number}"
        await notifier.subscribe(peer, [peer, "shared"], ignore, rpc_channel())
        await notifier.unsubscribe(peer, [peer] if number % 2 else None)
        await notifier.unsubscribe(peer)
    assert sizes() == empty


async def test_a_peer_with_many_topics_takes_little_memory() -> None:
    """Released versions take about 900 bytes for a topic of a subscriber."""
    notifier = EventNotifier()
    channel = RpcChannel(RpcMethodsBase(), cast("Any", None))
    topics = [f"topic-{number}" for number in range(2000)]

    async def callback(_subscription: Subscription, _data: object) -> None:
        pass

    tracemalloc.start()
    try:
        subscriptions = await notifier.subscribe("peer", topics, callback, channel)
        used, _ = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(subscriptions) == 2000
    assert used / 2000 < 1000


async def test_peer_that_left_during_the_permission_check_is_not_subscribed() -> None:
    notifier = EventNotifier()
    channel = rpc_channel()
    received: list[object] = []

    async def receive(_subscription: Subscription, data: object) -> None:
        received.append(data)

    async def check(_topics: list[str], channel: RpcChannel) -> None:
        await channel.on_disconnect()

    notifier.add_channel_restriction(check)
    assert await notifier.subscribe("peer", "orders", receive, channel) == []
    await notifier.notify("orders", 1)
    assert received == []


async def test_dumped_subscription_does_not_name_the_channel() -> None:
    notifier = EventNotifier()
    channel = rpc_channel()
    [subscription] = await notifier.subscribe("peer", "orders", ignore, channel)
    assert subscription.channel is channel
    assert subscription.model_dump(exclude={"callback"}) == {
        "id": subscription.id,
        "subscriber_id": "peer",
        "topic": "orders",
        "notifier_id": None,
    }


async def test_restrictions_can_be_checked_without_a_call() -> None:
    notifier = EventNotifier()
    channel = rpc_channel()
    checked: list[tuple[list[str], RpcChannel]] = []

    async def check(topics: list[str], channel: RpcChannel) -> None:
        checked.append((topics, channel))
        if "private" in topics:
            raise PermissionError

    notifier.add_channel_restriction(check)
    await notifier.restrict("orders", channel)
    with pytest.raises(RpcRefusedError):
        await notifier.restrict(["orders", "private"], channel)
    assert checked == [(["orders"], channel), (["orders", "private"], channel)]


async def test_restriction_can_take_topics_out_of_a_call() -> None:
    notifier = EventNotifier()
    received: list[str] = []
    seen: list[list[str]] = []

    async def receive(subscription: Subscription, _data: object) -> None:
        received.append(subscription.topic)

    async def drop_private(topics: list[str], _channel: RpcChannel) -> None:
        topics.remove("private")

    async def observe(topics: list[str], _channel: RpcChannel) -> None:
        seen.append(topics.copy())

    notifier.add_channel_restriction(drop_private)
    notifier.add_channel_restriction(observe)
    topics = ["orders", "private"]
    await notifier.subscribe("peer", topics, receive, rpc_channel())
    assert notifier.topics_of("peer") == {"orders"}
    await notifier.subscribe("local", "private", receive)
    await notifier.notify(topics, channel=rpc_channel())
    assert received == ["orders"]
    assert seen == [["orders"], ["orders"]]
    assert topics == ["orders", "private"]


async def test_restriction_gives_its_own_reason(caplog: pytest.LogCaptureFixture) -> None:
    notifier = EventNotifier()
    refusal = RpcRefusedError("the token does not cover these topics", 4001)

    async def check(_topics: list[str], _channel: RpcChannel) -> None:
        raise refusal

    notifier.add_channel_restriction(check)
    with pytest.raises(RpcRefusedError) as refused:
        await notifier.subscribe("peer", "orders", ignore, rpc_channel())
    assert refused.value is refusal
    assert caplog.records == []
    assert notifier.topics_of("peer") == frozenset()


async def test_other_restriction_errors_become_a_generic_refusal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    notifier = EventNotifier()
    received: list[object] = []

    async def receive(_subscription: Subscription, data: object) -> None:
        received.append(data)

    async def check(_topics: list[str], _channel: RpcChannel) -> None:
        msg = "private detail"
        raise PermissionError(msg)

    notifier.add_channel_restriction(check)
    await notifier.subscribe("local", "orders", receive)
    with pytest.raises(RpcRefusedError) as refused:
        await notifier.notify("orders", 1, channel=rpc_channel())
    assert refused.value.reason == "the server refused these topics"
    assert refused.value.code == 1008
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__
    assert received == []
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert "PermissionError" in record.getMessage()
    assert "private detail" not in record.getMessage()


async def test_topics_of_a_subscriber() -> None:
    notifier = EventNotifier()
    await notifier.subscribe("local", ["orders", "books"], ignore)
    held = notifier.topics_of("local")
    await notifier.unsubscribe("local", "books")
    assert held == {"orders", "books"}
    assert notifier.topics_of("local") == {"orders"}
    assert notifier.topics_of("unknown") == frozenset()


async def test_forget_keeps_what_a_newer_connection_subscribed() -> None:
    notifier = EventNotifier()
    released: list[tuple[str, list[str]]] = []
    received: list[str] = []

    async def observe(identity: str, topics: list[str]) -> None:
        released.append((identity, topics))

    async def receive(subscription: "Subscription", _data: object) -> None:
        received.append(subscription.topic)

    notifier.register_unsubscribe_event(observe)
    old, new = rpc_channel(), rpc_channel()
    await notifier.subscribe("peer", ["orders", "books"], receive, old)
    await notifier.subscribe("peer", ["orders"], receive, new)
    await notifier.forget("peer", old)
    await notifier.notify(["orders", "books"])
    assert received == ["orders"]
    await notifier.forget("peer", new)
    await notifier.forget("peer")
    assert notifier.topics_of("peer") == frozenset()
    assert released == [("peer", ["books"]), ("peer", ["orders"]), ("peer", [])]


async def test_subclass_observes_every_delivery() -> None:
    delivered: list[tuple[str, str, object]] = []

    class Observed(EventNotifier):
        @override
        async def deliver(self, subscription: Subscription, data: object) -> None:
            await super().deliver(subscription, data)
            delivered.append((subscription.subscriber_id, subscription.topic, data))

    async def broken(_subscription: Subscription, _data: object) -> None:
        raise ValueError

    notifier = Observed()
    await notifier.subscribe("direct", "orders", ignore)
    await notifier.subscribe("wildcard", ALL_TOPICS, ignore)
    await notifier.subscribe("broken", "orders", broken)
    await notifier.notify("orders", 1)
    assert sorted(delivered) == [("direct", "orders", 1), ("wildcard", "orders", 1)]


async def test_long_names_from_peers_are_cut_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    notifier = EventNotifier()

    async def fail(_subscription: Subscription, _data: object) -> None:
        raise ValueError

    await notifier.subscribe("p" * 10_000, ALL_TOPICS, fail)
    with caplog.at_level(logging.DEBUG):
        await notifier.notify("x" * 10_000)
        await notifier.unsubscribe("p" * 10_000, "missing")
    messages = [record.getMessage() for record in caplog.records]
    assert ["ppp" in message for message in messages] == [True, True]
    assert "xxx" in messages[0]
    assert max(map(len, messages)) < 500
