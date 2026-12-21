import asyncio
from typing import TYPE_CHECKING

import pytest
from fastapi_websocket_rpc import WebSocketRpcClient
from typing_extensions import override

from fastapi_websocket_pubsub import ALL_TOPICS, PubSubClient, PubSubEndpoint
from fastapi_websocket_pubsub.exceptions import PubSubClientInvalidStateException

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi_websocket_rpc import RpcChannel


async def test_client_state() -> None:
    with pytest.raises(ValueError, match="callback"):
        PubSubClient(["orders"])
    client = PubSubClient()
    with pytest.raises(PubSubClientInvalidStateException, match="Start"):
        client.wait_until_ready(create_event=False)
    with pytest.raises(PubSubClientInvalidStateException, match="not connected"):
        await client.publish(["orders"])
    await client.unsubscribe("missing")
    await client.unsubscribe(ALL_TOPICS)
    await client.disconnect()


async def test_topic_and_wildcard_callbacks_do_not_accumulate() -> None:
    calls: list[tuple[str, object]] = []

    async def record(topic: str, data: object) -> None:
        calls.append((topic, data))

    async def broken(topic: str, data: object) -> None:
        raise RuntimeError(topic, data)

    client = PubSubClient(["books"], record)
    await client.subscribe(ALL_TOPICS, record)
    await client.subscribe("books", broken)
    await client.trigger_topic("books", "one")
    await client.trigger_topic("books", "two")
    assert calls == [("books", "one")] * 2 + [("books", "two")] * 2
    await client.unsubscribe("books")
    await client.trigger_topic("books", "three")
    assert calls[-1] == ("books", "three")
    await client.unsubscribe(ALL_TOPICS)
    await client.trigger_topic("books", "four")
    assert len(calls) == 5


@pytest.mark.parametrize("immediate", [False, True])
async def test_reconnect_restores_subscriptions(
    app: "FastAPI", uri: str, *, immediate: bool
) -> None:
    connected: asyncio.Queue[RpcChannel] = asyncio.Queue()
    ready = asyncio.Event()
    disconnected = asyncio.Event()
    received = asyncio.Event()
    close_immediately = immediate

    async def on_server_connect(channel: "RpcChannel") -> None:
        nonlocal close_immediately
        if close_immediately:
            close_immediately = False
            await channel.socket.close()
        else:
            await connected.put(channel)

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        ready.set()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        disconnected.set()

    async def receive(topic: str, data: object) -> None:
        if topic == "books" and data == 42:
            received.set()

    endpoint = PubSubEndpoint(on_connect=[on_server_connect])
    endpoint.register_route(app)
    client = PubSubClient(
        ["books"], receive, on_connect=[on_connect], on_disconnect=[on_disconnect]
    )
    client.start_client(uri)
    try:
        with pytest.raises(PubSubClientInvalidStateException, match="already running"):
            client.start_client(uri)
        for _ in range(3):
            channel = await connected.get()
            await ready.wait()
            ready.clear()
            await channel.socket.close()
        await ready.wait()
        assert disconnected.is_set()
        assert (await client.publish(["books"], 42, sync=False, notifier_id="other")).result
        await received.wait()
    finally:
        await client.disconnect()
    assert not client.is_ready()


async def test_no_tasks_left_after_reconnect_or_cancellation() -> None:
    class Connection(WebSocketRpcClient):
        def __init__(self) -> None:
            super().__init__("ws://127.0.0.1")
            self.closed = asyncio.Event()

        @override
        async def wait_on_reader(self) -> None:
            await self.closed.wait()

    client = PubSubClient()
    baseline = asyncio.all_tasks()
    for _ in range(10):
        connection = Connection()
        connection.closed.set()
        await client._wait_for_disconnect(connection)
    assert asyncio.all_tasks() == baseline
    task = asyncio.create_task(client._wait_for_disconnect(Connection()))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert asyncio.all_tasks() == baseline
