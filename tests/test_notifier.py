import asyncio
from typing import TYPE_CHECKING

import pytest
from fastapi_websocket_rpc import RpcUtilityMethods, WebsocketRPCEndpoint

from fastapi_websocket_pubsub import ALL_TOPICS, EventNotifier, PubSubEndpoint
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods

if TYPE_CHECKING:
    from fastapi_websocket_pubsub import Subscription


async def test_lifecycle_callbacks_are_reentrant() -> None:
    notifier = EventNotifier()
    changes: list[tuple[str, list[str]]] = []

    async def subscribe(identity: str, topics: list[str]) -> None:
        changes.append((identity, topics))
        await notifier.unsubscribe(identity)

    async def unsubscribe(identity: str, topics: list[str]) -> None:
        changes.append((identity, topics))

    async def receive(_subscription: "Subscription", _data: object) -> None:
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

    async def slow(_subscription: "Subscription", _data: object) -> None:
        await release.wait()

    async def broken(_subscription: "Subscription", _data: object) -> None:
        raise ValueError

    async def fast(subscription: "Subscription", data: object) -> None:
        received.append((subscription.topic, data))
        release.set()

    await endpoint.subscribe("orders", slow)
    await endpoint.subscribe("orders", broken)
    await endpoint.notifier.subscribe("peer", "orders", fast)
    await endpoint.publish("orders", 42)
    assert received == [("orders", 42)]


async def test_wildcard_keeps_original_subscription_and_excludes_sender() -> None:
    notifier = EventNotifier()
    received: list[str] = []

    async def receive(subscription: "Subscription", _data: object) -> None:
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
