"""Public type contract for embedding PubSub in a FastAPI application."""

from functools import partial
from typing import TYPE_CHECKING, assert_type

from broadcaster import Broadcast
from fastapi_websocket_rpc import WebSocketRpcClient
from tenacity import stop_after_attempt
from typing_extensions import override

from fastapi_websocket_pubsub import (
    BroadcastNotification,
    DeliveryLimits,
    EventBroadcaster,
    EventCallback,
    PendingDeliveries,
    PubSubClient,
    PubSubClientException,
    PubSubClientInvalidStateException,
    PubSubEndpoint,
    PubSubException,
    RpcEventClientMethods,
    Subscription,
    SubscriptionsRefusedError,
    WebSocketRpcEventNotifier,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi_websocket_rpc import RpcChannel


class CountingNotifier(WebSocketRpcEventNotifier):
    """Extend the notifier through its public methods only."""

    def __init__(self) -> None:
        super().__init__(DeliveryLimits(reply_timeout=30, max_pending=None))
        self.delivered = 0

    @override
    async def deliver(self, subscription: Subscription, data: object) -> None:
        await super().deliver(subscription, data)
        self.delivered += 1

    @override
    def undelivered(self, channel: "RpcChannel", pending: PendingDeliveries) -> None:
        super().undelivered(channel, pending)
        self.delivered -= pending.messages

    async def leave(self, subscriber_id: str, channel: "RpcChannel") -> None:
        """Check, inspect and remove one peer."""
        assert_type(self.topics_of(subscriber_id), frozenset[str])
        assert_type(self.pending(channel), PendingDeliveries)
        await self.restrict(["orders"], channel)
        await self.forget(subscriber_id, channel)


class OrdersBridge(EventBroadcaster):
    """Share only the events of one topic with other servers."""

    @override
    async def send_broadcast(self, notification: BroadcastNotification) -> None:
        if notification.topics == ["orders"]:
            await super().send_broadcast(notification)


async def consume(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)

    async def handle(topic: str, data: object) -> None:
        await endpoint.publish(topic, data)

    async def observe(subscription: Subscription, data: object) -> None:
        await handle(subscription.topic, data)

    async def observe_count(_subscription: Subscription, data: dict[str, int]) -> None:
        await handle("count", data["count"])

    callback: EventCallback = observe
    assert_type(await endpoint.subscribe("orders", callback), list[Subscription])
    assert_type(await endpoint.subscribe("counts", observe_count), list[Subscription])
    async with PubSubClient(["orders"], handle, server_uri=uri) as client:
        await client.wait_until_ready()
        assert_type((await client.publish(["events"])).result, bool)


class ClientMethods(RpcEventClientMethods):
    """Client methods with an option of the application."""

    def __init__(self, client: PubSubClient, *, greeting: str = "hello") -> None:
        super().__init__(client)
        self.greeting = greeting


class Application:
    """Use methods as callbacks, with the types of the application's data."""

    async def on_order(self, data: dict[str, int], topic: str = "") -> None:
        """Take data of a known shape."""

    async def on_connect(self, client: PubSubClient, channel: "RpcChannel") -> None:
        """Take a new connection."""

    async def on_disconnect(self, channel: "RpcChannel") -> None:
        """Take the end of a connection."""

    async def connect(self, uri: str) -> None:
        """Pass a class, a factory and callbacks held in variables."""
        connects = [self.on_connect]
        disconnects = [self.on_disconnect]
        client = PubSubClient(
            ["orders"],
            self.on_order,
            methods_class=ClientMethods,
            on_connect=connects,
            on_disconnect=disconnects,
        )
        await client.subscribe("refunds", self.on_order)
        attempts = {"stop": stop_after_attempt(3)}
        PubSubClient(retry_config=attempts)
        PubSubClient(retry_config=WebSocketRpcClient.DEFAULT_RETRY_CONFIG)
        PubSubClient(methods_class=partial(ClientMethods, greeting="hi"), retry_config=False)
        PubSubClient(methods_class=lambda pubsub: ClientMethods(pubsub, greeting="hi"))
        assert_type(await client.wait_until_ready(), bool)
        client.start_client(uri)
        await client.disconnect()


async def outcome(client: PubSubClient) -> str:
    """Tell why a client stopped, with the exceptions of the package root."""
    try:
        await client.wait_until_ready()
        await client.wait_until_done()
    except SubscriptionsRefusedError:
        return "refused"
    except PubSubClientInvalidStateException:
        return "stopped"
    except PubSubClientException as error:
        assert_type(error, PubSubClientException)
        base: PubSubException = error
        return str(base)
    return "done"


async def count(*_args: object, **_event: object) -> int:
    """Return a value, which the library ignores wherever it takes a callback."""
    return 1


async def callbacks_with_a_result(bridge: EventBroadcaster, endpoint: PubSubEndpoint) -> None:
    """Pass the same function as every kind of callback."""
    callback: EventCallback = count
    await endpoint.subscribe("orders", callback)
    endpoint.notifier.add_channel_restriction(count)
    endpoint.notifier.register_subscribe_event(count)
    endpoint.notifier.register_unsubscribe_event(count)
    bridge.on_disconnect(count)
    bridge.on_reconnect(count)
    bridge.on_give_up(count)
    PubSubEndpoint(on_connect=[count], on_disconnect=[count], on_error=[count])
    client = PubSubClient(["orders"], count, on_connect=[count], on_disconnect=[count])
    await client.subscribe("refunds", count)


def make_transport(url: str) -> Broadcast:
    """Create the transport of the bridge."""
    return Broadcast(url)


def bridges(notifier: WebSocketRpcEventNotifier) -> None:
    """Pass a class, a function and a partial as the transport."""
    EventBroadcaster("memory://", notifier, broadcast_type=Broadcast)
    EventBroadcaster("memory://", notifier, broadcast_type=make_transport)
    EventBroadcaster("memory://", notifier, broadcast_type=partial(make_transport))
