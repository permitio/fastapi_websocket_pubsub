"""Public type contract for embedding PubSub in a FastAPI application."""

from typing import TYPE_CHECKING, assert_type

from fastapi_websocket_pubsub import PubSubClient, PubSubEndpoint, Subscription

if TYPE_CHECKING:
    from fastapi import FastAPI


async def consume(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)

    async def handle(topic: str, data: object) -> None:
        await endpoint.publish(topic, data)

    async def observe(subscription: Subscription, data: object) -> None:
        await handle(subscription.topic, data)

    assert_type(await endpoint.subscribe("orders", observe), list[Subscription])
    async with PubSubClient(["orders"], handle, server_uri=uri) as client:
        await client.wait_until_ready()
        assert_type((await client.publish(["events"])).result, bool)
