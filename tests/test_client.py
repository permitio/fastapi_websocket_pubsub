import asyncio
import json
import logging
import math
import sys
import traceback
from contextlib import asynccontextmanager
from http import HTTPStatus
from itertools import pairwise
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import pytest
from fastapi_websocket_rpc import (
    ProxyEnabledWebSocketClientHandler,
    RpcChannelClosedException,
    RpcRefusedError,
    WebSocketRpcClient,
    WebSocketsClientHandler,
)
from tenacity import stop_after_attempt, wait_none
from typing_extensions import override
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus, InvalidURI, WebSocketException

from fastapi_websocket_pubsub import (
    ALL_TOPICS,
    PubSubClient,
    PubSubEndpoint,
    SubscriptionsRefusedError,
)
from fastapi_websocket_pubsub.exceptions import PubSubClientInvalidStateException
from fastapi_websocket_pubsub.pub_sub_client import SETTLED_SECONDS
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventClientMethods, RpcEventServerMethods

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from fastapi import FastAPI
    from fastapi_websocket_rpc import RpcChannel
    from websockets.asyncio.server import ServerConnection
    from websockets.http11 import Request, Response

    from fastapi_websocket_pubsub.pub_sub_client import PubSubOnConnectCallback

    ServerEnd = Callable[[ServerConnection], Awaitable[None]]


async def test_client_state() -> None:
    with pytest.raises(ValueError, match="callback"):
        PubSubClient(["orders"])
    client = PubSubClient()
    with pytest.raises(PubSubClientInvalidStateException, match="Start"):
        _ = client.wait_until_ready(create_event=False)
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


@pytest.mark.parametrize("error", [KeyError, asyncio.CancelledError])
async def test_a_topic_callback_that_ends_early_is_logged(
    caplog: pytest.LogCaptureFixture, error: type[BaseException]
) -> None:
    called = asyncio.Event()

    async def broken(topic: str, data: object) -> None:
        raise error(topic, data)

    async def receive(topic: str, data: object) -> None:
        assert (topic, data) == ("books", "hunter2")
        called.set()

    client = PubSubClient(["books"], broken)
    await client.subscribe("books", receive)
    await client.trigger_topic("books", "hunter2")
    assert called.is_set()
    assert [error.__name__ in message for message in warnings(caplog)] == [True]


@pytest.mark.parametrize("immediate", [False, True])
async def test_reconnect_restores_subscriptions(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch, *, immediate: bool
) -> None:
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0)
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


SOON = 2


def pong(call_id: str) -> str:
    response = {"result": "pong", "result_type": "str", "call_id": call_id}
    return json.dumps({"response": response})


@asynccontextmanager
async def silent_server(stage: str) -> "AsyncGenerator[tuple[str, asyncio.Event]]":
    """Stop answering at one stage of a connection, which sets the event."""
    reached = asyncio.Event()
    finished = asyncio.Event()
    hung_up = asyncio.Event()

    async def never_shake_hands(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        reached.set()
        await reader.read()
        writer.close()
        hung_up.set()

    async def never_answer(connection: "ServerConnection") -> None:
        request = json.loads(await connection.recv())["request"]
        if stage == "reading":
            await connection.send(pong(request["call_id"]))
        # Do not even answer the close handshake.
        connection.transport.pause_reading()
        reached.set()
        await finished.wait()
        connection.transport.abort()

    def refuse(connection: "ServerConnection", _request: "Request") -> "Response":
        reached.set()
        return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "")

    if stage == "handshake":
        server = await asyncio.start_server(never_shake_hands, "127.0.0.1", 0)
    else:
        server = await serve(
            never_answer, "127.0.0.1", 0, process_request=refuse if stage == "backoff" else None
        )
    async with server:
        port = next(iter(server.sockets)).getsockname()[1]
        try:
            yield f"ws://127.0.0.1:{port}/pubsub", reached
        finally:
            finished.set()
            if stage == "handshake":
                await hung_up.wait()  # On Python 3.11 the server does not wait for its connections.


async def end(client: PubSubClient, running: "asyncio.Task[None]", *, cancel: bool) -> None:
    async with asyncio.timeout(SOON):
        if cancel:
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
        await client.disconnect()
        if not cancel:
            await running
    assert not client.is_ready()


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("stage", ["handshake", "backoff", "ping", "reading"])
async def test_a_client_of_a_silent_server_ends_at_once(
    monkeypatch: pytest.MonkeyPatch, *, stage: str, cancel: bool
) -> None:
    monkeypatch.setattr("random.uniform", lambda _low, _high: 60)
    baseline = asyncio.all_tasks()
    async with silent_server(stage) as (uri, reached):
        client = PubSubClient()
        running = asyncio.create_task(client.run(uri))
        await reached.wait()
        await asyncio.sleep(0.1)
        await end(client, running, cancel=cancel)
    assert asyncio.all_tasks() == baseline


@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("stage", ["callback", "reading"])
async def test_an_open_connection_ends_at_once(
    app: "FastAPI", uri: str, *, stage: str, cancel: bool
) -> None:
    PubSubEndpoint().register_route(app)
    entered = asyncio.Event()
    left: list[str] = []

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        entered.set()
        if stage == "callback":
            try:
                await asyncio.Event().wait()
            finally:
                left.append("connect callback")

    async def on_disconnect(_channel: "RpcChannel") -> None:
        await asyncio.sleep(0.05)
        left.append("connection")

    client = PubSubClient(on_connect=[on_connect], on_disconnect=[on_disconnect])
    running = asyncio.create_task(client.run(uri))
    await entered.wait()
    await asyncio.sleep(0.05)
    await end(client, running, cancel=cancel)
    assert sorted(left) == (["connect callback"] if stage == "callback" else []) + ["connection"]


async def test_disconnect_never_raises(uri: str) -> None:
    client = PubSubClient(retry_config=False)
    await client.disconnect()
    client.start_client(uri)
    await client.disconnect()
    await client.disconnect()
    client.start_client(uri)
    with pytest.raises(WebSocketException):
        await client.wait_until_done()
    await client.disconnect()


async def test_disconnect_after_the_client_was_cancelled(app: "FastAPI", uri: str) -> None:
    PubSubEndpoint().register_route(app)
    client = PubSubClient()
    client.start_client(uri)
    await client.wait_until_ready()
    waiter = asyncio.create_task(client.wait_until_done())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    await client.disconnect()
    client.start_client(uri)
    await client.wait_until_ready()
    await client.disconnect()


@pytest.mark.parametrize("hook", ["connect", "topic", "disconnect"])
@pytest.mark.parametrize("nested", [False, True])
async def test_disconnect_inside_a_callback(
    app: "FastAPI", uri: str, *, hook: str, nested: bool
) -> None:
    PubSubEndpoint().register_route(app)
    returned: list[str] = []

    async def stop(where: str) -> None:
        if hook != where or returned:
            return
        if nested:
            await asyncio.gather(client.disconnect())
        else:
            await client.disconnect()
        returned.append(where)

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        await stop("connect")

    async def on_disconnect(_channel: "RpcChannel") -> None:
        await stop("disconnect")

    async def receive(topic: str, data: object) -> None:
        assert (topic, data) == ("books", 1)
        await stop("topic")

    client = PubSubClient(
        ["books"], receive, on_connect=[on_connect], on_disconnect=[on_disconnect]
    )
    async with asyncio.timeout(SOON):
        client.start_client(uri)
        if hook != "connect":
            await client.wait_until_ready()
        if hook == "topic":
            await client.publish(["books"], 1, sync=False, notifier_id="other")
        if hook == "disconnect":
            await client.disconnect()
        await client.wait_until_done()
        await client.disconnect()
    assert returned == [hook]


async def test_disconnect_inside_an_overridden_notify(app: "FastAPI", uri: str) -> None:
    class Methods(RpcEventClientMethods):
        @override
        async def notify(self, subscription: dict[str, str], data: object = None) -> None:
            await self.client.disconnect()

    PubSubEndpoint().register_route(app)
    client = PubSubClient(["books"], ignore, methods_class=Methods, server_uri=uri)
    async with client:
        await client.wait_until_ready()
        await client.publish(["books"], 1, sync=False, notifier_id="other")
        done, _ = await asyncio.wait({asyncio.create_task(client.wait_until_done())}, timeout=SOON)
        assert [task.exception() for task in done] == [None]


async def test_a_disconnect_that_is_given_up_goes_on(app: "FastAPI", uri: str) -> None:
    PubSubEndpoint().register_route(app)
    leaving = asyncio.Event()
    leave = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        leaving.set()
        await leave.wait()

    client = PubSubClient(on_disconnect=[on_disconnect])
    client.start_client(uri)
    await client.wait_until_ready()
    disconnecting = asyncio.create_task(client.disconnect())
    await leaving.wait()
    disconnecting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await disconnecting
    done = asyncio.create_task(client.wait_until_done())
    await asyncio.sleep(0.05)
    assert not done.done()
    leave.set()
    await done


async def test_a_task_started_by_a_callback_waits_for_the_disconnect(
    app: "FastAPI", uri: str
) -> None:
    PubSubEndpoint().register_route(app)
    stop = asyncio.Event()
    closed = asyncio.Event()
    tasks: list[asyncio.Task[bool]] = []

    async def stop_later() -> bool:
        await stop.wait()
        await client.disconnect()
        return closed.is_set()

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        tasks.append(asyncio.create_task(stop_later()))

    async def on_disconnect(_channel: "RpcChannel") -> None:
        await asyncio.sleep(0.05)
        closed.set()

    client = PubSubClient(on_connect=[on_connect], on_disconnect=[on_disconnect])
    client.start_client(uri)
    await client.wait_until_ready()
    await asyncio.sleep(0.05)
    stop.set()
    assert await tasks[0]


async def test_a_close_during_a_connect_callback_reconnects(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0)
    channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
    PubSubEndpoint(on_connect=[channels.put]).register_route(app)
    entered: asyncio.Queue[int] = asyncio.Queue()
    cancelled: list[int] = []

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        attempt = len(cancelled)
        await entered.put(attempt)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(attempt)
            raise

    client = PubSubClient(on_connect=[on_connect])
    client.start_client(uri)
    try:
        assert await entered.get() == 0
        await (await channels.get()).socket.close()
        assert await entered.get() == 1
        assert cancelled == [0]
    finally:
        await client.disconnect()


async def test_a_failed_connect_callback_reconnects(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0)
    PubSubEndpoint().register_route(app)
    calls: list[str] = []
    recovered = asyncio.Event()

    async def fail_once(_client: PubSubClient, _channel: "RpcChannel") -> None:
        if calls:
            recovered.set()
            return
        calls.append("failed")
        await asyncio.sleep(0)
        raise KeyError

    async def sibling(_client: PubSubClient, _channel: "RpcChannel") -> None:
        try:
            await asyncio.Event().wait()
        finally:
            calls.append("sibling cancelled")

    client = PubSubClient(on_connect=[fail_once, sibling])
    client.start_client(uri)
    await recovered.wait()
    assert calls == ["failed", "sibling cancelled"]
    await client.disconnect()


async def test_a_failed_disconnect_callback_does_not_stop_the_others(
    app: "FastAPI", uri: str
) -> None:
    PubSubEndpoint().register_route(app)
    called = asyncio.Event()

    async def broken(_channel: "RpcChannel") -> None:
        raise KeyError

    async def on_disconnect(_channel: "RpcChannel") -> None:
        await asyncio.sleep(0)
        called.set()

    async with PubSubClient(on_disconnect=[broken, on_disconnect], server_uri=uri) as client:
        await client.wait_until_ready()
    assert called.is_set()


CREDENTIALS = "://user:hunter2@"
QUERY = "?token=hunter2"


class Waits:
    """Record the longest wait allowed before each attempt, and do not wait."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.shortest: set[float] = set()
        self.longest: list[float] = []
        self._changed = asyncio.Event()
        monkeypatch.setattr("random.uniform", self._record)

    def _record(self, shortest: float, longest: float) -> float:
        self.shortest.add(shortest)
        self.longest.append(longest)
        self._changed.set()
        return 0

    async def until(self, count: int) -> None:
        while len(self.longest) < count:
            self._changed.clear()
            await self._changed.wait()


class Clock(Waits):
    """Stop the clock of the event loop. It only jumps, over each wait of the client."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self._loop = asyncio.get_running_loop()
        self._now = math.ceil(self._loop.time())
        monkeypatch.setattr(self._loop, "time", lambda: self._now)

    def advance(self, seconds: float) -> None:
        self._now += seconds

    @override
    def _record(self, shortest: float, longest: float) -> float:
        super()._record(shortest, longest)
        # The client starts its wait before the event loop runs this.
        self._loop.call_soon(self.advance, longest)
        return longest


@asynccontextmanager
async def closing_server(code: int, reason: str = "") -> "AsyncGenerator[str]":
    """Accept each connection, answer its RPC ping and close it."""

    async def answer_and_close(connection: "ServerConnection") -> None:
        call_id = json.loads(await connection.recv())["request"]["call_id"]
        await connection.send(pong(call_id))
        await connection.close(code, reason)

    async with serve(answer_and_close, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        yield f"ws://127.0.0.1:{port}/pubsub"


@asynccontextmanager
async def refusing_server(
    status: HTTPStatus, location: str | None = None
) -> "AsyncGenerator[tuple[str, list[str]]]":
    """Refuse every handshake, and list the paths asked for."""
    attempts: list[str] = []

    def refuse(connection: "ServerConnection", request: "Request") -> "Response":
        attempts.append(request.path)
        response = connection.respond(status, "")
        if location is not None:
            response.headers["Location"] = location
        return response

    async def never_reached(_connection: "ServerConnection") -> None:
        raise AssertionError

    async with serve(never_reached, "127.0.0.1", 0, process_request=refuse) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        yield f"ws{CREDENTIALS}127.0.0.1:{port}/pubsub{QUERY}", attempts


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """List the warnings of the client. The server of a test logs what it likes."""
    records = [record for record in caplog.records if record.name != "websockets.server"]
    assert not any(record.exc_info for record in records)
    assert "hunter2" not in caplog.text
    return [record.message for record in records if record.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (HTTPStatus.UNAUTHORIZED, [1, 2, 4, 8, 16, 30, 30, 30]),
        (HTTPStatus.FORBIDDEN, [1, 2, 4, 8, 16, 30, 30, 30]),
        # From a proxy without a server, which did not refuse the client.
        (HTTPStatus.BAD_GATEWAY, [1, 2, 4, 8, 10, 10, 10, 10]),
        (HTTPStatus.SERVICE_UNAVAILABLE, [1, 2, 4, 8, 10, 10, 10, 10]),
    ],
)
async def test_a_refused_handshake_backs_off(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: HTTPStatus,
    expected: list[float],
) -> None:
    # A limit of its own shows which failures count as refusals.
    monkeypatch.setenv(MAX_REFUSAL_WAIT, "30")
    waits = Waits(monkeypatch)
    caplog.set_level(logging.INFO)
    async with refusing_server(status) as (uri, attempts):
        async with PubSubClient(server_uri=uri) as client:
            await waits.until(len(expected))
            assert not client.is_ready()
        assert waits.longest[: len(expected)] == expected
        messages = warnings(caplog)
        assert len(messages) == len(waits.longest)
        assert len(attempts) - len(messages) in {0, 1}
        assert all(f"HTTP {status.value}" in message for message in messages)
        server = urlsplit(uri).netloc.rpartition("@")[2]
        assert caplog.messages.count(f"Connecting to {server} again in 0.0s") == len(messages)


class StatusError(Exception):
    """Has the status of a response, as the error of websocket-client and of HTTP clients."""

    def __init__(self, status_code: int) -> None:
        super().__init__("hunter2")
        self.status_code = status_code


async def test_a_handshake_refused_over_another_transport_backs_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A limit of its own shows which failures count as refusals.
    monkeypatch.setenv(MAX_REFUSAL_WAIT, "30")
    waits = Waits(monkeypatch)

    class RefusedTransport(WebSocketsClientHandler):
        @override
        async def connect(self, uri: str, **connect_kwargs: Any) -> None:
            raise StatusError(403)

    async with PubSubClient(
        server_uri="ws://127.0.0.1:1", websocket_client_handler_cls=RefusedTransport
    ):
        await waits.until(6)
    assert waits.longest[:6] == [1, 2, 4, 8, 16, 30]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (1008, [1, 2, 4, 8, 16, 30, 30, 30]),
        (1013, [1, 2, 4, 8, 16, 30, 30, 30]),
        (1000, [1, 2, 4, 8, 10, 10, 10, 10]),
        (1012, [1, 2, 4, 8, 10, 10, 10, 10]),
    ],
)
async def test_connections_that_close_at_once_back_off(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: int,
    expected: list[float],
) -> None:
    # A limit of its own shows which failures count as refusals.
    monkeypatch.setenv(MAX_REFUSAL_WAIT, "30")
    waits = Waits(monkeypatch)
    # The server never accepts the topic, so every connection is one that it did not answer.
    async with (
        closing_server(code, "too\nbusy") as uri,
        PubSubClient(["paid"], ignore, server_uri=uri),
    ):
        await waits.until(len(expected))
        assert waits.longest[: len(expected)] == expected
    messages = warnings(caplog)
    assert not any("\n" in message for message in messages)
    if code != 1000:
        refusals = [message for message in messages if str(code) in message]
        assert len(refusals) - len(waits.longest) in {0, 1}


@pytest.mark.parametrize("code", [1000, 1008])
async def test_after_a_settled_connection_there_is_no_wait(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    waits = Waits(monkeypatch)
    monkeypatch.setattr("fastapi_websocket_pubsub.pub_sub_client.SETTLED_SECONDS", 0)
    connections = 0
    enough = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        nonlocal connections
        connections += 1
        if connections == 5:
            enough.set()

    async with (
        closing_server(code) as uri,
        PubSubClient(on_disconnect=[on_disconnect], server_uri=uri),
    ):
        await enough.wait()
    assert waits.longest == []


async def test_the_client_waits_before_it_connects_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0.1)
    loop = asyncio.get_running_loop()
    async with refusing_server(HTTPStatus.FORBIDDEN) as (uri, attempts):
        started = loop.time()
        async with PubSubClient(server_uri=uri):
            while len(attempts) < 3:  # noqa: ASYNC110 - the server sets no events.
                await asyncio.sleep(0.01)
        assert loop.time() - started >= 0.2


@pytest.mark.parametrize(
    # Status or close code, seconds until the server answers the handshake, and the waits.
    ("code", "held", "expected"),
    [
        (401, 0, [1, 2, 4, 5, 5]),
        (403, 0, [1, 2, 4, 5, 5]),
        # A random wait of up to 1 second stays, or clients refused together would return together.
        (403, 1.5, [1, 1, 2.5, 3.5, 3.5]),
        (401, 5, [1, 1, 1, 1, 1]),
        (403, 5, [1, 1, 1, 1, 1]),
        (403, 7, [1, 1, 1, 1, 1]),
        # A slow server that did not refuse the handshake is not asked more often.
        (503, 5, [1, 2, 4, 8, 10]),
        (1008, 5, [1, 2, 4, 5, 5]),
        (1013, 5, [1, 2, 4, 5, 5]),
    ],
)
async def test_the_wait_after_a_refused_handshake_counts_from_the_start_of_the_attempt(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: int,
    held: float,
    expected: list[float],
) -> None:
    caplog.set_level(logging.INFO)
    clock = Clock(monkeypatch)

    def answer(connection: "ServerConnection", _request: "Request") -> "Response | None":
        clock.advance(held)
        return connection.respond(code, "") if code < 1000 else None

    async def close(connection: "ServerConnection") -> None:
        await connection.send(pong(json.loads(await connection.recv())["request"]["call_id"]))
        await connection.close(code, "")

    async with serve(close, "127.0.0.1", 0, process_request=answer) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        async with PubSubClient(server_uri=f"ws://127.0.0.1:{port}/pubsub"):
            await clock.until(len(expected))
    lines = [line.partition(" again in ")[2] for line in caplog.messages]
    waits = [float(wait.removesuffix("s")) for wait in lines if wait]
    assert waits[: len(expected)] == expected


@pytest.mark.parametrize("code", [1008, 1013])
async def test_a_client_that_is_refused_later_asks_at_once_and_then_backs_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, code: int
) -> None:
    """As when its token expires on an open connection. It had waits before it got in too."""
    caplog.set_level(logging.INFO)
    clock = Clock(monkeypatch)
    attempts = 0
    expired = asyncio.Event()

    def refuse_all_but_the_third(
        connection: "ServerConnection", _request: "Request"
    ) -> "Response | None":
        nonlocal attempts
        attempts += 1
        return None if attempts == 3 else connection.respond(HTTPStatus.FORBIDDEN, "")

    async def last(connection: "ServerConnection") -> None:
        call_id = json.loads(await connection.recv())["request"]["call_id"]
        await connection.send(pong(call_id))
        await expired.wait()
        await connection.close(code, "")

    async with serve(last, "127.0.0.1", 0, process_request=refuse_all_but_the_third) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        async with PubSubClient(server_uri=f"ws://127.0.0.1:{port}/pubsub") as client:
            await client.wait_until_ready()
            clock.advance(100)
            expired.set()
            await clock.until(7)
    waits = [line.partition(" again in ")[2] for line in caplog.messages]
    expected = [1, 2, 0, 1, 2, 4, 5, 5]
    assert [wait for wait in waits if wait][:8] == [f"{wait:.1f}s" for wait in expected]


@pytest.mark.parametrize(
    # Each connection: the seconds it lasted, its close code and whether the topics were accepted.
    # Then the longest wait after each of them, 0 for none.
    ("connections", "expected"),
    [
        ([(4, 1000, True)] * 4, [0, 1, 1, 1]),
        ([(4, 1011, True)] * 4, [0, 1, 1, 1]),
        ([(4, 1012, True)] * 4, [0, 1, 1, 1]),
        # A loss without a close.
        ([(4, None, True)] * 4, [0, 1, 1, 1]),
        ([(SETTLED_SECONDS, None, True)] * 4, [0, 0, 0, 0]),
        ([(1, 1012, True), (SETTLED_SECONDS, None, True), (1, 1012, True)], [0, 0, 0]),
        # A refusal.
        ([(4, 1008, True)] * 4, [1, 2, 4, 5]),
        ([(4, 1013, True)] * 4, [1, 2, 4, 5]),
        # One after a connection that worked for longer is an ordinary close.
        ([(100, 1008, True), (4, 1008, True), (4, 1008, True)], [0, 1, 2]),
        ([(100, 1013, True), (4, 1013, True), (4, 1013, True)], [0, 1, 2]),
        # Those without accepted topics grow, and start anew after a served one.
        (
            [(4, 1011, True)] + ([(100, 1012, False)] * 3 + [(4, 1011, True)]) * 2,
            [0, 1, 2, 4, 1, 1, 2, 4, 1],
        ),
    ],
)
async def test_a_served_client_connects_again_at_once(
    monkeypatch: pytest.MonkeyPatch,
    connections: list[tuple[float, int | None, bool]],
    expected: list[float],
) -> None:
    waits = Waits(monkeypatch)
    # How many waits there were before each connection.
    waited: list[int] = []
    enough = asyncio.Event()

    def current() -> tuple[float, int | None, bool]:
        # The client connects again after the last one too, until the test stops it.
        return connections[min(len(waited), len(connections)) - 1]

    monkeypatch.setattr(PubSubClient, "_lasted", lambda _client: current()[0])

    async def accept_and_close(connection: "ServerConnection") -> None:
        waited.append(len(waits.longest))
        if len(waited) > len(connections):
            enough.set()
        async for message in connection:
            request = json.loads(message)["request"]
            if request["method"] != "subscribe":
                await connection.send(pong(request["call_id"]))
                continue
            _, code, accepted = current()
            if accepted:
                answer = {"result": True, "result_type": "bool", "call_id": request["call_id"]}
                await connection.send(json.dumps({"response": answer}))
            if code is None:
                # Close the socket after what was sent, without a close frame.
                connection.transport.close()
            else:
                await connection.close(code, "")

    async def ignore(**_kwargs: object) -> None: ...

    async with serve(accept_and_close, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        uri = f"ws://127.0.0.1:{port}/pubsub"
        async with PubSubClient(["paid"], ignore, server_uri=uri):
            await enough.wait()
    ranges = [waits.longest[start:end] for start, end in pairwise(waited)]
    assert ranges[: len(expected)] == [[longest] if longest else [] for longest in expected]


@pytest.mark.parametrize("callback_still_runs", [False, True])
@pytest.mark.parametrize(
    ("code", "away_at", "expected"),
    [
        # There is no wait after the first accepted connection, and up to 1 second after others.
        (1000, {1, 2, 3}, [1, 2, 4, 1, 1, 1]),
        (1012, {1, 2, 3}, [1, 2, 4, 1, 1, 1]),
        (1008, {1, 2, 3}, [1, 2, 4, 5, 5, 5]),
        # An accepted connection ends the first of two outages.
        (1012, {1, 2, 3, 5, 6, 7}, [1, 2, 4, 1, 2, 4, 1, 1]),
    ],
)
async def test_failed_attempts_do_not_count_once_the_server_answered(
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    away_at: set[int],
    expected: list[float],
    *,
    callback_still_runs: bool,
) -> None:
    waits = Waits(monkeypatch)
    attempts = 0

    def unavailable_at_times(
        connection: "ServerConnection", _request: "Request"
    ) -> "Response | None":
        nonlocal attempts
        attempts += 1
        # Every other failed attempt connects, and ends before the server accepts the topics.
        if attempts in away_at and attempts % 2:
            return connection.respond(HTTPStatus.SERVICE_UNAVAILABLE, "")
        return None

    async def accept_and_close(connection: "ServerConnection") -> None:
        async for message in connection:
            request = json.loads(message)["request"]
            call_id = request["call_id"]
            if request["method"] == "subscribe":
                if attempts not in away_at:
                    answer = {"result": True, "result_type": "bool", "call_id": call_id}
                    await connection.send(json.dumps({"response": answer}))
                await connection.close(code, "")
            else:
                await connection.send(pong(call_id))

    async def ignore(**_kwargs: object) -> None: ...

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        if callback_still_runs:
            await asyncio.Event().wait()

    async with serve(accept_and_close, "127.0.0.1", 0, process_request=unavailable_at_times) as (
        server
    ):
        port = next(iter(server.sockets)).getsockname()[1]
        uri = f"ws://127.0.0.1:{port}/pubsub"
        async with PubSubClient(["paid"], ignore, on_connect=[on_connect], server_uri=uri):
            await waits.until(len(expected))
    assert waits.longest[: len(expected)] == expected


async def test_a_callback_that_takes_long_to_fail_has_growing_waits_too(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    PubSubEndpoint().register_route(app)
    clock = Clock(monkeypatch)

    async def fail(_client: PubSubClient, _channel: "RpcChannel") -> None:
        clock.advance(100)
        raise KeyError

    async with PubSubClient(on_connect=[fail], server_uri=uri):
        await clock.until(3)
    assert clock.longest[:3] == [1, 2, 4]


@pytest.mark.parametrize(("worked", "expected"), [(4, [1, 2, 4]), (100, [1, 1, 1])])
async def test_a_message_that_the_client_cannot_read_ends_a_connection_that_worked(
    monkeypatch: pytest.MonkeyPatch, worked: float, expected: list[float]
) -> None:
    clock = Clock(monkeypatch)
    connected: asyncio.Queue[None] = asyncio.Queue()

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        connected.put_nowait(None)

    async def answer_and_send_nonsense(connection: "ServerConnection") -> None:
        call_id = json.loads(await connection.recv())["request"]["call_id"]
        await connection.send(pong(call_id))
        await connected.get()
        clock.advance(worked)
        await connection.send("nonsense")
        await connection.wait_closed()

    async with serve(answer_and_send_nonsense, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        uri = f"ws://127.0.0.1:{port}/pubsub"
        async with PubSubClient(on_connect=[on_connect], server_uri=uri):
            await clock.until(3)
    assert clock.longest[:3] == expected


@pytest.mark.parametrize(
    ("code", "expected"), [(1000, [1, 1, 1]), (1008, [1, 2, 4]), (1013, [1, 2, 4])]
)
async def test_the_time_until_the_server_answers_is_no_time_that_the_connection_worked(
    monkeypatch: pytest.MonkeyPatch, code: int, expected: list[float]
) -> None:
    """As from a server with too much to do, which answers late and then closes at once."""
    clock = Clock(monkeypatch)
    connections = 0
    enough = asyncio.Event()

    async def answer_late_and_close(connection: "ServerConnection") -> None:
        nonlocal connections
        connections += 1
        if connections == 5:
            enough.set()
        async for message in connection:
            request = json.loads(message)["request"]
            if request["method"] != "subscribe":
                await connection.send(pong(request["call_id"]))
                continue
            clock.advance(100)
            answer = {"result": True, "result_type": "bool", "call_id": request["call_id"]}
            await connection.send(json.dumps({"response": answer}))
            await connection.close(code, "")

    async def ignore(**_kwargs: object) -> None: ...

    async with serve(answer_late_and_close, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        uri = f"ws://127.0.0.1:{port}/pubsub"
        async with PubSubClient(["paid"], ignore, server_uri=uri):
            await enough.wait()
    assert clock.longest[:3] == expected


@pytest.mark.parametrize(
    "error",
    [
        KeyError("hunter2"),
        # That of a request of the callback. The server refused nothing.
        StatusError(403),
        # That of a call over another connection, which was lost. This one is fine.
        RpcChannelClosedException("hunter2"),
    ],
)
async def test_a_connect_callback_that_fails_backs_off(
    app: "FastAPI",
    uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    PubSubEndpoint().register_route(app)
    waits = Waits(monkeypatch)

    async def fail(_client: PubSubClient, _channel: "RpcChannel") -> None:
        raise error

    async with PubSubClient(on_connect=[fail], server_uri=uri):
        await waits.until(6)
    assert waits.longest[:6] == [1, 2, 4, 8, 10, 10]
    assert any(type(error).__name__ in message for message in warnings(caplog))


async def test_a_loss_after_a_failed_callback_is_still_a_loss(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    PubSubEndpoint().register_route(app)
    waits = Waits(monkeypatch)
    waits_before: asyncio.Queue[list[float]] = asyncio.Queue()
    failed = False

    async def fail_then_lose(_client: PubSubClient, channel: "RpcChannel") -> None:
        nonlocal failed
        waits_before.put_nowait(list(waits.longest))
        if not failed:
            failed = True
            raise KeyError
        await channel.socket.close()
        await asyncio.Event().wait()

    async with PubSubClient(on_connect=[fail_then_lose], server_uri=uri):
        # There is no wait after the first loss, and up to 1 second after the next one.
        assert [await waits_before.get() for _ in range(4)] == [[], [1], [1], [1, 1]]


@asynccontextmanager
async def server_with_one_ping(end: "ServerEnd") -> "AsyncGenerator[str]":
    """Answer the first request of each connection, and run ``end`` for the next one."""

    async def answer_once(connection: "ServerConnection") -> None:
        call_id = json.loads(await connection.recv())["request"]["call_id"]
        await connection.send(pong(call_id))
        await connection.recv()
        await end(connection)
        await connection.wait_closed()

    async with serve(answer_once, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        yield f"ws://127.0.0.1:{port}/pubsub"


async def lose(connection: "ServerConnection") -> None:
    connection.transport.abort()


async def restart(connection: "ServerConnection") -> None:
    await connection.close(1012, "")


async def refuse(connection: "ServerConnection") -> None:
    await connection.close(1008, "")


async def publish(client: PubSubClient, _channel: "RpcChannel") -> None:
    await client.publish(["statistics"])


async def load(_client: PubSubClient, _channel: "RpcChannel") -> None:
    # Such as a request over HTTP, cut off before the WebSocket is.
    raise ConnectionResetError


@pytest.mark.parametrize("callback", [publish, load])
@pytest.mark.parametrize(
    ("end", "expected"),
    # There is no wait after the first loss, and up to 1 second after others in a row.
    [(lose, [1, 1, 1]), (restart, [1, 1, 1]), (refuse, [1, 2, 4])],
)
async def test_a_callback_that_the_loss_of_the_connection_fails_is_no_error_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
    callback: "PubSubOnConnectCallback",
    end: "ServerEnd",
    expected: list[float],
) -> None:
    waits = Waits(monkeypatch)
    # The server ends the connection, however long that takes.
    monkeypatch.setattr("fastapi_websocket_pubsub.pub_sub_client.LOSS_CHECK_TIMEOUT", 3600)
    async with (
        server_with_one_ping(end) as uri,
        PubSubClient(on_connect=[callback], server_uri=uri),
    ):
        await waits.until(3)
    assert waits.longest[:3] == expected


async def test_a_failed_callback_does_not_wait_for_a_server_that_is_silent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    waits = Waits(monkeypatch)
    monkeypatch.setattr("fastapi_websocket_pubsub.pub_sub_client.LOSS_CHECK_TIMEOUT", 0.01)

    async def stay_silent(_connection: "ServerConnection") -> None: ...

    async with (
        server_with_one_ping(stay_silent) as uri,
        PubSubClient(on_connect=[load], server_uri=uri),
    ):
        await waits.until(3)
    assert waits.longest[:3] == [1, 2, 4]
    assert any("ConnectionResetError" in message for message in warnings(caplog))


MAX_WAIT = "WS_PUBSUB_MAX_WAIT_SECONDS"
MAX_REFUSAL_WAIT = "WS_PUBSUB_MAX_REFUSAL_WAIT_SECONDS"
SUBSCRIBE_TIMEOUT = "WS_PUBSUB_SUBSCRIBE_TIMEOUT_SECONDS"
DEFAULT_WAITS = [1, 2, 4, 8, 10, 10, 10]
DEFAULT_REFUSAL_WAITS = [1, 2, 4, 5, 5, 5, 5]
DOUBLED_UP_TO_AN_HOUR = [2**failures for failures in range(12)] + [3600, 3600]


async def waits_of_a_client(waits: Waits, status: HTTPStatus, count: int) -> list[float]:
    """Start a client whose handshakes all end with the status, and list its first waits."""
    waits.longest.clear()
    async with refusing_server(status) as (uri, _attempts), PubSubClient(server_uri=uri):
        await waits.until(count)
    return waits.longest[:count]


@pytest.mark.parametrize(
    ("variables", "expected", "expected_after_refusals"),
    [
        ({}, DEFAULT_WAITS, DEFAULT_REFUSAL_WAITS),
        ({MAX_WAIT: "20"}, [1, 2, 4, 8, 16, 20, 20], DEFAULT_REFUSAL_WAITS),
        # The limit after refusals may be the lower or the higher one.
        ({MAX_REFUSAL_WAIT: "3"}, DEFAULT_WAITS, [1, 2, 3, 3, 3]),
        ({MAX_REFUSAL_WAIT: "30"}, DEFAULT_WAITS, [1, 2, 4, 8, 16, 30, 30]),
        (
            {MAX_WAIT: "7.5", MAX_REFUSAL_WAIT: "60"},
            [1, 2, 4, 7.5, 7.5],
            [1, 2, 4, 8, 16, 32, 60, 60],
        ),
        ({MAX_WAIT: "1", MAX_REFUSAL_WAIT: "1"}, [1, 1, 1, 1], [1, 1, 1, 1]),
        (
            {MAX_WAIT: "3600", MAX_REFUSAL_WAIT: "3600"},
            DOUBLED_UP_TO_AN_HOUR,
            DOUBLED_UP_TO_AN_HOUR,
        ),
        # Empty ones are unset.
        ({MAX_WAIT: "", MAX_REFUSAL_WAIT: " "}, DEFAULT_WAITS, DEFAULT_REFUSAL_WAITS),
    ],
)
async def test_the_environment_sets_the_longest_waits(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    variables: dict[str, str],
    expected: list[float],
    expected_after_refusals: list[float],
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value)
    waits = Waits(monkeypatch)
    unavailable, forbidden = HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.FORBIDDEN
    assert await waits_of_a_client(waits, unavailable, len(expected)) == expected
    assert (
        await waits_of_a_client(waits, forbidden, len(expected_after_refusals))
        == expected_after_refusals
    )
    assert waits.shortest == {0.1}
    assert not any("WS_PUBSUB" in message for message in warnings(caplog))


def mistake(name: str, default: int) -> str:
    return f"{name} must be a number of seconds from 1 to 3600. Using the default of {default}"


@pytest.mark.parametrize(
    "value",
    [
        # The first one stands for a secret in the wrong variable. No log line may contain it.
        *("hunter2", "10s", "7,5", "0x10", "nan", "inf", "-inf", "1e999"),
        *("0", "-0", "-5", "0.5", "0.999", "3600.001", "10000"),
    ],
)
async def test_a_mistake_in_a_variable_keeps_the_default(
    app: "FastAPI",
    uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    value: str,
) -> None:
    PubSubEndpoint().register_route(app)
    monkeypatch.setenv(MAX_WAIT, value)
    monkeypatch.setenv(MAX_REFUSAL_WAIT, value)
    monkeypatch.setenv(SUBSCRIBE_TIMEOUT, value)
    waits = Waits(monkeypatch)
    async with PubSubClient(server_uri=uri) as client:
        await client.wait_until_ready()
    assert warnings(caplog) == [
        mistake(MAX_WAIT, 10),
        mistake(MAX_REFUSAL_WAIT, 5),
        mistake(SUBSCRIBE_TIMEOUT, 120),
    ]
    unavailable, forbidden = HTTPStatus.SERVICE_UNAVAILABLE, HTTPStatus.FORBIDDEN
    assert await waits_of_a_client(waits, unavailable, 7) == DEFAULT_WAITS
    assert await waits_of_a_client(waits, forbidden, 7) == DEFAULT_REFUSAL_WAITS
    assert waits.shortest == {0.1}


async def test_a_mistake_in_one_variable_leaves_the_other(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(MAX_WAIT, "0")
    monkeypatch.setenv(MAX_REFUSAL_WAIT, "3")
    waits = Waits(monkeypatch)
    assert await waits_of_a_client(waits, HTTPStatus.FORBIDDEN, 5) == [1, 2, 3, 3, 3]
    mistakes = [message for message in warnings(caplog) if "WS_PUBSUB" in message]
    # One for the client, however often it connects.
    assert mistakes == [mistake(MAX_WAIT, 10)]


@pytest.mark.parametrize("same_client", [True, False])
async def test_a_client_reads_the_variables_when_it_starts(
    monkeypatch: pytest.MonkeyPatch, *, same_client: bool
) -> None:
    waits = Waits(monkeypatch)
    client = PubSubClient()
    monkeypatch.setenv(MAX_WAIT, "2")
    async with refusing_server(HTTPStatus.SERVICE_UNAVAILABLE) as (uri, _attempts):
        client.start_client(uri)
        await waits.until(3)
        monkeypatch.setenv(MAX_WAIT, "4")
        await waits.until(len(waits.longest) + 3)
        await client.disconnect()
        assert waits.longest[:2] == [1, 2]
        assert set(waits.longest[2:]) == {2}
        waits.longest.clear()
        if not same_client:
            client = PubSubClient()
        client.start_client(uri)
        await waits.until(5)
        await client.disconnect()
    assert waits.longest[:5] == [1, 2, 4, 4, 4]


@pytest.mark.parametrize(
    # The last one lists how many of the waits there were before each wait of the application.
    ("code", "expected", "waits_before_own"),
    [
        (1011, [1, 1, 1, 1], [0, 0, 0, 0, 1, 1, 2, 2]),
        (1008, [1, 2, 4, 4], [0, 0, 1, 1, 2, 2, 3, 3]),
    ],
)
@pytest.mark.parametrize("retried", [True, False])
async def test_own_retry_options_leave_the_waits_after_an_open_connection(
    monkeypatch: pytest.MonkeyPatch,
    *,
    code: int,
    expected: list[float],
    waits_before_own: list[int],
    retried: bool,
) -> None:
    monkeypatch.setenv(MAX_REFUSAL_WAIT, "4")
    waits = Waits(monkeypatch)
    own_waits: list[int] = []
    opened = asyncio.Event()
    read = WebSocketRpcClient.wait_on_reader

    async def wait_on_reader(client: WebSocketRpcClient) -> None:
        opened.set()
        await read(client)

    # The client calls it once the attempt to connect has succeeded.
    monkeypatch.setattr(WebSocketRpcClient, "wait_on_reader", wait_on_reader)

    def own_wait(_attempt: object) -> float:
        own_waits.append(len(waits.longest))
        return 0

    attempts = 0

    def refuse_two_of_three(
        connection: "ServerConnection", _request: "Request"
    ) -> "Response | None":
        nonlocal attempts
        attempts += 1
        if not retried or attempts % 3 == 0:
            return None
        return connection.respond(HTTPStatus.FORBIDDEN, "")

    async def close_once_open(connection: "ServerConnection") -> None:
        call_id = json.loads(await connection.recv())["request"]["call_id"]
        await connection.send(pong(call_id))
        await opened.wait()
        opened.clear()
        await connection.close(code, "")

    async with serve(close_once_open, "127.0.0.1", 0, process_request=refuse_two_of_three) as (
        server
    ):
        port = next(iter(server.sockets)).getsockname()[1]
        config: dict[str, object] | Literal[False] = {"wait": own_wait} if retried else False
        client = PubSubClient(retry_config=config, server_uri=f"ws://127.0.0.1:{port}/pubsub")
        async with client:
            await waits.until(4)
    assert waits.longest[:4] == expected
    assert own_waits[:8] == (waits_before_own if retried else [])


async def test_an_ended_connection_is_logged_with_host_and_port(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    waits = Waits(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="fastapi_ws_rpc")
    async with closing_server(1011) as uri:
        async with PubSubClient(server_uri=uri.replace("://", CREDENTIALS) + QUERY):
            await waits.until(2)
        assert f"Connected to {urlsplit(uri).netloc}" in caplog.messages
    assert any("1011" in message for message in warnings(caplog))


@pytest.mark.parametrize(
    "uri",
    [
        "ws://user:hunter2#x@localhost/pubsub",
        "ws://user:hunter2/x@localhost/pubsub",
        "ws://user:hunter2?x@localhost/pubsub",
        "ws://user:x@hunter2#x@localhost/pubsub",
        "user:hunter2@localhost/pubsub",
        "localhost/pubsub?token=hunter2",
    ],
)
async def test_a_malformed_url_is_called_the_server(
    caplog: pytest.LogCaptureFixture, uri: str
) -> None:
    caplog.set_level(logging.DEBUG, logger="fastapi_ws_rpc")
    async with asyncio.timeout(SOON), PubSubClient(server_uri=uri) as client:
        with pytest.raises(PubSubClientInvalidStateException):
            await client.wait_until_ready()
    assert any("InvalidURI" in message for message in warnings(caplog))


async def test_a_url_with_an_at_sign_in_its_path(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    waits = Waits(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="fastapi_ws_rpc")
    async with PubSubClient(server_uri="ws://127.0.0.1:1/hunter2@localhost/pubsub"):
        await waits.until(2)
    assert len(warnings(caplog)) >= 2
    assert "Connecting to the server again in 0.0s" in caplog.messages


async def test_retry_config_false_makes_one_attempt() -> None:
    async with refusing_server(HTTPStatus.BAD_GATEWAY) as (uri, attempts):
        client = PubSubClient(retry_config=False)
        with pytest.raises(InvalidStatus):
            await client.run(uri)
        assert len(attempts) == 1


async def test_retry_config_of_the_application_is_used() -> None:
    config: dict[str, object] = {"stop": stop_after_attempt(3), "reraise": True}
    async with refusing_server(HTTPStatus.FORBIDDEN) as (uri, attempts):
        with pytest.raises(InvalidStatus):
            await PubSubClient(retry_config=config).run(uri)
        assert len(attempts) == 3
        # The way to end the client with the error of a 401 or a 403.
        with pytest.raises(InvalidStatus):
            await PubSubClient(retry_config=WebSocketRpcClient.DEFAULT_RETRY_CONFIG).run(uri)
        assert len(attempts) == 4


@pytest.mark.parametrize("retry_config", [None, False, {"wait": wait_none()}])
@pytest.mark.parametrize(
    ("uri", "options", "expected", "reason"),
    [
        (f"http{CREDENTIALS}localhost{QUERY}", {}, InvalidURI, "scheme"),
        (f"ws{CREDENTIALS}localhost:99999{QUERY}", {}, InvalidURI, "port"),
        (f"ws{CREDENTIALS}[::1{QUERY}", {}, InvalidURI, "host"),
        ("ws://127.0.0.1:1", {"extra_headers": {}}, TypeError, "extra_headers"),
        (
            "ws://127.0.0.1:1",
            {"websocket_client_handler_cls": ProxyEnabledWebSocketClientHandler},
            RuntimeError,
            "Install",
        ),
    ],
)
async def test_a_configuration_error_ends_the_client(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    uri: str,
    options: dict[str, Any],
    expected: type[Exception],
    reason: str,
    retry_config: dict[str, object] | Literal[False] | None,
) -> None:
    monkeypatch.setitem(sys.modules, "websocket", None)
    client = PubSubClient(retry_config=retry_config, **options)
    client.start_client(uri)
    async with asyncio.timeout(SOON):
        with pytest.raises(PubSubClientInvalidStateException) as waiting:
            await client.wait_until_ready()
        with pytest.raises(expected, match=reason) as ended:
            await client.wait_until_done()
    assert waiting.value.__cause__ is ended.value
    assert len([message for message in warnings(caplog) if reason in message]) == 1
    assert "hunter2" not in "".join(traceback.format_exception(ended.value))


async def test_a_redirect_to_a_web_page_is_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    waits = Waits(monkeypatch)
    # Such as the page that a proxy shows during maintenance.
    page = "https://127.0.0.1:1/?token=hunter2"
    async with (
        asyncio.timeout(SOON),
        refusing_server(HTTPStatus.FOUND, page) as (uri, attempts),
        PubSubClient(server_uri=uri),
    ):
        await waits.until(3)
        assert len(attempts) >= 3
    assert all("InvalidURI" in message for message in warnings(caplog))


async def test_a_type_error_of_a_connect_callback_is_retried(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    PubSubEndpoint().register_route(app)
    waits = Waits(monkeypatch)

    async def takes_nothing() -> None:
        raise AssertionError

    async with PubSubClient(on_connect=[takes_nothing], server_uri=uri):
        await waits.until(3)


async def ignore(topic: str, data: object) -> None:
    """Take an event that the test does not look at."""


@pytest.mark.parametrize("refusal", ["false", "close"])
async def test_a_client_refused_its_topics_is_not_ready(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    allowed = asyncio.Event()

    class Methods(RpcEventServerMethods):
        @override
        async def subscribe(self, topics: list[str] | str | None = None) -> bool:
            if allowed.is_set():
                return await super().subscribe(topics)
            if refusal == "close":
                reason = "not yours"
                raise RpcRefusedError(reason)
            # Servers up to 1.0.1 answer a refused subscription with False.
            return False

    PubSubEndpoint(methods_class=Methods).register_route(app)
    waits = Waits(monkeypatch)
    connects = 0

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        nonlocal connects
        connects += 1

    async with PubSubClient(["books"], ignore, on_connect=[on_connect], server_uri=uri) as client:
        ready = asyncio.create_task(client.wait_until_ready())
        await waits.until(3)
        assert not ready.done()
        assert not client.is_ready()
        assert connects == 0
        allowed.set()
        assert await ready
        assert client.is_ready()


@pytest.mark.parametrize("retry_config", [False, {"stop": stop_after_attempt(2), "reraise": True}])
@pytest.mark.parametrize("refusal", ["false", "close"])
async def test_refused_topics_end_a_client_that_does_not_retry(
    app: "FastAPI", uri: str, *, refusal: str, retry_config: dict[str, object] | Literal[False]
) -> None:
    class Methods(RpcEventServerMethods):
        @override
        async def subscribe(self, topics: list[str] | str | None = None) -> bool:
            if refusal == "close":
                reason = "not yours"
                raise RpcRefusedError(reason)
            # Servers up to 1.0.1 answer a refused subscription with False.
            return False

    PubSubEndpoint(methods_class=Methods).register_route(app)
    client = PubSubClient(["books"], ignore, retry_config=retry_config)
    with pytest.raises(SubscriptionsRefusedError) as refused:
        await client.run(uri)
    if refusal == "close":
        assert "not yours" in str(refused.value)
        assert isinstance(refused.value.__cause__, RpcChannelClosedException)


async def test_a_failure_while_subscribing_is_not_a_refusal(app: "FastAPI", uri: str) -> None:
    class Methods(RpcEventServerMethods):
        @override
        async def subscribe(self, topics: list[str] | str | None = None) -> bool:
            raise KeyError

    PubSubEndpoint(methods_class=Methods).register_route(app)
    with pytest.raises(RpcChannelClosedException):
        await PubSubClient(["books"], ignore, retry_config=False).run(uri)


async def test_a_policy_close_after_subscribing_is_not_a_refusal(app: "FastAPI", uri: str) -> None:
    channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
    PubSubEndpoint(on_connect=[channels.put]).register_route(app)

    async def on_connect(_client: PubSubClient, _channel: "RpcChannel") -> None:
        await (await channels.get()).close(1008, "token expired")
        await asyncio.Event().wait()

    client = PubSubClient(["books"], ignore, on_connect=[on_connect], retry_config=False)
    with pytest.raises(RpcChannelClosedException):
        await client.run(uri)


@pytest.mark.parametrize(
    ("refusal", "expected"),
    [
        (RpcRefusedError("not yours"), SubscriptionsRefusedError),
        (KeyError("books"), RpcChannelClosedException),
    ],
)
async def test_a_later_topic_that_is_refused_raises(
    app: "FastAPI", uri: str, refusal: Exception, expected: type[Exception]
) -> None:
    class Methods(RpcEventServerMethods):
        @override
        async def subscribe(self, topics: list[str] | str | None = None) -> bool:
            raise refusal

    PubSubEndpoint(methods_class=Methods).register_route(app)
    async with PubSubClient(server_uri=uri) as client:
        await client.wait_until_ready()
        with pytest.raises(expected) as refused:
            await client.subscribe("books", ignore)
    assert type(refused.value) is expected
    if expected is SubscriptionsRefusedError:
        assert "not yours" in str(refused.value)
        assert isinstance(refused.value.__cause__, RpcChannelClosedException)


async def test_topics_changed_while_connecting_reach_the_server(app: "FastAPI", uri: str) -> None:
    subscribing = asyncio.Event()
    proceed = asyncio.Event()

    class Methods(RpcEventServerMethods):
        @override
        async def subscribe(self, topics: list[str] | str | None = None) -> bool:
            subscribing.set()
            await proceed.wait()
            return await super().subscribe(topics)

    channels: list[RpcChannel] = []

    async def on_server_connect(channel: "RpcChannel") -> None:
        channels.append(channel)

    endpoint = PubSubEndpoint(methods_class=Methods, on_connect=[on_server_connect])
    endpoint.register_route(app)
    received = asyncio.Event()

    async def receive(topic: str, data: object) -> None:
        assert (topic, data) == ("late", 1)
        received.set()

    async with PubSubClient(["books", "films"], ignore, server_uri=uri) as client:
        await subscribing.wait()
        await client.subscribe("late", receive)
        await client.unsubscribe("books")
        proceed.set()
        await client.wait_until_ready()
        assert endpoint.notifier.topics_of(channels[0].id) == {"films", "late"}
        await endpoint.publish(["late"], 1)
        await received.wait()


@asynccontextmanager
async def server_without_unsubscribe(
    proceed: asyncio.Event, *, event: bool = False
) -> "AsyncGenerator[tuple[str, asyncio.Queue[tuple[str, list[str]]]]]":
    """Answer as a release before 1.0.1, and list the method and topics of each call.

    A subscribe call is answered once the event is set.
    """
    calls: asyncio.Queue[tuple[str, list[str]]] = asyncio.Queue()

    async def answer(connection: "ServerConnection") -> None:
        async for message in connection:
            request = json.loads(message)["request"]
            if request["method"] != "_ping_":
                calls.put_nowait((request["method"], request["arguments"]["topics"]))
            if request["method"] == "unsubscribe":
                # This server reads nothing more and leaves the socket open.
                await connection.wait_closed()
                return
            if request["method"] == "subscribe":
                await proceed.wait()
            await connection.send(pong(request["call_id"]))
            if event and request["method"] == "subscribe" and "a" in request["arguments"]["topics"]:
                arguments = {"subscription": {"topic": "a"}}
                notify = {"method": "notify", "arguments": arguments, "call_id": "1"}
                await connection.send(json.dumps({"request": notify}))

    async with serve(answer, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        try:
            yield f"ws://127.0.0.1:{port}/pubsub", calls
        finally:
            proceed.set()  # The server waits for its connections.


@pytest.mark.parametrize(
    ("variable", "own_limit", "limit"),
    [
        ("", None, 120),
        ("7.5", None, 7.5),
        # Each of these connections was open for long, but one without an answer did not work.
        ("60", None, 60),
        ("3600", None, 3600),
        # The limit of the application for every call goes first.
        ("", 5, 5),
        ("", 60, 60),
        ("7.5", 200, 200),
    ],
)
async def test_a_server_that_does_not_answer_subscribe_is_left(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    variable: str,
    own_limit: float | None,
    limit: float,
) -> None:
    monkeypatch.setenv(SUBSCRIBE_TIMEOUT, variable)
    caplog.set_level(logging.INFO)
    clock = Clock(monkeypatch)
    async with (
        server_without_unsubscribe(asyncio.Event()) as (url, calls),
        PubSubClient(["a"], ignore, server_uri=url, default_response_timeout=own_limit) as client,
    ):
        for _ in range(4):
            assert await calls.get() == ("subscribe", ["a"])
            clock.advance(limit)
        assert await calls.get() == ("subscribe", ["a"])
        assert not client.is_ready()
        # The limit stays the same, and the waits grow as after other attempts without an answer.
        assert clock.longest == [1, 2, 4, 8]
        warning = f"The server did not answer subscribe in {limit} seconds. Connecting again"
        assert warnings(caplog) == [warning] * 4
        assert f"and {limit}s for the answer to subscribe" in caplog.text


@pytest.mark.parametrize("own_limit", [None, 5])
async def test_without_retries_a_missing_answer_to_subscribe_ends_the_client(
    monkeypatch: pytest.MonkeyPatch, own_limit: float | None
) -> None:
    clock = Clock(monkeypatch)
    async with server_without_unsubscribe(asyncio.Event()) as (url, calls):
        client = PubSubClient(["a"], ignore, retry_config=False, default_response_timeout=own_limit)
        running = asyncio.create_task(client.run(url))
        assert await calls.get() == ("subscribe", ["a"])
        clock.advance(own_limit or 120)
        with pytest.raises(RpcChannelClosedException):
            await running
        assert calls.empty()


@pytest.mark.parametrize(("own_limit", "seconds"), [(None, 119), (200, 199)])
async def test_a_slow_answer_to_subscribe_is_awaited(
    monkeypatch: pytest.MonkeyPatch, own_limit: float | None, seconds: float
) -> None:
    clock = Clock(monkeypatch)
    proceed = asyncio.Event()
    async with (
        server_without_unsubscribe(proceed) as (url, calls),
        PubSubClient(["a"], ignore, server_uri=url, default_response_timeout=own_limit) as client,
    ):
        assert await calls.get() == ("subscribe", ["a"])
        clock.advance(seconds)
        proceed.set()
        await client.wait_until_ready()
        assert calls.empty()
        assert clock.longest == []


async def test_a_later_subscribe_without_an_answer_ends_the_connection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock(monkeypatch)
    proceed = asyncio.Event()
    proceed.set()
    async with (
        server_without_unsubscribe(proceed) as (url, calls),
        PubSubClient(["a"], ignore, server_uri=url) as client,
    ):
        await client.wait_until_ready()
        assert await calls.get() == ("subscribe", ["a"])
        proceed.clear()
        subscribing = asyncio.ensure_future(client.subscribe("late", ignore))
        assert await calls.get() == ("subscribe", ["late"])
        clock.advance(120)
        with pytest.raises(RpcChannelClosedException, match="did not answer subscribe"):
            await subscribing
        proceed.set()
        assert await calls.get() == ("subscribe", ["a", "late"])
        await client.wait_until_ready()
    assert len(warnings(caplog)) == 1


@pytest.mark.parametrize(("own_limit", "limit"), [(None, 30), (5, 5)])
async def test_a_server_that_does_not_answer_unsubscribe_is_left(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    own_limit: float | None,
    limit: float,
) -> None:
    clock = Clock(monkeypatch)
    proceed = asyncio.Event()
    proceed.set()
    async with (
        server_without_unsubscribe(proceed) as (url, calls),
        PubSubClient(
            ["a", "b"], ignore, server_uri=url, default_response_timeout=own_limit
        ) as client,
    ):
        await client.wait_until_ready()
        assert await calls.get() == ("subscribe", ["a", "b"])
        unsubscribing = asyncio.ensure_future(client.unsubscribe("a"))
        assert await calls.get() == ("unsubscribe", ["a"])
        clock.advance(limit)
        with pytest.raises(RpcChannelClosedException, match="did not answer unsubscribe"):
            await unsubscribing
        assert await calls.get() == ("subscribe", ["b"])
        await client.wait_until_ready()
    [warning] = warnings(caplog)
    assert f"unsubscribe in {limit} seconds, as releases before 1.0.1 do" in warning


async def test_a_topic_removed_while_connecting_leaves_a_server_without_unsubscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    proceed = asyncio.Event()
    async with (
        server_without_unsubscribe(proceed) as (url, calls),
        PubSubClient(["a", "b"], ignore, server_uri=url) as client,
    ):
        assert await calls.get() == ("subscribe", ["a", "b"])
        await client.unsubscribe("a")
        proceed.set()
        assert await calls.get() == ("unsubscribe", ["a"])
        clock.advance(30)
        assert await calls.get() == ("subscribe", ["b"])
        await client.wait_until_ready()


async def test_a_callback_that_unsubscribes_is_cancelled_when_the_connection_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    outcomes: list[type[BaseException]] = []

    async def drop(topic: str, data: object = None) -> None:
        assert (topic, data) == ("a", None)
        try:
            await client.unsubscribe(topic)
        except BaseException as error:
            outcomes.append(type(error))
            raise

    proceed = asyncio.Event()
    proceed.set()
    async with (
        server_without_unsubscribe(proceed, event=True) as (url, calls),
        PubSubClient(["a", "b"], drop, server_uri=url) as client,
    ):
        assert await calls.get() == ("subscribe", ["a", "b"])
        assert await calls.get() == ("unsubscribe", ["a"])
        clock.advance(30)
        assert await calls.get() == ("subscribe", ["b"])
        await client.wait_until_ready()
    assert outcomes == [asyncio.CancelledError]


async def test_a_started_client_that_ends_for_good_logs_an_error(
    uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    client = PubSubClient(retry_config=False)
    client.start_client(uri)
    with pytest.raises(WebSocketException):
        await client.wait_until_done()
    [record] = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert record.getMessage() == "The client stopped and does not connect again (InvalidStatus)"


async def test_each_connection_is_logged(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(MAX_WAIT, "7.5")
    Waits(monkeypatch)
    caplog.set_level(logging.INFO, "fastapi_ws_rpc.pubsub.PubSubClient")
    channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
    PubSubEndpoint(on_connect=[channels.put]).register_route(app)
    async with PubSubClient(server_uri=f"{uri}{QUERY}") as client:
        await client.wait_until_ready()
        await (await channels.get()).socket.close()
        await channels.get()
        await client.wait_until_ready()
        await asyncio.sleep(0.05)
    server = urlsplit(uri).netloc
    lines = [
        record.getMessage() for record in caplog.records if record.name.endswith(".PubSubClient")
    ]
    assert lines == [
        # Once for the client, and not again when it reconnects.
        (
            "The client waits 7.5s at most to connect again, 5s after a refusal, "
            "and 120s for the answer to subscribe"
        ),
        f"Connected to {server}",
        f"Connecting to {server} again in 0.0s",
        f"Connected to {server}",
    ]


async def test_waiting_for_a_client_that_failed_raises(app: "FastAPI", uri: str) -> None:
    client = PubSubClient(retry_config=False)
    client.start_client(uri)
    for _ in range(2):
        with pytest.raises(PubSubClientInvalidStateException, match="failed") as raised:
            await client.wait_until_ready()
        assert isinstance(raised.value.__cause__, WebSocketException)
    assert not client.is_ready()
    await client.disconnect()
    PubSubEndpoint().register_route(app)
    client.start_client(uri)
    assert await client.wait_until_ready()
    await client.disconnect()


@pytest.mark.parametrize("cancel", [True, False])
async def test_waiting_for_a_client_that_is_stopped_raises(uri: str, *, cancel: bool) -> None:
    client = PubSubClient()
    running = asyncio.create_task(client.run(uri))
    ready = asyncio.create_task(client.wait_until_ready())
    await asyncio.sleep(0.05)
    assert not ready.done()
    await end(client, running, cancel=cancel)
    async with asyncio.timeout(SOON):
        with pytest.raises(PubSubClientInvalidStateException, match="stopped"):
            await ready


async def test_waiting_for_a_client_stopped_before_it_ran_raises(uri: str) -> None:
    client = PubSubClient()
    client.start_client(uri)
    ready = asyncio.create_task(client.wait_until_ready())
    await client.disconnect()
    async with asyncio.timeout(SOON):
        with pytest.raises(PubSubClientInvalidStateException, match="stopped"):
            await ready


async def test_a_client_that_was_cancelled_runs_again(app: "FastAPI", uri: str) -> None:
    PubSubEndpoint().register_route(app)
    client = PubSubClient()
    for _ in range(2):
        running = asyncio.create_task(client.run(uri))
        assert await client.wait_until_ready()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running


async def test_a_client_runs_once_at_a_time(app: "FastAPI", uri: str) -> None:
    PubSubEndpoint().register_route(app)
    client = PubSubClient()
    running = asyncio.create_task(client.run(uri))
    await client.wait_until_ready()
    with pytest.raises(PubSubClientInvalidStateException, match="already running"):
        client.start_client(uri)
    with pytest.raises(PubSubClientInvalidStateException, match="already running"):
        await client.run(uri)
    assert client.is_ready()
    await client.disconnect()
    await running


async def test_disconnect_waits_for_a_client_run_by_the_application(
    app: "FastAPI", uri: str
) -> None:
    PubSubEndpoint().register_route(app)
    closed = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        await asyncio.sleep(0.05)
        closed.set()

    client = PubSubClient(on_disconnect=[on_disconnect])
    running = asyncio.create_task(client.run(uri))
    await client.wait_until_ready()
    await client.disconnect()
    assert closed.is_set()
    await running


@pytest.mark.parametrize("direct", [True, False])
def test_a_client_runs_in_one_event_loop_after_another(*, direct: bool) -> None:
    client = PubSubClient(retry_config=False)

    async def fail_to_connect() -> None:
        ready = asyncio.create_task(client.wait_until_ready())
        await asyncio.sleep(0)
        # Nothing listens on this port.
        uri = "ws://127.0.0.1:1/pubsub"
        if not direct:
            client.start_client(uri)
        running = client.run(uri) if direct else client.wait_until_done()
        with pytest.raises(OSError, match="Connect"):
            await running
        with pytest.raises(PubSubClientInvalidStateException, match="failed"):
            await ready

    asyncio.run(fail_to_connect())
    asyncio.run(fail_to_connect())


@pytest.mark.parametrize("own_loop", [True, False])
def test_start_outside_a_loop_runs_the_client_to_its_end(*, own_loop: bool) -> None:
    client = PubSubClient(retry_config=False)
    loop = asyncio.new_event_loop() if own_loop else None
    # Nothing listens on this port.
    with pytest.raises(OSError, match="Connect"):
        client.start_client("ws://127.0.0.1:1/pubsub", loop)
    if loop is not None:
        loop.close()


async def test_start_client_async_connects_once(
    app: "FastAPI", uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("random.uniform", lambda _low, _high: 0)
    channels: asyncio.Queue[RpcChannel] = asyncio.Queue()
    disconnected = asyncio.Event()

    async def on_disconnect(_channel: "RpcChannel") -> None:
        disconnected.set()

    PubSubEndpoint(on_connect=[channels.put]).register_route(app)
    client = PubSubClient(on_disconnect=[on_disconnect])
    client.start_client_async(uri)
    assert await client.wait_until_ready()
    await (await channels.get()).close()
    await disconnected.wait()
    await asyncio.sleep(0.1)
    assert channels.empty()
    assert not client.is_ready()
    await client.disconnect()


def test_disconnect_after_the_event_loop_of_the_client_closed() -> None:
    client = PubSubClient()

    async def leave_it_running() -> None:
        # Nothing listens on this port.
        client.start_client("ws://127.0.0.1:1/pubsub")
        await asyncio.sleep(0.05)

    asyncio.run(leave_it_running())
    asyncio.run(client.disconnect())
