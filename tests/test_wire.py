"""The exact frames that released peers exchange with this version."""

import asyncio
import json
from typing import TYPE_CHECKING

import pytest
from fastapi import WebSocket
from websockets.asyncio.client import connect

from fastapi_websocket_pubsub import PubSubClient, PubSubEndpoint

if TYPE_CHECKING:
    from fastapi import FastAPI

# Release 1.0.1 sends these replies. The name of a method's return annotation is a part of them.
SERVER_REPLIES = [
    ("subscribe", {"topics": ["orders"]}, '"result":true,"result_type":"bool"'),
    ("unsubscribe", {"topics": ["orders"]}, '"result":true,"result_type":"bool"'),
    ("publish", {"topics": ["orders"], "data": 1}, '"result":true,"result_type":"bool"'),
    ("publish", {"topics": ["orders"], "sync": False}, '"result":true,"result_type":"bool"'),
    ("ping", {}, '"result":"pong","result_type":"str"'),
]
CLIENT_REPLY = '"result":"None","result_type":"str"'
# With this field the RPC library asks for the value of a method without a return annotation,
# since 1.0. Its earlier releases ignore the field and answer such a call with text.
REQUEST_MARK = ',"typed_results":true'


def request(method: str, arguments: dict[str, object]) -> str:
    return json.dumps({"request": {"method": method, "arguments": arguments, "call_id": "1"}})


def response(reply: str) -> str:
    return f'{{"request":null,"response":{{{reply},"call_id":"1"}}}}'


@pytest.mark.parametrize(("method", "arguments", "reply"), SERVER_REPLIES)
async def test_server_replies_as_released(
    app: "FastAPI", uri: str, method: str, arguments: dict[str, object], reply: str
) -> None:
    PubSubEndpoint().register_route(app)
    async with connect(uri) as socket, asyncio.timeout(5):
        await socket.send(request(method, arguments))
        assert await socket.recv() == response(reply)


async def test_server_sends_an_event_as_released(app: "FastAPI", uri: str) -> None:
    endpoint = PubSubEndpoint()
    endpoint.register_route(app)
    async with connect(uri) as socket, asyncio.timeout(5):
        await socket.send(request("subscribe", {"topics": ["orders"]}))
        await socket.recv()
        await endpoint.publish("orders", {"number": 1})
        frame = str(await socket.recv())
    event = json.loads(frame)["request"]
    subscription = event["arguments"]["subscription"]
    assert frame.replace(REQUEST_MARK, "") == (
        '{"request":{"method":"notify","arguments":{"subscription":{'
        f'"id":"{subscription["id"]}","subscriber_id":"{subscription["subscriber_id"]}",'
        '"topic":"orders","notifier_id":null},"data":{"number":1}},'
        f'"call_id":"{event["call_id"]}"}},"response":null}}'
    )


async def test_client_acknowledges_an_event_as_released(
    app: "FastAPI", uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    acknowledged: asyncio.Queue[str] = asyncio.Queue()

    @app.websocket("/pubsub")
    async def released_server(websocket: WebSocket) -> None:
        await websocket.accept()
        ping = json.loads(await websocket.receive_text())["request"]
        assert ping["method"] == "_ping_"
        pong = {"call_id": ping["call_id"], "result": "pong", "result_type": "str"}
        await websocket.send_json({"response": pong})
        await websocket.send_text(request("notify", {"subscription": {"topic": "a"}, "data": 1}))
        acknowledged.put_nowait(await websocket.receive_text())

    async with PubSubClient(server_uri=uri), asyncio.timeout(5):
        assert await acknowledged.get() == response(CLIENT_REPLY)
    # The RPC library warns when an older peer gets another value as text.
    assert "notify" not in caplog.text
