"""Server behavior as seen by a peer that speaks the wire format directly."""

import asyncio
import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from websockets.asyncio.client import connect

from fastapi_websocket_pubsub import PubSubEndpoint

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from fastapi import FastAPI
    from websockets.asyncio.client import ClientConnection


NOT_TOPICS = "'topics' must be a list of strings"


class Peer:
    """Send requests and acknowledge notifications without any client-side checks."""

    def __init__(self, socket: "ClientConnection", channel_id: str | None = None) -> None:
        self.socket = socket
        self.channel_id = channel_id
        self.events: asyncio.Queue[tuple[str, object]] = asyncio.Queue()
        self._replies: dict[str, asyncio.Future[object]] = {}

    async def send(self, method: str, **arguments: object) -> str:
        call_id = uuid4().hex
        request = {"method": method, "arguments": arguments, "call_id": call_id}
        await self.socket.send(json.dumps({"request": request}))
        return call_id

    async def call(self, method: str, **arguments: object) -> object:
        reply = asyncio.get_running_loop().create_future()
        async with asyncio.timeout(5):
            self._replies[await self.send(method, **arguments)] = reply
            return await reply

    async def event(self) -> tuple[str, object]:
        async with asyncio.timeout(5):
            return await self.events.get()

    async def closed(self) -> tuple[int | None, str | None]:
        """Wait until the server ends the connection and return its code and reason."""
        async with asyncio.timeout(5):
            await self.socket.wait_closed()
        return self.socket.close_code, self.socket.close_reason

    async def read(self) -> None:
        async for frame in self.socket:
            message = json.loads(frame)
            request, response = message.get("request"), message.get("response")
            if response is not None:
                self._replies.pop(response["call_id"]).set_result(response["result"])
            elif request["method"] == "notify":
                arguments = request["arguments"]
                self.events.put_nowait((arguments["subscription"]["topic"], arguments["data"]))
                await self._reply(request, "None")
            elif self.channel_id is not None:
                assert request["method"] == "_get_channel_id_"
                await self._reply(request, self.channel_id)

    async def _reply(self, request: dict[str, object], result: str) -> None:
        response = {"call_id": request["call_id"], "result": result, "result_type": "str"}
        await self.socket.send(json.dumps({"response": response}))


@asynccontextmanager
async def open_peer(uri: str, channel_id: str | None = None) -> "AsyncGenerator[Peer]":
    async with connect(uri) as socket:
        peer = Peer(socket, channel_id)
        reader = asyncio.create_task(peer.read())
        try:
            yield peer
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)


@pytest.mark.parametrize("method", ["subscribe", "unsubscribe", "publish"])
@pytest.mark.parametrize("topics", [{"orders": 1}, 7, True, ["orders", 7], ["orders", ["nested"]]])
async def test_topics_of_another_type_are_refused(
    app: "FastAPI", uri: str, method: str, topics: object
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    checked: list[object] = []

    async def check(topics: list[str], _channel: object) -> None:
        checked.append(topics)

    endpoint.notifier.add_channel_restriction(check)
    async with open_peer(uri) as peer:
        await peer.send(method, topics=topics)
        assert await peer.closed() == (1008, NOT_TOPICS)
    assert checked == []


async def test_one_string_is_one_topic(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    async with open_peer(uri) as peer, open_peer(uri) as publisher:
        assert await peer.call("subscribe", topics="orders") is True
        assert await publisher.call("publish", topics="orders", data=1) is True
        assert await peer.event() == ("orders", 1)
        assert await peer.call("unsubscribe", topics="orders") is True
        await endpoint.publish(["orders", "o"], 2)
        assert await peer.call("ping") == "pong"
        assert peer.events.empty()


@pytest.mark.parametrize("arguments", [{}, {"topics": None}, {"topics": []}])
async def test_no_topics_change_nothing(
    app: "FastAPI", uri: str, arguments: dict[str, object]
) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    async with open_peer(uri) as peer:
        assert await peer.call("subscribe", topics=["orders"]) is True
        for method in ("subscribe", "unsubscribe", "publish"):
            assert await peer.call(method, **arguments) is True
        await endpoint.publish("orders", 1)
        assert await peer.event() == ("orders", 1)


async def test_repeated_topics_count_once(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    seen: list[list[str]] = []

    async def check(topics: list[str], _channel: object) -> None:
        seen.append(topics.copy())

    endpoint.notifier.add_channel_restriction(check)
    async with open_peer(uri) as peer, open_peer(uri) as publisher:
        await peer.call("subscribe", topics=["orders", "books", "orders"])
        await publisher.call("publish", topics=["orders", "orders"], data=1)
        assert await peer.event() == ("orders", 1)
        assert await peer.call("ping") == "pong"
        assert peer.events.empty()
    assert seen == [["orders", "books"], ["orders"]]
