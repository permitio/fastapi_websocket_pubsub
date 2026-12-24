"""Public type contract for embedding PubSub in a FastAPI application."""

from typing import TYPE_CHECKING, assert_type

from typing_extensions import override

from fastapi_websocket_pubsub import (
    PubSubClient,
    PubSubEndpoint,
    Subscription,
)
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import (
    DeliveryLimits,
    PendingDeliveries,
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

    async def leave(self, subscriber_id: str, channel: "RpcChannel") -> None:
        """Check, inspect and remove one peer."""
        assert_type(self.topics_of(subscriber_id), frozenset[str])
        assert_type(self.pending(channel), PendingDeliveries)
        await self.restrict(["orders"], channel)
        await self.forget(subscriber_id, channel)


async def consume(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)

    async def handle(topic: str, data: object) -> None:
        await endpoint.publish(topic, data)

    async def observe(subscription: Subscription, data: object) -> None:
        await handle(subscription.topic, data)

    async def observe_count(_subscription: Subscription, data: dict[str, int]) -> None:
        await handle("count", data["count"])

    assert_type(await endpoint.subscribe("orders", observe), list[Subscription])
    assert_type(await endpoint.subscribe("counts", observe_count), list[Subscription])
    async with PubSubClient(["orders"], handle, server_uri=uri) as client:
        await client.wait_until_ready()
        assert_type((await client.publish(["events"])).result, bool)
