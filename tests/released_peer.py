"""One side of a connection, on a released package or on this checkout.

Runs as a script in the environment of either one, so it uses only what all of them have.
"""

import argparse
import asyncio
import json
import socket
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Self, cast

import uvicorn
from fastapi import FastAPI, WebSocket
from fastapi_websocket_rpc.rpc_channel import RpcChannelClosedException
from pydantic import BaseModel
from tenacity import wait_fixed

from fastapi_websocket_pubsub import (
    ALL_TOPICS,
    PubSubClient,
    PubSubEndpoint,
)
from fastapi_websocket_pubsub.event_broadcaster import EventBroadcaster
from fastapi_websocket_pubsub.event_notifier import EventNotifier
from fastapi_websocket_pubsub.rpc_event_methods import RpcEventServerMethods
from fastapi_websocket_pubsub.websocket_rpc_event_notifier import WebSocketRpcEventNotifier

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable

    from fastapi_websocket_rpc import RpcChannel

COMMANDS = "server/publish"
FORBIDDEN = "forbidden"


class Item(BaseModel):
    name: str
    price: Decimal
    at: datetime


SERVER_DATA: dict[str, object] = {
    "nothing": None,
    "text": 'こんにちは \u2028 \x7f "quoted" </script>',
    "numbers": [0, -1, 2**70, 1.0, 0.1, float("nan"), float("inf")],
    "nested": {"a": [{"b": {}}, []], "1": True},
    "int_keys": {1: "a", None: "b"},
    "model": Item(name="a", price=Decimal("1.10"), at=datetime(2024, 1, 2, tzinfo=UTC)),
    "models": [Item(name="b", price=Decimal(2), at=datetime(2024, 1, 2, 3, 4, 5, 6, tzinfo=UTC))],
    "tuple": (1, 2),
    "bytes": b"abc",
}


class Relay:
    """A stand-in for the client of a broker: one TCP connection, one message per line."""

    def __init__(self, url: str) -> None:
        self.port = int(url.rpartition(":")[2])

    async def connect(self) -> None:
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        await self.reader.readline()

    async def disconnect(self) -> None:
        self.writer.close()
        await self.writer.wait_closed()

    async def __aenter__(self) -> Self:
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    async def publish(self, channel: str, message: str) -> None:
        line = json.dumps([channel, message]).encode() + b"\n"
        self.writer.write(line)
        # The relay sends it back too. Closing before that could lose it.
        while await self.reader.readline() != line:
            pass

    @asynccontextmanager
    async def subscribe(self, channel: str) -> "AsyncGenerator[AsyncIterator[SimpleNamespace]]":
        async def events() -> "AsyncIterator[SimpleNamespace]":
            async for line in self.reader:
                sent_to, message = json.loads(line)
                if sent_to == channel:
                    yield SimpleNamespace(channel=channel, message=message)

        yield events()


class Inbox:
    """The events that a client or a server callback received."""

    def __init__(self) -> None:
        self.events: asyncio.Queue[list[object]] = asyncio.Queue()

    async def receive(self, topic: str, data: object = None) -> None:
        self.events.put_nowait([topic, data])

    async def take(self, count: int) -> list[list[object]]:
        async with asyncio.timeout(20):
            return [await self.events.get() for _ in range(count)]


@asynccontextmanager
async def connected(
    uri: str, topics: list[str] | None = None, **options: Any
) -> "AsyncGenerator[tuple[PubSubClient, Inbox]]":
    inbox = Inbox()
    client = PubSubClient(topics or [], inbox.receive, server_uri=uri, **options)
    async with client:
        async with asyncio.timeout(20):
            await client.wait_until_ready()
        yield client, inbox


async def publish(client: PubSubClient, topic: str, data: object = None, **options: Any) -> bool:
    async with asyncio.timeout(20):
        return bool((await client.publish([topic], data, **options)).result)


async def events(uri: str) -> object:
    async with connected(uri, ["orders"]) as (_, inbox), connected(uri) as (publisher, _):
        data = {"text": "こんにちは", "numbers": [1, 2.5, None], "nested": {"a": True}}
        results = [
            await publish(publisher, "orders", data),
            await publish(publisher, "orders"),
            await publish(publisher, "orders", "background", sync=False),
            await publish(publisher, "others", "unheard"),
        ]
        received = await inbox.take(3)
        await publish(publisher, COMMANDS, {"topics": ["others", "orders"], "data": 7})
        received += await inbox.take(1)
        same = received.pop(0) == ["orders", data]
        return [results, same, received, inbox.events.empty()]


async def all_topics(uri: str) -> object:
    async with connected(uri, [ALL_TOPICS]) as (_, inbox), connected(uri) as (publisher, _):
        await publish(publisher, "orders", 1)
        await publish(publisher, "others", 2)
        return await inbox.take(2)


async def own_events(uri: str) -> object:
    """A publisher receives its own event only under another sender ID."""
    async with connected(uri, ["orders"]) as (client, inbox):
        await publish(client, "orders", "own")
        await publish(client, "orders", "other", sync=False, notifier_id="somebody")
        return [await inbox.take(1), inbox.events.empty()]


async def burst(uri: str) -> object:
    async with connected(uri, ["orders"]) as (_, inbox), connected(uri) as (publisher, _):
        for number in range(500):
            await publish(publisher, "orders", number)
        return await inbox.take(500) == [["orders", number] for number in range(500)]


async def background_burst(uri: str) -> object:
    async with connected(uri, ["orders"]) as (_, inbox), connected(uri) as (publisher, _):
        for number in range(500):
            await publish(publisher, "orders", number, sync=False)
        return sorted(cast("Any", await inbox.take(500))) == [["orders", n] for n in range(500)]


async def big_event(uri: str) -> object:
    async with connected(uri, ["orders"]) as (_, inbox), connected(uri) as (publisher, _):
        await publish(publisher, "orders", "x" * 1_000_000)
        [[_, data]] = await inbox.take(1)
        return len(cast("str", data))


async def later_topics(uri: str) -> object:
    async with (
        connected(uri, default_response_timeout=5) as (client, inbox),
        connected(uri) as (publisher, _),
    ):
        first = await cast("Any", client.subscribe("orders", inbox.receive))
        await publish(publisher, "orders", 1)
        received = await inbox.take(1)
        try:
            gone = (await cast("Any", client.unsubscribe("orders"))).result
        except RpcChannelClosedException:
            gone = "closed"
            async with asyncio.timeout(20):
                await client.wait_until_ready()
        await publish(publisher, "orders", 2)
        again = await cast("Any", client.subscribe("orders", inbox.receive))
        await publish(publisher, "orders", 3)
        received += await inbox.take(1)
        return [first.result, gone, again.result, received]


async def keep_alive(uri: str) -> object:
    async with (
        connected(uri, ["orders"], keep_alive=0.05) as (_, inbox),
        connected(uri) as (publisher, _),
    ):
        await asyncio.sleep(0.5)
        await publish(publisher, "orders", "still here")
        return await inbox.take(1)


async def server_data(uri: str, publish_uri: str | None = None) -> object:
    """Let a server publish every kind of data, and return what a client receives."""
    async with (
        connected(uri, ["data"]) as (_, inbox),
        connected(publish_uri or uri) as (publisher, _),
    ):
        command = {"topics": ["data"], "server": port_of(publish_uri or uri)}
        for name in SERVER_DATA:
            await publish(publisher, COMMANDS, {**command, "name": name})
        # Clients may get events of a server in another order than it published them.
        received = [data for _, data in await inbox.take(len(SERVER_DATA))]
        return sorted(received, key=json.dumps)


async def two_servers(first: str, second: str) -> object:
    """Every client gets an event once, on the publisher's server and on the other one."""
    async with (
        connected(first, ["orders"]) as (one, one_inbox),
        connected(second, ["orders"]) as (two, two_inbox),
        connected(second, [ALL_TOPICS]) as (_, all_inbox),
    ):
        await publish(one, "orders", "from one")
        seen = [await two_inbox.take(1), await all_inbox.take(1)]
        await publish(two, "orders", "from two")
        seen += [await one_inbox.take(1), await all_inbox.take(1)]
        for uri, client in ((first, one), (second, two)):
            command = {"topics": ["last"], "data": port_of(uri), "server": port_of(uri)}
            await publish(client, COMMANDS, command)
        await all_inbox.take(4)
        return [*seen, one_inbox.events.empty(), two_inbox.events.empty()]


def port_of(uri: str) -> int:
    return int(uri.split(":")[2].partition("/")[0])


async def requests(uri: str) -> object:
    """Send every kind of request that a client has."""
    async with connected(uri, ["orders"]) as (client, inbox):
        await cast("Any", client.subscribe("others", inbox.receive))
        await client.publish(["others", "orders"])
        await client.publish(["others"], {"text": "こんにちは", "a": [1.0, None]}, sync=False)
        await client.publish(["others"], notifier_id="somebody")
        await cast("Any", client.unsubscribe("others"))
    return "sent"


async def refused_publish(uri: str) -> object:
    async with connected(uri, ["orders"]) as (client, inbox), connected(uri) as (publisher, _):
        results = []
        for sync in (True, False):
            try:
                results.append(await publish(client, FORBIDDEN, "secret", sync=sync))
            except RpcChannelClosedException:
                results.append("closed")
                # The client connects again on its own.
                async with asyncio.timeout(20):
                    while not await answers(client):  # noqa: ASYNC110 - a remote state.
                        await asyncio.sleep(0.05)
        await publish(publisher, "orders", "after")
        return [results, await inbox.take(1)]


async def answers(client: PubSubClient) -> bool:
    try:
        return await publish(client, "others")
    except Exception:  # noqa: BLE001 - any error means that it is not connected.
        return False


async def refused_subscription(uri: str) -> object:
    inbox = Inbox()
    client = PubSubClient([FORBIDDEN], inbox.receive, retry_config=False)
    task = asyncio.create_task(client.run(uri))
    ready = asyncio.create_task(client.wait_until_ready())
    await asyncio.wait({task, ready}, timeout=2)
    outcome = type(task.exception()).__name__ if task.done() else "running"
    known = ready.done() and ready.exception() is None
    for pending in (task, ready):
        pending.cancel()
    await asyncio.gather(task, ready, return_exceptions=True)
    return [outcome, known]


SCENARIOS: "dict[str, Callable[..., Awaitable[object]]]" = {
    scenario.__name__: scenario
    for scenario in (
        events,
        all_topics,
        own_events,
        burst,
        background_burst,
        big_event,
        later_topics,
        keep_alive,
        server_data,
        two_servers,
        requests,
        refused_publish,
        refused_subscription,
    )
}


async def listen(uri: str) -> None:
    """Print each event, also after the server restarted."""

    async def show(topic: str, data: object = None) -> None:
        print(json.dumps([topic, data]), flush=True)

    async def ready(*_: object) -> None:
        print("ready", flush=True)

    client = PubSubClient(
        ["orders"], show, retry_config={"wait": wait_fixed(0.05)}, on_connect=[ready]
    )
    await client.run(uri)


async def run_client(options: argparse.Namespace) -> None:
    if options.scenarios == "listen":
        await listen(*options.uris)
        return
    names = options.scenarios.split(",")
    results = {name: await SCENARIOS[name](*options.uris) for name in names}
    print(json.dumps(results), flush=True)


def run_server(options: argparse.Namespace) -> None:
    notifier = WebSocketRpcEventNotifier()
    broadcaster = None
    if options.relay:
        broadcaster = EventBroadcaster(
            f"relay://127.0.0.1:{options.relay}", notifier, broadcast_type=cast("Any", Relay)
        )

    def methods(event_notifier: EventNotifier) -> RpcEventServerMethods:
        return RpcEventServerMethods(event_notifier, rpc_channel_get_remote_id=options.remote_id)

    endpoint = PubSubEndpoint(
        cast("Any", methods),
        notifier=notifier,
        broadcaster=broadcaster,
        rpc_channel_get_remote_id=options.remote_id,
    )

    async def refuse(topics: list[str], _channel: "RpcChannel") -> None:
        if FORBIDDEN in topics:
            raise PermissionError

    tasks: set[asyncio.Task[None]] = set()

    listener = socket.create_server(("127.0.0.1", options.port))
    port = listener.getsockname()[1]

    async def on_command(_subscription: object, command: dict[str, Any]) -> None:
        if command.get("server", port) == port:
            name = command.get("name")
            data = command["data"] if name is None else SERVER_DATA[name]
            task = asyncio.create_task(endpoint.publish(command["topics"], data))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> "AsyncGenerator[None]":
        endpoint.notifier.add_channel_restriction(refuse)
        await endpoint.subscribe([COMMANDS], cast("Any", on_command))
        yield

    app = FastAPI(lifespan=lifespan)

    # The register_route of releases leaves the broadcaster out.
    @app.websocket("/pubsub")
    async def serve(websocket: WebSocket) -> None:
        await endpoint.main_loop(websocket)

    print(port, flush=True)
    config = uvicorn.Config(app, log_level="warning")
    uvicorn.Server(config).run(sockets=[listener])


def main() -> None:
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    server = commands.add_parser("server")
    server.add_argument("--port", type=int, default=0)
    server.add_argument("--relay", type=int)
    server.add_argument("--remote-id", action="store_true")
    client = commands.add_parser("client")
    client.add_argument("scenarios", help="names of scenarios separated by commas, or listen")
    client.add_argument("uris", nargs="+")
    options = parser.parse_args()
    if options.command == "server":
        run_server(options)
    else:
        asyncio.run(run_client(options))


if __name__ == "__main__":
    main()
