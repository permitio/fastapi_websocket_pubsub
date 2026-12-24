"""A client that speaks the wire format directly, without the checks of PubSubClient."""

import asyncio
import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

from websockets.asyncio.client import connect

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from websockets.asyncio.client import ClientConnection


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
