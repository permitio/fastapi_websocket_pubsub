import asyncio
from typing import TYPE_CHECKING

import pytest
import requests
from fastapi import WebSocket
from fastapi_websocket_rpc import WebsocketRPCEndpoint
from fastapi_websocket_rpc.simplewebsocket import JsonSerializingWebSocket
from typing_extensions import override

from fastapi_websocket_pubsub import ALL_TOPICS, PubSubClient, PubSubEndpoint

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi_websocket_rpc import RpcChannel

    from fastapi_websocket_pubsub import Subscription


@pytest.mark.parametrize("remote_id", [False, True])
@pytest.mark.parametrize("topic", ["orders", ALL_TOPICS])
async def test_server_and_two_clients(
    app: "FastAPI", uri: str, *, topic: str, remote_id: bool
) -> None:
    channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
    endpoint = PubSubEndpoint(rpc_channel_get_remote_id=remote_id, on_connect=[channels.put])
    endpoint.register_route(app)
    events: asyncio.Queue[tuple[str, object]] = asyncio.Queue()

    async def receive(topic: str, data: object) -> None:
        await events.put((topic, data))

    @app.get("/trigger")
    async def trigger() -> str:
        await endpoint.publish("orders", {"count": 10})
        return "sent"

    async with PubSubClient([topic], receive, server_uri=uri) as client:
        await client.wait_until_ready()
        channel = await channels.get()
        if remote_id:
            assert await channel.get_other_channel_id()
        url = uri.replace("ws://", "http://").replace("/pubsub", "/trigger")
        response = await asyncio.to_thread(requests.get, url, timeout=4)
        assert response.json() == "sent"
        assert await events.get() == ("orders", {"count": 10})
        async with PubSubClient(server_uri=uri) as publisher:
            await publisher.wait_until_ready()
            assert (await publisher.publish(["orders"], "new")).result
            assert await events.get() == ("orders", "new")
            await client.unsubscribe(topic)
            await endpoint.publish("orders", "gone")
            assert events.empty()
            await client.subscribe(topic, receive)
            await endpoint.publish("orders", "back")
            assert await events.get() == ("orders", "back")
    assert not client.is_ready()


async def test_claims_are_server_controlled(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()

    async def check(topics: list[str], channel: "RpcChannel") -> None:
        if set(topics).difference(channel.context["permitted"]):
            raise PermissionError

    endpoint.notifier.add_channel_restriction(check)

    @app.websocket("/pubsub")
    async def serve(websocket: WebSocket) -> None:
        await endpoint.main_loop(websocket, permitted=["public"])

    events: list[object] = []

    async def receive(topic: str, data: object) -> None:
        events.append((topic, data))

    headers = {"headers": "{'permitted': ['private']}"}
    async with PubSubClient(server_uri=uri, additional_headers=headers) as client:
        await client.wait_until_ready()
        denied = await client.subscribe("private", receive)
        assert denied is not None
        assert not denied.result
        allowed = await client.subscribe("public", receive)
        assert allowed is not None
        assert allowed.result
        assert not (await client.publish(["private"])).result
        assert (await client.publish(["public"])).result
        await endpoint.publish(["private", "public"], "update")
        assert events == [("public", "update")]


async def test_premade_endpoint_keeps_transport_and_hooks(app: "FastAPI", uri: str) -> None:
    connected = asyncio.Event()
    disconnected = asyncio.Event()
    transport_used = asyncio.Event()
    received = asyncio.Event()

    class CustomSocket(JsonSerializingWebSocket):
        @override
        async def send(self, msg: object) -> None:
            transport_used.set()
            await super().send(msg)

    async def on_connect(_channel: "RpcChannel") -> None:
        connected.set()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        disconnected.set()

    # Published RPC 0.1.29 annotates the hooks as coroutines instead of callable factories.
    rpc = WebsocketRPCEndpoint(
        serializing_socket_cls=CustomSocket,
        on_connect=[on_connect],  # ty: ignore[invalid-argument-type]
    )
    endpoint = PubSubEndpoint(endpoint=rpc, on_disconnect=[on_disconnect])
    endpoint.register_route(app)

    async def observe(_subscription: "Subscription", _data: object) -> None:
        received.set()

    await endpoint.subscribe("orders", observe)
    async with PubSubClient(server_uri=uri) as client:
        await client.wait_until_ready()
        assert connected.is_set()
        assert transport_used.is_set()
        assert (await client.publish(["orders"])).result
        assert received.is_set()
    await disconnected.wait()
    await endpoint.unsubscribe("orders")
